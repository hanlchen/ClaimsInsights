"""Facts about a finished build, and the data-quality report made from them."""

import hashlib

import duckdb

from claims.ingest.schema import REVISION

MEDICAL_WARNINGS = {
    "dq_outside_enrollment": "Service date outside enrollment",
    "dq_service_end_before_start": "Service ends before it starts",
    "dq_adjudicated_before_service": "Adjudicated before the service started",
    "dq_adjudicated_before_service_end": "Adjudicated before the service ended",
    "dq_paid_above_allowed": "Paid above allowed",
    "dq_allowed_above_billed": "Allowed above billed",
    "dq_member_cost_above_allowed": "Member cost above allowed",
    "dq_paid_plus_member_not_allowed": "Paid + member cost does not equal allowed",
    "dq_denied_with_payment": "Denied, but has a paid amount",
    "dq_denied_with_member_cost": "Denied, but has a member cost",
    "dq_pended_with_payment": "Pended, but has a paid amount",
    "dq_unknown_provider": "Provider not in the provider file",
    "dq_network_differs_from_provider": "Network status differs from the provider record",
    "dq_specialty_differs_from_provider": "Specialty differs from the provider record",
}
PHARMACY_WARNINGS = {
    "dq_outside_enrollment": "Fill date outside enrollment",
    "dq_paid_before_fill": "Paid before the fill",
    "dq_copay_above_gross": "Copay above the gross amount",
    "dq_plan_paid_not_net_of_dir": "Plan paid is not gross - copay - DIR fees (floored at 0)",
}


def collect(con: duckdb.DuckDBPyConnection) -> dict:
    def one(sql):
        return con.execute(sql).fetchone()

    def warnings(table, names):
        total = one(f"SELECT count(*) FROM clean.{table}")[0]
        return [(label, one(f"SELECT sum({col}) FROM clean.{table}")[0], total) for col, label in names.items()]

    tables = [f"{s}.{t}" for s, t in con.execute(
        "SELECT table_schema, table_name FROM information_schema.tables ORDER BY 1, 2").fetchall()]
    prints = {t: fingerprint(con, t) for t in tables}
    return {
        "rows": {t: one(f"SELECT count(*) FROM {t}")[0] for t in tables},
        "medical_warnings": warnings("medical_claims", MEDICAL_WARNINGS),
        "pharmacy_warnings": warnings("pharmacy_claims", PHARMACY_WARNINGS),
        "medical_by_year": con.execute(
            """SELECT service_year, count(*), sum(billed_amount), sum(allowed_amount), sum(paid_amount),
                      sum(paid_amount) FILTER (claim_status = 'Pended')
               FROM mart.fact_medical_claim GROUP BY 1 ORDER BY 1""").fetchall(),
        "pharmacy_by_year": con.execute(
            """SELECT fill_year, count(*), sum(gross_amount_due), sum(copay_amount), sum(dir_fee_amount),
                      sum(plan_paid)
               FROM mart.fact_pharmacy_claim GROUP BY 1 ORDER BY 1""").fetchall(),
        "status": con.execute(
            """SELECT claim_status, count(*), sum(billed_amount), sum(paid_amount), sum(member_oop)
               FROM mart.fact_medical_claim GROUP BY 1 ORDER BY 2 DESC""").fetchall(),
        "member_months": con.execute(
            "SELECT year, count(*) FROM mart.member_month GROUP BY 1 ORDER BY 1").fetchall(),
        "age_band_fixed": one("SELECT count(*) FROM raw.members WHERE age_band IS NULL")[0],
        "fraud_none": one("SELECT count(*) FROM raw.medical_claims WHERE fraud_pattern_type = 'None'")[0],
        "fingerprint": hashlib.sha256(repr(sorted(prints.items())).encode()).hexdigest()[:16],
    }


def fingerprint(con: duckdb.DuckDBPyConnection, table: str) -> str:
    """Hash of every value in a table, whatever the row order. Load time is the only thing left out."""
    skip = "EXCLUDE (_loaded_at)" if table.startswith("raw.") else ""
    h = hashlib.sha256()
    for (row,) in con.execute(
        f"SELECT md5(t::VARCHAR) FROM (SELECT * {skip} FROM {table}) t ORDER BY 1").fetchall():
        h.update(row.encode())
    return h.hexdigest()


def _table(head: list[str], rows) -> str:
    def cell(v):
        if v is None:
            return "0"
        if isinstance(v, int) and not 2020 < v < 2024:
            return f"{v:,}"
        return f"{v:,.2f}" if hasattr(v, "quantize") else str(v)

    align = ["---"] + ["---:"] * (len(head) - 1)
    return "\n".join("| " + " | ".join(r) + " |" for r in [head, align, *([cell(v) for v in r] for r in rows)])


def _warning_table(rows) -> str:
    return _table(["Check", "Rows", "Share"], [(label, int(n), f"{100 * n / total:.1f}%") for label, n, total in rows])


def to_markdown(f: dict) -> str:
    return f"""# Data-quality report

Written by `uv run claims-build`. Do not edit by hand.

Dataset revision `{REVISION}`. Build fingerprint `{f['fingerprint']}`: the same data and code always give the same value.

**All blocking checks passed:** checksums, row and column counts, unique and complete keys, every claim and adherence row has a member, all dates and numbers valid, no unexpected status, payer or network values, every denial code has a description, no rows lost.

## Rows

{_table(["Table", "Rows"], f["rows"].items())}

## Warnings: medical claims

These rows are flagged and kept.

{_warning_table(f["medical_warnings"])}

## Warnings: pharmacy claims

{_warning_table(f["pharmacy_warnings"])}

## Values changed during cleaning

- `age_band` blank for age 0, set to `0-17`: {f['age_band_fixed']} members.
- `fraud_pattern_type` text "None", set to NULL: {f['fraud_none']:,} claims.

## Totals

Medical claims by service year, all statuses:

{_table(["Year", "Claims", "Billed", "Allowed", "Paid", "of which Pended"], f["medical_by_year"])}

Pharmacy claims by fill year. Plan paid is after DIR fees:

{_table(["Year", "Claims", "Gross", "Copay", "DIR fees", "Plan paid"], f["pharmacy_by_year"])}

Medical claims by status:

{_table(["Status", "Claims", "Billed", "Paid", "Member cost"], f["status"])}

Member months:

{_table(["Year", "Member months"], f["member_months"])}
"""
