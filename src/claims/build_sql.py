"""Write the SQL for approved metrics. No model is involved."""

from claims.metrics import YEAR_COLUMN
from claims.plan import Catalog, Plan

MONTH_COLUMN = {"mart.fact_medical_claim": "service_month", "mart.fact_pharmacy_claim": "fill_month",
                "mart.member_month": "month_start"}


def _literal(value: str, numeric: bool) -> str:
    return str(int(value)) if numeric else "'" + value.replace("'", "''") + "'"


def grouped(catalog: Catalog, plan: Plan, source: str, expressions: str) -> str:
    """One SELECT on one table, with the plan's period, filters and groups."""
    names = {"year": YEAR_COLUMN[source], "month": MONTH_COLUMN[source]}
    where = [f"{names['year']} IN ({', '.join(str(int(y)) for y in plan.years)})"]
    for f in plan.filters:
        numeric = isinstance(catalog.values[f.column][0], int)
        values = [_literal(v, numeric) for v in f.values]
        where.append(f"{f.column} IN ({', '.join(values)})" if f.op == "in"
                     else f"{f.column} {'>=' if f.op == 'at_least' else '<='} {values[0]}")
    if "denial_code" in plan.group_by:
        where.append("denial_code IS NOT NULL")
    used = set(plan.group_by) | {f.column for f in plan.filters}
    join = " JOIN mart.dim_member USING (member_id)" if any(catalog.kind.get(c) == "member" for c in used) else ""
    columns = [f"{names[c]} AS {c}" if c in names else c for c in plan.group_by]
    group = f" GROUP BY {', '.join(names.get(c, c) for c in plan.group_by)}" if plan.group_by else ""
    return f"SELECT {', '.join(columns + [expressions])} FROM {source}{join} WHERE {' AND '.join(where)}{group}"


def _bases(catalog: Catalog, name: str) -> list[str]:
    m = catalog.metrics[name]
    inner = m.get("parts") or ([m["numerator"], m["denominator"]] if "numerator" in m else None)
    return [b for p in inner for b in _bases(catalog, p)] if inner else [name]


def _formula(catalog: Catalog, name: str) -> str:
    m = catalog.metrics[name]
    if "parts" in m:
        return "(" + " + ".join(_formula(catalog, p) for p in m["parts"]) + ")"
    if "numerator" in m:
        return f"{float(m['scale'])} * {_formula(catalog, m['numerator'])} / nullif({_formula(catalog, m['denominator'])}, 0)"
    return f"coalesce(step_{name}.v, 0)" if m["unit"] not in ("percent", "days") and " per " not in m["unit"] else f"step_{name}.v"


def metric_sql(catalog: Catalog, plan: Plan) -> str:
    """The whole query. Each base number is worked out in its own step before joining, so no claim is repeated."""
    bases = list(dict.fromkeys(b for m in plan.metrics for b in _bases(catalog, m)))
    if plan.group_by and not {"year", "month"} & set(plan.group_by):
        order = f" ORDER BY {plan.metrics[0]} DESC, {', '.join(plan.group_by)}"  # highest first
    else:
        order = f" ORDER BY {', '.join(plan.group_by)}" if plan.group_by else ""
    if bases == plan.metrics and len(bases) == 1:
        m = catalog.metrics[bases[0]]
        return grouped(catalog, plan, m["source"], f"{m['expression']} AS {bases[0]}") + order
    steps = [f"step_{b} AS ({grouped(catalog, plan, catalog.metrics[b]['source'], catalog.metrics[b]['expression'] + ' AS v')})"
             for b in bases]
    link = f" USING ({', '.join(plan.group_by)})" if plan.group_by else ""
    tables = f"step_{bases[0]}" + "".join(
        f" {'FULL JOIN' if link else 'CROSS JOIN'} step_{b}{link}" for b in bases[1:])
    columns = plan.group_by + [f"{_formula(catalog, m)} AS {m}" for m in plan.metrics]
    return f"WITH {', '.join(steps)} SELECT {', '.join(columns)} FROM {tables}{order}"
