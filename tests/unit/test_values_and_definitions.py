"""Values must exist, nothing found is looked into, and custom SQL keeps to the approved formulas. No model is called."""

import pytest

from claims import approved, checks
from claims.agents.graph import NOTHING, Assistant
from claims.lineage import claims_behind
from claims.safety.sql_guard import check

RX, MED = "mart.fact_pharmacy_claim", "mart.fact_medical_claim"


@pytest.fixture(scope="module")
def app():
    return Assistant(model=object())


# ---------- values ----------

@pytest.mark.parametrize("column,value,says", [
    ("drug_name_generic", "Metformin", "'Metformin 500mg'"),
    ("drug_name_generic", "Glucophage", "drug_name_generic 'Metformin 500mg'"),   # a brand name
    ("drug_name_generic", "Metfromin 500mg", "'Metformin 500mg'"),               # a typing mistake
    ("state", "Ohio", "'OH'"), ("therapeutic_class", "Statin", "'Statins'"), ("claim_status", "denied", "'Denied'"),
    ("race_ethnicity", "Hispanic", "'Hispanic/Latino'"), ("drg_code", "999", "no value '999'"),
    ("member_id", "nobody", "no value 'nobody'"), ("service_units", "9", "1, 2, 3"), ("billed_amount", "99999999", "goes from"),
])
def test_unknown_values_get_the_closest_ones(app, column, value, says):
    assert says in app.catalog.check.problem(column, value)


@pytest.mark.parametrize("column,value", [("drug_name_generic", "Metformin 500mg"), ("state", "OH"), ("drg_code", "871"), ("service_units", "2"),
                                          ("fill_year", "2021"), ("claim_status", "Denied")])
def test_real_values_pass(app, column, value):
    assert app.catalog.check.problem(column, value) is None


@pytest.mark.parametrize("where,wrong", [
    ("p.drug_name_generic = 'Metformin'", True), ("p.drug_name_generic IN ('Metformin 500mg', 'Nothing 5mg')", True),
    ("p.drug_name_generic <> 'Metformin'", True), ("lower(p.drug_name_generic) = 'metformin 500mg'", False),
    ("p.drug_name_generic LIKE '%metformin%'", True), ("p.drug_name_generic ILIKE '%metformin%'", False),
    ("p.pharmacy_type = 'Mail'", True), ("p.pharmacy_type = 'Mail Order' AND p.fill_year = 2021", False), ("p.fill_year = 2031", True),
])
def test_values_inside_sql(app, where, wrong):
    assert bool(app.catalog.check.check_sql(f"SELECT sum(p.plan_paid) AS value FROM {RX} p WHERE {where}")[0]) == wrong


def test_a_renamed_column_and_a_pattern(app):
    sql = f"WITH x AS (SELECT p.drug_name_generic AS drug FROM {RX} p) SELECT count(*) AS value FROM x WHERE x.drug = 'Metformin'"
    assert app.catalog.check.check_sql(sql)[0]
    matched = app.catalog.check.check_sql(f"SELECT 1 AS value FROM {RX} p WHERE p.drug_name_generic ILIKE '%insulin%'")[1]
    assert "Insulin Aspart, Insulin Glargine 100u/mL" in matched[0]


@pytest.mark.parametrize("thing,there", [("Glucophage", True), ("metformin", True), ("Ohio", True), ("Motrin", False), ("Alaska", False), ("ibuprofen", False)])
def test_not_in_the_data_has_to_be_true(app, thing, there):
    assert bool(app.catalog.check.in_data(thing)) == there


def test_every_short_list_is_in_both_prompts(app):
    text, planner = app.catalog.values_text, app.catalog.describe()
    for view in app.catalog.data.values():
        for name, c in view["columns"].items():
            if c["type"] == "VARCHAR" and c["distinct"] <= 60:
                assert all(str(v) in text for v in c["values"]), name
    assert text in planner and "drug_name_generic" in text


# ---------- nothing found ----------

def test_each_filter_is_tried_alone(app):
    alone = app.catalog.check.each_filter_alone
    empty, fine = alone(f"SELECT count(*) AS value FROM {MED} f WHERE f.claim_type = 'Professional' AND f.length_of_stay > 0")
    assert not empty and len(fine) == 2
    empty, _ = alone(f"SELECT count(*) AS value FROM {MED} f WHERE f.service_units > 3 AND f.er_flag = 1")
    assert empty == ["f.service_units > 3"]
    empty, _ = alone(f"SELECT count(*) AS value FROM {MED} f WHERE f.service_year = 2021 AND f.service_year = 2022")
    assert empty  # a contradiction


# ---------- approved formulas ----------

INSULIN = f"WITH i AS (SELECT DISTINCT p.member_id FROM {RX} p WHERE p.therapeutic_class = 'Insulins' AND p.fill_year = 2021) "
RATE = "100.0 * count(*) FILTER (WHERE f.claim_status = 'Denied') / nullif(count(*) FILTER (WHERE f.claim_status IN ('Paid', 'Denied', 'Adjusted')), 0)"
FROM_I = f"FROM {MED} f JOIN i ON i.member_id = f.member_id WHERE f.service_year = 2021"


@pytest.mark.parametrize("sql,good", [
    (f"{INSULIN}SELECT {RATE} AS value {FROM_I}", True),
    (f"{INSULIN}SELECT 100.0 * count(*) FILTER (WHERE f.claim_status = 'Denied') / count(*) AS value {FROM_I}", False),
    (f"{INSULIN}SELECT 100.0 * sum(CASE WHEN f.claim_status = 'Denied' THEN 1 ELSE 0 END) / count(*) AS value {FROM_I}", False),
    (f"{INSULIN}SELECT 100.0 * avg(CASE WHEN f.claim_status = 'Denied' THEN 1 ELSE 0 END) AS value {FROM_I}", False),
    (f"{INSULIN}SELECT {RATE} AS value {FROM_I} AND f.claim_status <> 'Adjusted'", False),
])
def test_a_denial_rate_is_always_the_approved_one(app, sql, good):
    for request in ("denial rate for members with insulin", "the share that was turned down"):  # named, or only its shape
        key = approved.metric_used(app.catalog, sql, request)
        assert key == "denial_rate"
        assert (approved.problem(app.catalog, sql, key) is None) == good


def test_other_shares_are_not_taken_for_the_denial_rate(app):
    share = f"SELECT 100.0 * count(*) FILTER (WHERE p.pharmacy_type = 'Retail') / count(*) AS value FROM {RX} p"
    assert approved.metric_used(app.catalog, share, "percent filled at retail") == ""
    code = f"SELECT 100.0 * count(*) FILTER (WHERE f.denial_code = 'CO-15') / count(*) FILTER (WHERE f.claim_status = 'Denied') AS value FROM {MED} f"
    assert approved.metric_used(app.catalog, code, "share of denials with CO-15") == ""


def test_every_approved_formula_passes_its_own_check(app):
    for key, m in app.catalog.metrics.items():
        if "expression" in m:
            sql = check(f"SELECT {m['expression']} AS value FROM {m['source']}")
            assert approved.problem(app.catalog, sql, key) is None, key


# ---------- the narrow exception to the join rule ----------

def test_only_counts_of_different_members_may_join_both_claims_tables(app):
    join = f"FROM {RX} p JOIN {MED} f ON f.member_id = p.member_id WHERE p.fill_year = 2021 AND f.service_year = 2021"
    ok = f"SELECT count(DISTINCT p.member_id) AS value {join}"
    assert checks.joins_repeat_no_claims(ok, app.db) and claims_behind(ok, [], app.db)
    checks.joins_repeat_no_claims(f"WITH x AS (SELECT DISTINCT p.member_id {join}) SELECT count(*) AS value FROM x", app.db)
    for value in ("count(*)", "sum(f.paid_amount)", "count(DISTINCT p.member_id) + sum(p.plan_paid)", "count(DISTINCT f.paid_amount)"):
        with pytest.raises(checks.CheckFailed):
            checks.joins_repeat_no_claims(f"SELECT {value} AS value {join}", app.db)


def test_nothing_found_is_not_called_zero():
    assert "$0" not in NOTHING


def test_days_run_forward(app):
    both = f"SELECT count(DISTINCT p.member_id) AS value FROM {RX} p JOIN {MED} f ON f.member_id = p.member_id WHERE "
    ask = "Who had a stay within 5 days of a fill?"
    with pytest.raises(checks.CheckFailed):
        checks.days_run_forward(both + "abs(f.service_date_from - p.fill_date) <= 5", ask)
    assert checks.days_run_forward(both + "f.service_date_from BETWEEN p.fill_date AND p.fill_date + 5", ask)
    assert checks.days_run_forward(both + "abs(f.service_date_from - p.fill_date) <= 5", "within 5 days before or after a fill") == "not needed"


def test_small_slips_in_sql_are_repaired_or_explained():
    from claims.safety.sql_guard import UnsafeSQL, without_spare_bracket
    assert without_spare_bracket("SELECT count(*) AS value FROM t)") == "SELECT count(*) AS value FROM t"
    for fine in ("SELECT count(*)", "SELECT 1 FROM t WHERE a = ')'", "SELECT 1 FROM t WHERE a IN (1)"):
        assert without_spare_bracket(fine) == fine
    with pytest.raises(UnsafeSQL, match="FROM x"):
        check(f"WITH x AS (SELECT p.member_id FROM {RX} p) SELECT count(*) AS value")


def test_a_count_written_as_a_word_becomes_its_fact():
    from claims import facts as F
    facts = [F.Fact("F1", "members", "6")]
    assert F.link("Six members had a visit within 7 days.", facts) == "[F1] members had a visit within 7 days."
    assert F.link("Five members had a visit.", facts) == "Five members had a visit."
    assert F.link("Six days later.", facts) == "Six days later."
    assert "[F" not in F.link("Six members.", facts + [F.Fact("F2", "other", "6")])


def test_ordinary_words_are_not_read_as_groups(app):
    from claims.facts import named_groups
    assert named_groups(app.catalog, "cost of specialty drugs") == []
    assert ("pharmacy_type", "Specialty") in named_groups(app.catalog, "fills at a specialty pharmacy")
    assert ("claim_type", "Institutional-IP") in named_groups(app.catalog, "inpatient claims")


def test_an_unnamed_value_gets_its_name(app):
    assert checks.name_the_value(f"SELECT count(*) FROM {RX} p", 1).startswith("SELECT COUNT(*) AS value")
    two = f"SELECT p.pharmacy_type, sum(p.plan_paid) FROM {RX} p GROUP BY p.pharmacy_type"
    assert "SUM(p.plan_paid) AS value" in checks.name_the_value(two, 2) and " AS value" not in checks.name_the_value(two, 1)
