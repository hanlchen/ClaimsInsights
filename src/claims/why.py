"""Split a change in cost between two years into volume, mix and average cost. No model is involved.

    volume        more or fewer claims, at the old average cost
    mix           claims moving between costlier and cheaper groups, at each group's old average cost
    average cost  each group's own average cost changing, at the new number of claims

The three always add up to the change. They show what contributed to it, never what caused it.
"""

from dataclasses import dataclass, field

from claims.build_sql import _literal
from claims.plan import CHANGES
from claims.safety.database import Database

# The groups used for mix. Approved by Han on 2026-12-24.
PARTS = {
    "medical_paid": ("medical", "claim_type", "mart.fact_medical_claim", "service_year", "paid_amount", "claim_status <> 'Pended'"),
    "pharmacy_paid": ("pharmacy", "therapeutic_class", "mart.fact_pharmacy_claim", "fill_year", "plan_paid", "TRUE"),
}
CONTRIBUTORS = ["volume", "mix", "average cost"]


@dataclass
class Split:
    part: str                      # medical or pharmacy
    old: float
    new: float
    amounts: dict[str, float]      # by contributor
    groups: list[tuple[str, float]]  # each group's own change in cost, largest first
    claims: int
    sql: str = field(repr=False, default="")


def split(rows: list[tuple[str, int, int, float, float]]) -> tuple[dict[str, float], float, float]:
    """rows: group, old claims, new claims, old cost, new cost"""
    t0, t1 = sum(r[1] for r in rows), sum(r[2] for r in rows)
    p0, p1 = sum(r[3] for r in rows), sum(r[4] for r in rows)
    if not t0 or not t1:
        raise ValueError("One of the two years has no claims, so the change cannot be split.")
    volume = t1 * p0 / t0 - p0
    # A group with no claims in the old year has no old average of its own, so it gets the overall one.
    at_old_average = sum(n1 * (c0 / n0 if n0 else p0 / t0) for _, n0, n1, c0, _ in rows)
    return {"volume": volume, "mix": at_old_average - p0 - volume, "average cost": p1 - at_old_average}, p0, p1


def explain(db: Database, catalog, metric: str, filters: list, base: int, year: int) -> list[Split]:
    found = []
    for name in CHANGES[metric][1]:
        part, group, source, year_column, paid, keep = PARTS[name]
        where = [keep, f"{year_column} IN ({base}, {year})"]
        for f in filters:
            numeric = isinstance(catalog.values[f.column][0], int)
            values = [_literal(v, numeric) for v in f.values]
            where.append(f"{f.column} IN ({', '.join(values)})" if f.op == "in"
                         else f"{f.column} {'>=' if f.op == 'at_least' else '<='} {values[0]}")
        join = " JOIN mart.dim_member USING (member_id)" if any(catalog.kind.get(f.column) == "member" for f in filters) else ""
        old, new = f"FILTER (WHERE {year_column} = {base})", f"FILTER (WHERE {year_column} = {year})"
        sql = (f"SELECT {group}, count(*) {old} AS claims_{base}, count(*) {new} AS claims_{year}, "
               f"coalesce(sum({paid}) {old}, 0) AS paid_{base}, coalesce(sum({paid}) {new}, 0) AS paid_{year} "
               f"FROM {source}{join} WHERE {' AND '.join(where)} GROUP BY {group} ORDER BY {group}")
        rows = [(r[0], r[1], r[2], float(r[3]), float(r[4])) for r in db.run(sql).rows]
        amounts, p0, p1 = split(rows)
        if abs(sum(amounts.values()) - (p1 - p0)) > 0.01:
            raise ValueError("The parts do not add up to the change.")
        groups = sorted(((r[0], r[4] - r[3]) for r in rows), key=lambda g: -abs(g[1]))
        found.append(Split(part, p0, p1, amounts, groups, sum(r[1] + r[2] for r in rows), sql))
    return found
