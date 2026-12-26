"""The same read-only access for PostgreSQL. Queries are written and checked in one dialect (DuckDB's) and translated here, last of all,
so every check works the same whichever database holds the data."""

import re
import threading
from decimal import Decimal

import psycopg
import sqlglot
from psycopg_pool import ConnectionPool, PoolTimeout
from sqlglot import exp

_pools: dict[str, ConnectionPool] = {}
_lock = threading.Lock()
MOST_CONNECTIONS = 5


def _call(name: str, *args) -> exp.Expression:
    return exp.Anonymous(this=name, expressions=list(args))


def _text(value: str) -> exp.Expression:
    return exp.Literal.string(value)


def _translate(node: exp.Expression) -> exp.Expression:
    """What sqlglot leaves as DuckDB functions that PostgreSQL does not have, or that give another type."""
    if isinstance(node, (exp.Year, exp.Month, exp.Quarter, exp.Day, exp.DayOfMonth, exp.Week, exp.DayOfWeek, exp.DayOfWeekIso)):
        part = {"Year": "YEAR", "Month": "MONTH", "Quarter": "QUARTER", "Day": "DAY", "DayOfMonth": "DAY", "Week": "WEEK", "DayOfWeek": "DOW",
                "DayOfWeekIso": "ISODOW"}[type(node).__name__]
        return exp.cast(exp.Extract(this=exp.var(part), expression=node.this), "INT")
    if isinstance(node, exp.Extract):
        return node if isinstance(node.parent, exp.Cast) else exp.cast(node.copy(), "INT")
    if isinstance(node, (exp.Dayname, exp.Monthname)):
        return _call("TO_CHAR", node.this, _text("FMDay" if isinstance(node, exp.Dayname) else "FMMonth"))
    if isinstance(node, exp.TimestampTrunc) or type(node).__name__ == "DateTrunc":
        return node if isinstance(node.parent, exp.Cast) else exp.cast(node.copy(), "DATE")
    if isinstance(node, (exp.PercentileCont, exp.PercentileDisc)) and isinstance(node.args.get("expression"), exp.Order):
        return type(node)(this=node.this, expression=node.expression.this)  # the order is written twice after an earlier rewrite
    if isinstance(node, exp.AnyValue):
        return exp.Min(this=node.this)
    if isinstance(node, exp.Round) and node.args.get("decimals"):
        return exp.Round(this=exp.cast(node.this, "DECIMAL"), decimals=node.args["decimals"])
    # The lists of claim and member ids in claims.lineage. No id holds a comma.
    if isinstance(node, exp.Flatten):
        joined = _call("NULLIF", _call("ARRAY_TO_STRING", node.this.this, _text(",")), _text(""))
        return _call("STRING_TO_ARRAY", _call("STRING_AGG", joined, _text(",")), _text(","))
    if isinstance(node, exp.ArrayDistinct):
        return _call("ARRAY", exp.Select(expressions=[_call("UNNEST", node.this)], distinct=exp.Distinct()))
    if isinstance(node, exp.Length) and node.this.name.startswith("__"):
        return _call("CARDINALITY", node.this)
    return node


def to_postgres(sql: str) -> str:
    tree = sqlglot.parse_one(sql, read="duckdb")
    for node in reversed(list(tree.walk(bfs=True))):  # inside out, so that a function inside another one is translated too
        new = _translate(node)
        if new is not node:
            node.replace(new)
    return tree.sql(dialect="postgres")


def _plain(v):
    """Whole numbers as int and long fractions as float, as DuckDB gives them."""
    if isinstance(v, Decimal):
        places = -v.as_tuple().exponent
        return int(v) if places == 0 else float(v) if places > 4 else v
    return v


def _pool(address: str) -> ConnectionPool:
    with _lock:
        if address not in _pools:
            def ready(con):
                con.read_only = True
            _pools[address] = ConnectionPool(address, min_size=1, max_size=MOST_CONNECTIONS, timeout=10, configure=ready,
                                             check=ConnectionPool.check_connection, open=True)
        return _pools[address]


class TimedOut(Exception):
    pass


class Failed(Exception):
    pass


def run(address: str, sql: str, most: int, seconds: float) -> tuple[list[str], list[tuple]]:
    """The first rows of a query, inside a read-only transaction that is always rolled back."""
    try:
        with _pool(address).connection() as con:
            try:
                con.execute(f"SET LOCAL statement_timeout = {int(seconds * 1000)}")
                if sql.lstrip().upper().startswith("DESCRIBE "):
                    return ["column_name", "column_type"], _describe(con, sql.split()[1])
                with con.cursor(name="q") as cursor:  # rows stay in the database until they are fetched
                    cursor.execute(to_postgres(sql))
                    rows = [tuple(map(_plain, r)) for r in cursor.fetchmany(most)]
                    return [d.name for d in cursor.description], rows
            finally:
                con.rollback()
    except psycopg.errors.QueryCanceled:
        raise TimedOut from None
    except PoolTimeout:
        raise Failed("The database cannot be reached.") from None
    except (psycopg.Error, sqlglot.errors.SqlglotError) as e:
        raise Failed(re.sub(r"\s+", " ", str(e)).split(" LINE 1:")[0]) from None


def _describe(con, table: str) -> list[tuple]:
    schema, name = table.lower().split(".")
    kinds = {"text": "VARCHAR", "double precision": "DOUBLE"}
    return [(c, f"DECIMAL({p},{s})" if t == "numeric" else kinds.get(t, t.upper())) for c, t, p, s in con.execute(
        "SELECT column_name, data_type, numeric_precision, numeric_scale FROM information_schema.columns "
        "WHERE table_schema = %s AND table_name = %s ORDER BY ordinal_position", (schema, name)).fetchall()]
