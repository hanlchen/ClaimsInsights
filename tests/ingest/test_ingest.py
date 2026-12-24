"""Uses the real pinned files in data/raw. Run `uv run claims-build` once to download them."""

import csv
import dataclasses
import shutil
from decimal import Decimal

import duckdb
import pytest

from claims.ingest.build import ROOT, IngestError, build, main, sha256
from claims.ingest.schema import SOURCES

RAW = ROOT / "data" / "raw"
pytestmark = pytest.mark.skipif(not (RAW / "members.csv").exists(), reason="run claims-build first")


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    db = tmp_path_factory.mktemp("db") / "claims.duckdb"
    facts = build(RAW, db)
    with duckdb.connect(str(db), read_only=True) as con:
        yield con, facts, db


def read(name):
    with open(RAW / f"{name}.csv", newline="") as f:
        return list(csv.DictReader(f))


def test_two_builds_are_identical(built, tmp_path):
    _, facts, _ = built
    assert build(RAW, tmp_path / "second.duckdb") == facts


def test_totals_match_the_csv_files_read_without_duckdb(built):
    con, _, _ = built
    for table, view, cols in [
        ("medical_claims", "fact_medical_claim", ["billed_amount", "allowed_amount", "paid_amount", "member_oop"]),
        ("pharmacy_claims", "fact_pharmacy_claim", ["gross_amount_due", "copay_amount", "plan_paid"]),
    ]:
        rows = read(table)
        for col in cols:
            assert con.execute(f"SELECT sum({col}) FROM mart.{view}").fetchone()[0] == sum(
                Decimal(r[col]) for r in rows), col


def test_codes_keep_leading_zeros(built):
    con, _, _ = built
    want = {r["ndc_11"] for r in read("pharmacy_claims")}
    assert {r[0] for r in con.execute("SELECT DISTINCT ndc_11 FROM mart.fact_pharmacy_claim").fetchall()} == want
    assert any(c.startswith("0") for c in want)
    assert con.execute("SELECT count(*) FROM mart.fact_medical_claim WHERE revenue_code LIKE '0%'").fetchone()[0] == 5804


def test_traps_are_handled(built):
    con, _, _ = built
    assert con.execute("SELECT DISTINCT age_band FROM mart.dim_member WHERE age = 0").fetchall() == [("0-17",)]
    assert con.execute("SELECT count(*) FROM clean.medical_claims WHERE fraud_pattern_type = 'None'").fetchone()[0] == 0
    assert con.execute("SELECT count(*) FROM clean.medical_claims WHERE (fraud_label = 1) <> "
                       "(fraud_pattern_type IS NOT NULL)").fetchone()[0] == 0


def test_mart_hides_what_agents_must_not_see(built):
    con, _, _ = built
    cols = {r[0] for r in con.execute(
        "SELECT column_name FROM information_schema.columns WHERE table_schema = 'mart'").fetchall()}
    hidden = {"zip_code", "plan_id", "billing_npi", "prescriber_npi", "pharmacy_npi", "nucc_taxonomy",
              "auth_number", "fraud_pattern_type", "pdc", "mpr", "adherence_flag_pdc80"}
    assert not cols & hidden
    assert not [c for c in cols if c.startswith(("ccw_", "hedis_"))]


# --- every blocking rule must stop the build ---

def edit(name, column, value, row=0):
    def change(raw_dir):
        path = raw_dir / f"{name}.csv"
        with open(path, newline="") as f:
            rows = list(csv.reader(f))
        rows[row + 1][rows[0].index(column)] = value
        with open(path, "w", newline="") as f:
            csv.writer(f).writerows(rows)
    return change


def drop_last_row(raw_dir):
    path = raw_dir / "providers.csv"
    path.write_text("".join(path.read_text().splitlines(keepends=True)[:-1]))


def drop_last_column(raw_dir):
    path = raw_dir / "providers.csv"
    path.write_text("".join(line.rsplit(",", 1)[0] + "\n" for line in path.read_text().splitlines()))


BROKEN = {
    "missing row": (drop_last_row, "expected 150 rows"),
    "missing column": (drop_last_column, "x 7 columns, found 150 x 6"),
    "duplicate key": (edit("medical_claims", "claim_id", "CLM0000000002"), "duplicated keys"),
    "blank key": (edit("medical_claims", "claim_id", ""), "blank key"),
    "duplicate adherence key": (edit("adherence", "therapeutic_class", "Antibiotics"), "duplicated keys"),
    "claim without a member": (edit("pharmacy_claims", "member_id", "MBR99999999"), "no matching member"),
    "impossible date": (edit("medical_claims", "service_date_from", "2021-02-30"), "not a valid DATE"),
    "other date format": (edit("pharmacy_claims", "fill_date", "12/13/2022"), "not a valid DATE"),
    "blank date": (edit("medical_claims", "adjudication_date", ""), "not a valid DATE"),
    "text in an amount": (edit("medical_claims", "paid_amount", "abc"), "not a valid DECIMAL"),
    "amount that would be rounded": (edit("medical_claims", "paid_amount", "103.805"), "not a valid DECIMAL"),
    "flag that is not 0 or 1": (edit("medical_claims", "er_flag", "2"), "not a valid FLAG"),
    "unexpected status": (edit("medical_claims", "claim_status", "Reversed"), "unexpected values"),
    "unexpected payer": (edit("members", "payer_type", "tricare"), "unexpected values"),
    "unexpected network": (edit("medical_claims", "network_status", "Unknown"), "unexpected values"),
    "unknown denial code": (edit("medical_claims", "denial_code_carc", "CO-999"), "without a description"),
}


@pytest.mark.parametrize("name", BROKEN)
def test_bad_data_stops_the_build(name, tmp_path):
    change, message = BROKEN[name]
    raw = tmp_path / "raw"
    shutil.copytree(RAW, raw)
    change(raw)
    # Accept the new checksum, so that the rule itself is what gets tested.
    sources = [dataclasses.replace(s, sha256=sha256(raw / f"{s.name}.csv")) for s in SOURCES]
    db = tmp_path / "claims.duckdb"
    db.write_text("previous database")
    with pytest.raises(IngestError, match=message):
        build(raw, db, sources)
    assert db.read_text() == "previous database"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["claims.duckdb", "raw"]


def test_changed_file_fails_the_command(tmp_path, capsys):
    raw = tmp_path / "raw"
    shutil.copytree(RAW, raw)
    edit("members", "age", "62")(raw)
    import sys
    argv, sys.argv = sys.argv, ["claims-build", "--raw-dir", str(raw), "--db", str(tmp_path / "x.duckdb"),
                                "--report", str(tmp_path / "r.md")]
    try:
        assert main() == 1
    finally:
        sys.argv = argv
    assert "checksum" in capsys.readouterr().err
    assert not (tmp_path / "x.duckdb").exists() and not (tmp_path / "r.md").exists()


def test_warnings_are_counted_and_rows_kept(tmp_path):
    raw = tmp_path / "raw"
    shutil.copytree(RAW, raw)
    edit("medical_claims", "service_date_from", "2019-06-01")(raw)
    edit("medical_claims", "service_date_to", "2019-05-01")(raw)
    edit("medical_claims", "provider_specialty", "Dermatology")(raw)
    sources = [dataclasses.replace(s, sha256=sha256(raw / f"{s.name}.csv")) for s in SOURCES]
    facts = build(raw, tmp_path / "claims.duckdb", sources)
    counts = {label: n for label, n, _ in facts["medical_warnings"]}
    assert counts["Service date outside enrollment"] == 1
    assert counts["Service ends before it starts"] == 1
    assert counts["Specialty differs from the provider record"] == 1
    assert facts["rows"]["clean.medical_claims"] == 12845
