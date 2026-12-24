"""Work out which claims and members are behind each row of a query that a model wrote.

The query is copied, and every step of the copy also passes along the claims and members it read. Joins, filters and
groups then apply to them exactly as they do to the value. The model never has to count anything itself.
"""

from dataclasses import dataclass

import sqlglot
from sqlglot import exp

from claims.safety.database import Database

CLAIM_ID = {"fact_medical_claim": "claim_id", "fact_pharmacy_claim": "rx_claim_id"}
HAS_MEMBERS = {*CLAIM_ID, "dim_member", "member_month"}


class CannotTrace(Exception):
    """The message is safe to show to the model as a reason to retry."""


@dataclass
class Carried:
    claims: str | None    # column holding the claims behind a row, or None when the step reads no claims
    members: str | None
    one_row: bool


def _aggregates(select: exp.Select) -> bool:
    parts = [*select.expressions, *([select.args["having"]] if select.args.get("having") else [])]
    return any(f.find_ancestor(exp.Select) is select and not isinstance(f.parent, exp.Window)
               and not (isinstance(f.parent, exp.Filter) and isinstance(f.parent.parent, exp.Window))
               for p in parts for f in p.find_all(exp.AggFunc))


def _carry(select: exp.Expression, steps: dict[str, Carried], number: int, grouped: bool) -> Carried:
    if not isinstance(select, exp.Select):
        raise CannotTrace("Do not use UNION, INTERSECT or EXCEPT. Use CASE or named steps (CTEs) that are joined.")
    origin = select.args.get("from_") or select.args.get("from")
    sources = [origin.this, *(j.this for j in select.args.get("joins") or [])] if origin else []
    if not sources or any(not isinstance(s, exp.Table) for s in sources):
        raise CannotTrace("Read the data in FROM, from views or named steps (CTEs), not from subqueries.")

    found = []  # for each source: claims, members, one_row
    for s in sources:
        name, alias = s.name.lower(), s.alias_or_name
        if s.db:
            found.append((f"[{alias}.{CLAIM_ID[name]}]" if name in CLAIM_ID else None,
                          f"[{alias}.member_id]" if name in HAS_MEMBERS else None, False))
        else:
            c = steps[name]
            found.append((c.claims and f"{alias}.{c.claims}", c.members and f"{alias}.{c.members}", c.one_row))
    # In a grouped result, a one-row total joined to every group is not what is behind each group.
    kept = [f for f in found if not f[2]] if grouped and any(not f[2] and (f[0] or f[1]) for f in found) else found

    aggregate, group = _aggregates(select), select.args.get("group")
    if select.args.get("distinct"):  # SELECT DISTINCT with an extra column would no longer be distinct, so group instead
        if group or aggregate or select.find(exp.Window) or any(e.is_star for e in select.expressions):
            raise CannotTrace("Use GROUP BY in its own named step (CTE) instead of this SELECT DISTINCT.")
        select.set("distinct", None)
        group = exp.Group(expressions=[e.unalias().copy() for e in select.expressions])
        select.set("group", group)

    names = []
    for kind, at in (("claims", 0), ("members", 1)):
        lists = [f[at] for f in kept if f[at]]
        if not lists:
            names.append(None)
            continue
        together = lists[0]
        for x in lists[1:]:
            together = f"list_concat({together}, {x})"
        name = f"__{kind}_{number}"
        whole = f"flatten(list({together}))" if aggregate or group else together
        select.append("expressions", sqlglot.parse_one(f"list_distinct({whole}) AS {name}", read="duckdb"))
        names.append(name)
    return Carried(*names, one_row=(aggregate and not group) or all(f[2] for f in found))


def claims_behind(sql: str, group_by: list[str], db: Database) -> dict[tuple, tuple[int | None, int]]:
    """For each group: how many different claims (None if the query reads no claims) and members are behind the value."""
    tree = sqlglot.parse_one(sql, read="duckdb")
    steps: dict[str, Carried] = {}
    top = tree.args.get("with_") or tree.args.get("with")
    for i, cte in enumerate(top.expressions if top else []):
        if cte.args["alias"].args.get("columns") or cte.this.args.get("with_") or cte.this.args.get("with"):
            raise CannotTrace("Keep all named steps (CTEs) at the top, each as name AS (SELECT ...).")
        steps[cte.alias.lower()] = _carry(cte.this, steps, i, bool(group_by))
    last = _carry(tree, steps, len(steps), bool(group_by))
    if not last.members:
        raise CannotTrace("Read the claims or members in FROM, so that the claims behind the value can be counted.")
    # Only the group columns and two counts leave the database, never the lists.
    if top:
        tree.set("with_" if tree.args.get("with_") else "with", None)
    before = (top.sql(dialect="duckdb") + ", " if top else "WITH ") + f"__traced AS ({tree.sql(dialect='duckdb')}) "
    claims = f"coalesce(len({last.claims}), 0)" if last.claims else "NULL"
    columns = ", ".join([f'"{g}"' for g in group_by] + [claims, f"coalesce(len({last.members}), 0)"])
    n = len(group_by)
    return {r[:n]: (r[n], r[n + 1]) for r in db.run(f"{before}SELECT {columns} FROM __traced").rows}
