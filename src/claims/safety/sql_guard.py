"""Decide in code whether a query written by a model may run. Anything not clearly allowed is refused."""

import re

import sqlglot
from sqlglot import exp

ALLOWED_VIEWS = {
    "dim_member", "dim_provider", "dim_denial_code",
    "fact_medical_claim", "fact_pharmacy_claim", "member_month",
}

# Functions a query may use, by sqlglot class. Everything else is refused, including every function sqlglot does not know.
ALLOWED_FUNCTIONS = tuple(
    getattr(exp, name)
    for name in (
        "And Or Count Sum Avg Min Max Coalesce Nullif Cast TryCast Case If Round Abs Floor Ceil Greatest Least "
        "Year Month Quarter Extract TimestampTrunc DateTrunc DateDiff Lower Upper Concat "
        "RowNumber Rank DenseRank PercentRank Ntile Lag Lead FirstValue LastValue "
        "AnyValue DayOfWeek DayOfWeekIso Dayname Monthname TimeToStr DayOfMonth Day Week "
        "Exists Median Quantile PercentileCont PercentileDisc CountIf"
    ).split()
    if hasattr(exp, name)
)


class UnsafeSQL(Exception):
    """The query was refused. The message is safe to show to the model as a reason to retry."""


def views_used(sql: str) -> set[str]:
    return {t.name.lower() for t in sqlglot.parse_one(sql, read="duckdb").find_all(exp.Table)} & ALLOWED_VIEWS


def without_order(sql: str) -> str:
    """The query without its final ORDER BY, for review. Our code sorts the rows, so the order is not the model's.
    With a LIMIT the order decides which rows are returned, so it stays."""
    tree = sqlglot.parse_one(sql, read="duckdb")
    if not tree.args.get("limit"):
        tree.set("order", None)
    return tree.sql(dialect="duckdb")


def without_spare_bracket(sql: str) -> str:
    """Models sometimes add one ) too many at the very end. The result still goes through every check."""
    sql = sql.strip().rstrip(";").strip()
    bare = re.sub(r"'(?:[^']|'')*'", "", sql)
    return sql[:-1].rstrip() if sql.endswith(")") and bare.count(")") == bare.count("(") + 1 else sql


def check(sql: str) -> str:
    """Return the query as re-written by the parser, so that what was checked is exactly what runs."""
    if len(sql) > 20_000:
        raise UnsafeSQL("The query is too long.")
    try:
        statements = [s for s in sqlglot.parse(sql, read="duckdb") if s is not None]
    except (sqlglot.errors.SqlglotError, RecursionError) as e:
        raise UnsafeSQL(f"The query could not be parsed: {re.sub(chr(27) + r'.[0-9;]*m', '', str(e))[:200]}") from None
    if len(statements) != 1:
        raise UnsafeSQL("Write exactly one statement.")
    tree = statements[0]
    if not isinstance(tree, (exp.Select, exp.Union, exp.Intersect, exp.Except)):
        raise UnsafeSQL("Only SELECT is allowed.")
    if tree.find(exp.Into, exp.Insert, exp.Update, exp.Delete, exp.Create, exp.Drop, exp.Command, exp.Copy):
        raise UnsafeSQL("Only SELECT is allowed.")
    if any(w.args.get("recursive") for w in tree.find_all(exp.With)):
        raise UnsafeSQL("Recursive queries are not allowed.")

    last = tree
    if isinstance(last, exp.Select) and not (last.args.get("from_") or last.args.get("from")) and last.find(exp.CTE):
        steps = [c.alias_or_name for c in last.find_all(exp.CTE)]
        raise UnsafeSQL(f"The last SELECT has no FROM. End the query with FROM and the step it reads, such as FROM {steps[-1]}.")

    named_steps = {c.alias_or_name.lower() for c in tree.find_all(exp.CTE)}
    for table in tree.find_all(exp.Table):
        if not isinstance(table.this, exp.Identifier):
            raise UnsafeSQL("Table functions are not allowed. Read from the mart views.")
        schema, name = table.db.lower(), table.name.lower()
        if table.catalog or (schema and schema != "mart"):
            raise UnsafeSQL("Only views in the mart schema may be read.")
        if schema == "mart" and name not in ALLOWED_VIEWS:
            raise UnsafeSQL(f"mart.{name} does not exist. Allowed: {', '.join(sorted(ALLOWED_VIEWS))}.")
        if not schema and name not in named_steps:
            raise UnsafeSQL(f"Unknown table {name!r}. Write mart. in front of view names.")
    for f in tree.find_all(exp.Func):
        if not isinstance(f, ALLOWED_FUNCTIONS):
            name = f.name if isinstance(f, exp.Anonymous) else type(f).__name__
            raise UnsafeSQL(f"The function {name} is not allowed.")
    return tree.sql(dialect="duckdb")
