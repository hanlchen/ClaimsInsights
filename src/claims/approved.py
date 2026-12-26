"""Keep custom SQL to the approved definitions. If a query works out an approved metric, it has to use its formula."""

import re

import sqlglot
from sqlglot import exp

from claims.plan import Catalog


def _is_rate(m: dict) -> bool:
    return m["unit"] == "percent" or " per " in m["unit"] or m["unit"] == "days"


def leaves(catalog: Catalog, key: str) -> list[str]:
    """The formulas a metric is made of."""
    m = catalog.metrics[key]
    if "expression" in m:
        return [m["expression"]]
    return [f for part in m.get("parts") or [m["numerator"], m["denominator"]] for f in leaves(catalog, part)]


def formulas_text(catalog: Catalog) -> str:
    """What the SQL Analyst reads: every approved metric with its formula."""
    lines = []
    for key, m in catalog.metrics.items():
        if "part_of" in m:
            continue
        if "expression" in m:
            how = f"FROM {m['source']}: {' '.join(m['expression'].split())}"
        elif "parts" in m:
            how = " + ".join(m["parts"]) + ", each worked out in its own CTE"
        else:
            how = f"{m['scale']} * {m['numerator']} / {m['denominator']}, each worked out in its own CTE"
        lines.append(f"- {key} ({m['name']}, {m['unit']}): {how}")
    return "\n".join(lines)


def _bare(node: exp.Expression) -> str:
    node = node.copy()
    for c in [node, *node.find_all(exp.Column)]:
        if isinstance(c, exp.Column):
            c.set("table", None)
            c.set("this", exp.to_identifier(c.name.lower()))
    return node.sql(dialect="duckdb", normalize_functions="upper")


def _denial_shape(tree: exp.Expression) -> bool:
    """Denied claims divided by claims, however it is written."""
    for d in tree.find_all(exp.Div):
        def words(side):
            return {str(x.this) for x in side.find_all(exp.Literal) if x.is_string}
        if words(d.this) == {"Denied"} and d.expression.find(exp.Count, exp.Sum) and words(d.expression) != {"Denied"}:
            return True
        # The average of a 0 or 1 for denied is the same thing.
    return any(a.find(exp.Case) and {str(x.this) for x in a.find_all(exp.Literal) if x.is_string} == {"Denied"} for a in tree.find_all(exp.Avg))


def metric_used(catalog: Catalog, sql: str, request: str, claimed: str = "") -> str:
    """The approved metric this query works out, or "". Not left to the model: the request and the shape of the query count too."""
    named = [k for k, m in catalog.metrics.items() if _is_rate(m) and "part_of" not in m
             and re.search(rf"\b({re.escape(m['name'])}|{k})\b", request, re.I)]
    if named and not re.search(r"\bmultipl\w+ (?:\w+ )?by (?!\d)|\btimes (?!\d)", request, re.I):  # a rate multiplied back is a total, not the rate
        return max(named, key=lambda k: len(catalog.metrics[k]["name"]))
    if _denial_shape(sqlglot.parse_one(sql, read="duckdb")):
        return "denial_rate"
    return claimed if claimed in catalog.metrics else ""


def is_difference(catalog: Catalog, sql: str, key: str) -> bool:
    """Whether the value is one number minus another, such as 2023 minus 2022. Then it is a change in the metric, not the metric."""
    tree = sqlglot.parse_one(sql, read="duckdb")
    formulas = {_bare(sqlglot.parse_one(f, read="duckdb")) for f in leaves(catalog, key)}
    node, seen = tree.selects[-1], set()
    while True:
        node = node.unalias()
        if isinstance(node, (exp.Abs, exp.Round, exp.Paren, exp.Coalesce)):
            node = node.this
        elif isinstance(node, exp.Column) and node.name not in seen:
            seen.add(node.name)
            made = [a for a in tree.find_all(exp.Alias) if a.alias == node.name and not isinstance(a.this, exp.Column)]
            if not made:
                return False
            node = made[-1]
        else:
            return isinstance(node, exp.Sub) and _bare(node) not in formulas


def problem(catalog: Catalog, sql: str, key: str) -> str | None:
    """Why this query does not follow the approved definition, or None."""
    tree = sqlglot.parse_one(sql, read="duckdb")
    name = catalog.metrics[key]["name"]
    for formula in leaves(catalog, key):
        want = sqlglot.parse_one(formula, read="duckdb")
        ways = {_bare(want)}
        if isinstance(want, exp.Coalesce):
            ways.add(_bare(want.this))
        if not any(_bare(n) in ways for n in tree.walk() if isinstance(n, (type(want), type(want.this)))):
            return (f"This is the approved metric {name!r}, so use its formula exactly: {' '.join(formula.split())}. "
                    "Only add table aliases. Choose the members or claims it covers in WHERE or in a step before it.")
    leaf_text = " ".join(leaves(catalog, key))
    for select in tree.find_all(exp.Select):
        where = select.args.get("where")
        if where and any(c.name.lower() == "claim_status" for c in where.find_all(exp.Column)):
            return f"Do not filter on claim_status in WHERE. The formula of {name!r} already handles it." if "claim_status" in leaf_text \
                else f"Do not filter on claim_status in WHERE. {name!r} counts every status."
    return None


def unit(catalog: Catalog, key: str) -> str:
    u = catalog.metrics[key]["unit"]
    return next((x for x in ("percent", "dollars", "days") if u.startswith(x)), "claims" if u == "claims" else "number")
