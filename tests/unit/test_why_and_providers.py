"""The "why" split and the provider comparison, checked against the locked answers and by hand. No model is called."""

import re
from pathlib import Path

import pytest
import yaml

from claims import facts as F, providers, why
from claims.agents import prompts
from claims.agents.graph import Assistant
from claims.plan import CHANGES, Filter, Plan

EXPECTED = yaml.safe_load(Path("tests/answers/expected.yml").read_text())
YEARS = [2021, 2022, 2023]


@pytest.fixture(scope="module")
def app():
    return Assistant(model=object())


def plan(**given):
    blank = {k: [] if "list" in str(f.annotation) else 0 if f.annotation is int else "" for k, f in Plan.model_fields.items()}
    return Plan(**{**blank, "action": "run_step", **given})


def test_split_by_hand():
    # 10 claims at $10 and 10 at $30. Then 10 at $10 and 20 at $40.
    amounts, old, new = why.split([("a", 10, 10, 100, 100), ("b", 10, 20, 300, 800)])
    assert (old, new) == (400, 900)
    # volume: 30 x 20 - 400. mix: (10 x 10 + 20 x 30) - 600. average cost: 900 - 700.
    assert amounts == pytest.approx({"volume": 200, "mix": 100, "average cost": 200})


def test_a_group_that_is_new_and_a_year_without_claims():
    amounts, old, new = why.split([("a", 10, 10, 100, 100), ("new", 0, 5, 0, 200)])
    assert sum(amounts.values()) == pytest.approx(new - old)
    with pytest.raises(ValueError):
        why.split([("a", 0, 5, 0, 100)])


@pytest.mark.parametrize("metric", CHANGES)
@pytest.mark.parametrize("base,year", [(2021, 2022), (2022, 2023), (2023, 2021)])
def test_parts_add_up_to_the_approved_metric(app, metric, base, year):
    for filters in ([], [Filter(column="state", op="in", values=["TX"])], [Filter(column="payer_type", op="in", values=["medicaid"])]):
        found = why.explain(app.db, app.catalog, metric, filters, base, year)
        for s, name in zip(found, CHANGES[metric][1]):
            step = app.calculate({"plan": plan(metrics=[name], years=[base, year], group_by=["year"], filters=filters), "steps": []}, None)["steps"][0]
            paid = {r[0]: float(r[1]) for r in step.result.rows}
            assert (s.old, s.new) == pytest.approx((paid[base], paid[year]))
            assert sum(s.amounts.values()) == pytest.approx(s.new - s.old, abs=0.01)


def test_the_locked_cost_change(app):
    want = EXPECTED["q11"]
    found = why.explain(app.db, app.catalog, "why_total_cost", [], 2022, 2021)
    assert sum(s.new for s in found) == pytest.approx(want["dollars"][2021], abs=0.01)
    assert sum(s.new - s.old for s in found) == pytest.approx(want["dollars"]["change"], abs=0.01)


def test_the_locked_provider_ranking(app):
    step = app.calculate({"plan": plan(metrics=["medical_paid"], years=YEARS, group_by=["rendering_npi"], rank="highest", top=2), "steps": []}, None)["steps"][0]
    assert not step.problem and [r[0] for r in step.result.rows] == EXPECTED["q12"]["order"]


def test_provider_profiles_match_a_separate_query(app):
    p = plan(metrics=["medical_paid"], years=[2022], group_by=["rendering_npi"], filters=[Filter(column="claim_type", op="in", values=["Professional"])])
    found = providers.profiles(app.db, app.catalog, p)
    rows = app.db.run("SELECT d.specialty, sum(c.paid_amount) / count(*), count(DISTINCT c.rendering_npi) FROM mart.fact_medical_claim c "
                      "JOIN mart.dim_provider d ON d.provider_npi = c.rendering_npi WHERE c.service_year = 2022 AND c.claim_type = 'Professional' "
                      "AND c.claim_status <> 'Pended' GROUP BY 1").rows
    want = {r[0]: (float(r[1]), r[2]) for r in rows}
    assert {x.specialty for x in found.values()} == set(want)
    for x in found.values():
        assert (x.specialty_cost_per_claim, x.specialty_providers) == pytest.approx(want[x.specialty])


@pytest.mark.parametrize("wrong", [{"years": [2022]}, {"years": YEARS}, {"base_year": 0}, {"group_by": ["state"]},
                                   {"metrics": ["why_total_cost", "denial_rate"]},
                                   {"filters": [Filter(column="claim_type", op="in", values=["Professional"])]}])
def test_a_why_step_needs_two_years_and_nothing_else(app, wrong):
    good = {"metrics": ["why_total_cost"], "years": [2022, 2023], "base_year": 2022}
    assert app.catalog.problem_with(plan(**good)) is None
    assert app.catalog.problem_with(plan(**{**good, **wrong}))


def test_the_answer_must_name_the_largest_contributor(app):
    step = app.calculate({"plan": plan(metrics=["why_medical_paid"], years=[2022, 2023], base_year=2022), "steps": []}, None)["steps"][0]
    facts = app._facts([step])
    top = next(f for f in facts if f.meaning.startswith("LARGEST CONTRIBUTOR"))
    assert app._left_unsaid("Medical cost fell.", facts, [step])
    assert app._left_unsaid(f"It fell by [{top.id}].", facts, [step]) is None


def test_a_provider_is_introduced(app):
    step = app.calculate({"plan": plan(metrics=["medical_paid"], years=[2022], group_by=["rendering_npi"], rank="highest", top=1), "steps": []}, None)["steps"][0]
    p = step.providers[step.result.rows[0][0]]
    assert app._left_unsaid(f"Provider {p.npi} was first.", [], [step])
    assert app._left_unsaid(f"Provider {p.npi}, {p.specialty} in {p.state}, was first.", [], [step]) is None


def test_no_test_question_is_in_the_prompts():
    """Five words in a row from a test question would be too close."""
    def words(text):
        return re.findall(r"[a-z0-9]+", text.lower())
    text = " " + " ".join(w for v in vars(prompts).values() if isinstance(v, str) for w in words(v)) + " "
    reworded = {k: v + yaml.safe_load(Path("tests/exam/fresh.yml").read_text())[k] for k, v in yaml.safe_load(Path("tests/exam/rewordings.yml").read_text()).items()}
    asked = [(k, q["question"]) for k, q in EXPECTED.items() if isinstance(q, dict)] + [(k, q) for k, qs in reworded.items() for q in qs]
    for key, q in asked:
        if q:
            w = words(q)
            for i in range(len(w) - 4):
                assert f" {' '.join(w[i:i + 5])} " not in text, (key, w[i:i + 5])


def test_who_has_the_most_claims_is_said(app):
    for column, table_column in (("state", "m.state"), ("rendering_npi", "c.rendering_npi")):
        step = app.calculate({"plan": plan(metrics=["medical_paid"], years=[2022], group_by=[column], rank="highest", top=1), "steps": []}, None)["steps"][0]
        name, n = app.db.run(f"SELECT {table_column}, count(*) n FROM mart.fact_medical_claim c JOIN mart.dim_member m USING (member_id) "
                             "WHERE service_year = 2022 AND claim_status <> 'Pended' GROUP BY 1 ORDER BY n DESC, 1 LIMIT 1").rows[0]
        note = next(c for c in app._caveats([step]) if "most claims by number" in c)
        assert str(name) in note and str(n) in note


def test_a_provider_in_a_state_means_where_the_provider_is(app):
    ask = lambda column: plan(metrics=["medical_paid"], years=[2023], group_by=["rendering_npi"], rank="highest", top=3,
                              filters=[Filter(column=column, op="in", values=["OH"])])
    for q in ("Which three providers in Ohio were paid most in 2023?", "Top three Ohio providers in 2023?", "In Ohio, who was paid most in 2023?"):
        assert "provider_state" in app.catalog.wrong_state(ask("state"), q), q
        assert app.catalog.wrong_state(ask("provider_state"), q) is None
    assert app.catalog.wrong_state(ask("state"), "Which providers do members in Ohio use most?") is None
    total = plan(metrics=["medical_paid"], years=[2023], filters=[Filter(column="state", op="in", values=["OH"])])
    assert app.catalog.wrong_state(total, "What did we spend in Ohio in 2023?") is None
    assert app.catalog.wrong_state(total, "What were Ohio hospitals paid in 2023?")
    assert app.catalog.wrong_state(total, "What was medical cost in Ohio, and which providers in Ohio cost most?") is None  # this step is the first part

    step = app.calculate({"plan": ask("provider_state"), "steps": []}, None)["steps"][0]
    want = app.db.run("SELECT c.rendering_npi, sum(c.paid_amount) v FROM mart.fact_medical_claim c JOIN mart.dim_provider p ON p.provider_npi = c.rendering_npi "
                      "WHERE c.service_year = 2023 AND c.claim_status <> 'Pended' AND p.state = 'OH' GROUP BY 1 ORDER BY v DESC LIMIT 3").rows
    assert [(r[0], float(r[1])) for r in step.result.rows] == [(r[0], float(r[1])) for r in want]
    assert {p.state for p in step.providers.values()} == {"OH"} and sum(p.claims_rank == 1 for p in step.providers.values()) >= 1
    assert any("where the provider is" in c for c in app._caveats([step]))
    # The specialty average still covers that specialty everywhere.
    p = step.providers[want[0][0]]
    everywhere = app.db.run("SELECT sum(paid_amount) / count(*) FROM mart.fact_medical_claim WHERE service_year = 2023 AND claim_status <> 'Pended' "
                            f"AND provider_specialty = '{p.specialty}'").rows[0][0]
    assert p.specialty_cost_per_claim == pytest.approx(float(everywhere))


def test_every_problem_is_reported_at_once():
    facts = [F.Fact("F1", "paid", "$5", 0, ("mix",))]
    found = F.problems_with("It fell 12 because of [F1].", facts, F.Scope([2022], []), [])
    assert len(found) == 3 and F.problem_with("It fell 12 because of [F1].", facts, F.Scope([2022], []), []) == found[0]


def test_the_users_own_count_may_be_repeated(app):
    step = app.calculate({"plan": plan(metrics=["medical_paid"], years=[2022], group_by=["state"], rank="highest", top=2), "steps": []}, None)["steps"][0]
    scope = app._scope([step], "Which two states cost the most in 2022?")
    assert not F.problems_with("The two states differ.", [], scope, [], need_fact=False)
    assert F.problems_with("The three states differ.", [], scope, [], need_fact=False)


def passes(app, steps, question="?"):
    facts = app._facts(steps)
    plain = app._plain(facts, steps)
    return plain, F.problems_with(plain, facts, app._scope(steps, question), app._labels(steps)), app._left_unsaid(plain, facts, steps)


@pytest.mark.parametrize("metric", CHANGES)
def test_codes_own_words_always_pass_the_check(app, metric):
    for base in YEARS:
        for year in YEARS:
            for payer in ([], ["medicaid"], ["self_insured"]):
                if base == year:
                    continue
                f = [Filter(column="payer_type", op="in", values=payer)] if payer else []
                step = app.calculate({"plan": plan(metrics=[metric], years=sorted([base, year]), base_year=base, filters=f), "steps": []}, None)["steps"][0]
                plain, wrong, unsaid = passes(app, [step])
                assert plain and not wrong and not unsaid, (plain, wrong, unsaid)


def test_codes_own_words_for_providers(app):
    for years in ([2021], [2022], [2023], YEARS):
        for top in (1, 2, 3):
            step = app.calculate({"plan": plan(metrics=["medical_paid"], years=years, group_by=["rendering_npi"], rank="highest", top=top), "steps": []}, None)["steps"][0]
            plain, wrong, unsaid = passes(app, [step])
            assert plain and not wrong and not unsaid, (plain, wrong, unsaid)
            assert "had the most claims" in plain


def test_two_failed_drafts_fall_back_to_codes_own_words(app):
    step = app.calculate({"plan": plan(metrics=["why_total_cost"], years=[2022, 2023], base_year=2022), "steps": []}, None)["steps"][0]
    from claims.agents.graph import WriterReply
    bad = WriterReply(answer="It fell because of luck.", points=[], next_question="")
    state = {"question": "Why did cost change?", "steps": [step], "used": [1], "facts": app._facts([step]), "draft": bad, "rewrites": 0}
    assert app.check_numbers(state, None)["draft_problem"]
    done = app.check_numbers({**state, "rewrites": 1}, None)
    assert done["status"] == "answered" and "largest contributor" in done["draft"].answer
    # So does any other step (Han, 2026-12-25).
    other = app.calculate({"plan": plan(metrics=["denial_rate"], years=[2022]), "steps": []}, None)["steps"][0]
    done = app.check_numbers({**state, "question": "Denial rate in 2022?", "steps": [other], "facts": app._facts([other]), "rewrites": 1}, None)
    assert done["status"] == "answered" and "luck" not in done["draft"].answer and "[F1]" in done["draft"].answer


def test_codes_own_words_when_two_steps_share_a_measure(app):
    texas = Filter(column="state", op="in", values=["TX"])
    one = app.calculate({"plan": plan(metrics=["medical_paid"], years=[2023], group_by=["rendering_npi"], rank="highest", top=1, filters=[texas]), "steps": []}, None)["steps"]
    both = app.calculate({"plan": plan(metrics=["medical_paid"], years=[2023], group_by=["state"]), "steps": one}, None)["steps"]
    plain, wrong, unsaid = passes(app, both)
    assert plain and not wrong and not unsaid, (plain, wrong, unsaid)


def test_this_provider_means_the_one_just_named():
    facts = [F.Fact("F1", "claims", "10", 0, ("1910255109",))]
    ok = lambda t: not F.problems_with(t, facts, F.Scope([2023], []), ["1910255109", "1186826716"])
    assert ok("Provider 1910255109 was first. This provider had [F1] claims.")
    assert not ok("Provider 1186826716 was first. This provider had [F1] claims.")
    assert not ok("Providers 1186826716 and 1910255109 led. This provider had [F1] claims.")
    assert not ok("One was first. This provider had [F1] claims.")
    assert not ok("Provider 1910255109 led. Then 1186826716 came. This provider had [F1] claims.")


def test_drove_is_a_cause():
    assert F.CAUSAL.search("costly drug classes drove growth")


def test_a_number_for_all_claims_is_not_told_as_inpatient(app):
    ask = "What was the denial rate of inpatient claims in 2021?"
    inpatient = Filter(column="claim_type", op="in", values=["Institutional-IP"])
    def check(text, filters):
        step = app.calculate({"plan": plan(metrics=["denial_rate"], years=[2021], filters=filters), "steps": []}, None)["steps"][0]
        return F.problems_with(text, app._facts([step]), app._scope([step], ask), app._labels([step])), step
    wrong, wide = check("The denial rate for inpatient claims in 2021 was [F1].", [])
    assert any("covers every claim type" in w for w in wrong)
    assert not check("The denial rate for all medical claims in 2021 was [F1].", [])[0]
    assert not check("The denial rate for inpatient claims in 2021 was [F1].", [inpatient])[0]
    # The Planner cannot finish with it either.
    from claims.plan import Part
    done = plan(parts=[Part(part="denial rate of inpatient claims", step=1, decline_reason="", decline_detail="")]).model_copy(update={"action": "finish"})
    assert "filter on claim_type" in app._problem_with_finish(done, [wide], ask, False)
    assert app._problem_with_finish(done, [check("", [inpatient])[1]], ask, False) is None


def test_a_filter_is_always_told(app):
    step = app.calculate({"plan": plan(metrics=["why_total_cost"], years=[2022, 2023], base_year=2022,
                                       filters=[Filter(column="payer_type", op="in", values=["medicaid"])]), "steps": []}, None)["steps"][0]
    assert "for medicaid" in app._plain(app._facts([step]), [step])
    assert "Covers only payer type medicaid." in app._caveats([step])


@pytest.mark.parametrize("text,right", [
    ("In 2022, there were [F2] decided medical claims and [F4] denied claims.", False),
    ("In 2022, there were [F2] denied claims and [F4] decided medical claims.", True),
    ("Of [F4] decided claims, [F2] were denied.", True),
    ("Denied claims fell from [F1] to [F2], while decided claims fell from [F3] to [F4].", True),
    ("Denied claims fell from [F3] to [F4].", False),
    ("The plan denied [F2] out of [F4] decided claims.", True),
])
def test_two_measures_are_not_swapped(text, right):
    facts = [F.Fact("F1", "", "435", measure="Denied claims"), F.Fact("F2", "", "416", measure="Denied claims"),
             F.Fact("F3", "", "4,116", measure="Decided claims"), F.Fact("F4", "", "4,088", measure="Decided claims")]
    assert (not F.problems_with(text, facts, F.Scope([2021, 2022], []), [])) == right
