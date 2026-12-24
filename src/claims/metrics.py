"""Load the approved metric definitions and turn one into SQL."""

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
METRICS_FILE = ROOT / "config" / "metrics.yml"

# The year column of each table a metric can read.
YEAR_COLUMN = {
    "mart.fact_medical_claim": "service_year",
    "mart.fact_pharmacy_claim": "fill_year",
    "mart.member_month": "year",
}


def load(path: Path = METRICS_FILE) -> dict:
    return yaml.safe_load(path.read_text())


def scalar_sql(metrics: dict, name: str, year: int, member_filter: str = "TRUE") -> str:
    """SQL for one metric, one year and one group of members. Each part is worked out on its own table."""
    m = metrics[name]
    if "parts" in m:
        return "\n+ ".join(f"({scalar_sql(metrics, p, year, member_filter)})" for p in m["parts"])
    if "numerator" in m:
        top = scalar_sql(metrics, m["numerator"], year, member_filter)
        bottom = scalar_sql(metrics, m["denominator"], year, member_filter)
        return f"{m['scale']} * ({top})\n/ nullif(({bottom}), 0)"
    return (
        f"SELECT {m['expression']}\nFROM {m['source']} JOIN mart.dim_member USING (member_id)\n"
        f"WHERE {YEAR_COLUMN[m['source']]} = {year} AND {member_filter}"
    )
