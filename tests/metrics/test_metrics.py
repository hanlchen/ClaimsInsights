"""Every metric is recalculated from the CSV files in plain Python and compared with its approved SQL."""

import csv
from collections import defaultdict
from datetime import date

import duckdb
import pytest
import yaml

from claims.ingest.build import ROOT, build
from claims.metrics import load, scalar_sql

RAW = ROOT / "data" / "raw"
pytestmark = pytest.mark.skipif(not (RAW / "members.csv").exists(), reason="run claims-build first")
SPEC = load()
METRICS = SPEC["metrics"]
EXAMPLES = yaml.safe_load((ROOT / "tests" / "metrics" / "examples.yml").read_text())


@pytest.fixture(scope="module")
def con(tmp_path_factory):
    db = tmp_path_factory.mktemp("db") / "claims.duckdb"
    build(RAW, db)
    with duckdb.connect(str(db), read_only=True) as c:
        yield c


def run(con, name, year, where="TRUE"):
    return float(con.execute(f"SELECT ({scalar_sql(METRICS, name, year, where)})").fetchone()[0])


def by_hand(year, state=None):
    def read(name):
        with open(RAW / f"{name}.csv", newline="") as f:
            return list(csv.DictReader(f))

    members = {r["member_id"] for r in read("members") if state in (None, r["state"])}
    med = [r for r in read("medical_claims") if r["member_id"] in members and r["service_date_from"][:4] == str(year)]
    rx = [r for r in read("pharmacy_claims") if r["member_id"] in members and r["fill_date"][:4] == str(year)]
    status = defaultdict(list)
    for r in med:
        status[r["claim_status"]].append(r)
    settled = status["Paid"] + status["Denied"] + status["Adjusted"]
    days = [(date.fromisoformat(r["adjudication_date"]) - date.fromisoformat(r["service_date_from"])).days
            for r in settled]
    v = {
        "denial_rate": 100 * len(status["Denied"]) / len(settled),
        "denied_dollars": sum(float(r["billed_amount"]) for r in status["Denied"]),
        "medical_paid": sum(float(r["paid_amount"]) for r in settled),
        "pharmacy_paid": sum(float(r["plan_paid"]) for r in rx),
        "member_months": len(members) * 12,  # everyone is enrolled throughout
        "er_visits": len({(r["member_id"], r["service_date_from"]) for r in med if r["er_flag"] == "1"}),
        "inpatient_admissions": len({(r["member_id"], r["service_date_from"]) for r in med
                                     if r["claim_type"] == "Institutional-IP"}),
        "avg_days_to_adjudicate": sum(days) / len(days),
        "medical_member_cost": sum(float(r["member_oop"]) for r in status["Paid"] + status["Adjusted"]),
    }
    v["denied_claims"], v["claim_count"] = len(status["Denied"]), len(med)
    v["cost_per_claim"] = v["medical_paid"] / len(settled)
    v["claims_per_member"] = len(med) / len(members)  # one full year
    v["total_cost"] = v["medical_paid"] + v["pharmacy_paid"]
    for new, old in [("medical_pmpm", "medical_paid"), ("pharmacy_pmpm", "pharmacy_paid"), ("total_pmpm", "total_cost")]:
        v[new] = v[old] / v["member_months"]
    v["er_visits_per_1000"] = 12000 * v["er_visits"] / v["member_months"]
    v["inpatient_admissions_per_1000"] = 12000 * v["inpatient_admissions"] / v["member_months"]
    return v


@pytest.mark.parametrize("year,state", [(2021, "TX"), (2021, None), (2022, None), (2023, None)])
def test_sql_matches_a_calculation_by_hand(con, year, state):
    hand = by_hand(year, state)
    assert hand.keys() == METRICS.keys()
    where = f"state = '{state}'" if state else "TRUE"
    for name, value in hand.items():
        assert run(con, name, year, where) == pytest.approx(value, rel=1e-9), name


def test_every_metric_has_a_correct_worked_example(con):
    scope, results = EXAMPLES["scope"], EXAMPLES["results"]
    assert results.keys() == METRICS.keys()
    for name, value in results.items():
        assert run(con, name, scope["year"], f"state = '{scope['state']}'") == pytest.approx(value, abs=0.005), name


def test_definitions_are_complete(con):
    for name, m in METRICS.items():
        assert {"name", "meaning", "unit", "breakdowns", "caveats"} <= m.keys(), name
        assert ("source" in m) + ("numerator" in m) + ("parts" in m) == 1, name
        assert set(m["breakdowns"]) <= SPEC["breakdowns"].keys(), name
        for ref in m.get("parts", []) + [m[k] for k in ("numerator", "denominator") if k in m]:
            assert ref in METRICS, name


def test_breakdown_columns_exist(con):
    where = {"member": "dim_member", "medical_claim": "fact_medical_claim", "denial": "fact_medical_claim", "provider": "fact_medical_claim",
             "pharmacy_claim": "fact_pharmacy_claim"}
    for group, view in where.items():
        have = {r[0] for r in con.execute(f"DESCRIBE mart.{view}").fetchall()}
        assert set(SPEC["breakdowns"][group]) <= have, group
