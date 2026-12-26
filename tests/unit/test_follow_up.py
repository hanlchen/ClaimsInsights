"""Follow-ups: only the part the user names may change. Scripted model replies, so it costs nothing."""

import pytest

from claims import facts as F
from claims import follow_up
from claims.agents.graph import Assistant, WriterReply
from claims.agents.model import LimitReached
from claims.cli import render
from claims.follow_up import Before, Restated
from claims.plan import PERIOD_QUESTION, Filter, Plan
from claims.safety.database import Database
from test_graph import Script

Q = "What was the denial rate for Ohio members by claim type in 2022?"


def plan(**given):
    blank = {k: [] if "list" in str(f.annotation) else 0 if f.annotation is int else "" for k, f in Plan.model_fields.items()}
    return Plan(**{**blank, "action": "run_step", "metrics": ["denial_rate"], "years": [2022], "group_by": ["claim_type"], **given})


def only(column, *values):
    return Filter(column=column, op="in", values=list(values))


OHIO = only("state", "OH")
BEFORE = Before(Q, "The denial rate was 12.00% for Professional claims.", [["Professional", "12.00%"]], [plan(filters=[OHIO]).model_dump()])
READ = Restated(kind="follow_up", question="What was the denial rate for female Ohio members by claim type in 2022?")


@pytest.fixture(scope="module")
def catalog():
    return Assistant(model=object()).catalog


@pytest.fixture
def ask(tmp_path):
    def go(said, *replies, before=BEFORE):
        script = Script(*replies)
        a = Assistant(script, Database(), tmp_path / "runs.jsonl").ask(said, before=before)
        a.script = script
        return a
    return go


@pytest.mark.parametrize("said,full,fits", [
    ("What about women only?", READ.question, True),
    ("What about women only?", "What was the denial rate for female members by claim type in 2022?", False),          # Ohio dropped
    ("What about women only?", "What was the denial rate for female Ohio members by claim type?", False),             # period dropped
    ("What about women only?", "What was the denial rate for female Ohio members by claim type in 2023?", False),     # year made up
    ("What about women only?", "What was the denial rate for Ohio members by claim type in 2022?", False),            # change ignored
    ("What about women only?", "What was the denial rate for female Medicaid Ohio members in 2022?", False),          # group made up
    ("What about Georgia?", "What was the denial rate for Georgia members by claim type in 2022?", True),
    ("And for all states?", "What was the denial rate for all members by claim type in 2022?", True),
    ("And 2023?", "What was the denial rate for Ohio members by claim type in 2023?", True),
])
def test_the_full_question_changes_only_what_was_said(catalog, said, full, fits):
    assert (follow_up.problem(catalog, said, Restated(kind="follow_up", question=full), BEFORE) is None) == fits


def test_a_short_message_is_never_a_new_question(catalog):
    new = Restated(kind="new", question="")
    assert follow_up.problem(catalog, "What about Georgia?", new, BEFORE) and follow_up.problem(catalog, "Why?", new, BEFORE)
    assert follow_up.problem(catalog, "How many members had an inpatient stay in 2021?", new, BEFORE) is None


@pytest.mark.parametrize("said,given,fits", [
    ("What about women only?", dict(filters=[OHIO, only("sex", "F")]), True),
    ("What about women only?", dict(filters=[only("sex", "F")]), False),
    ("What about women only?", dict(filters=[OHIO, only("sex", "F")], group_by=[]), False),
    ("What about women only?", dict(filters=[OHIO, only("sex", "F")], metrics=["denied_dollars"]), False),
    ("What about women only?", dict(filters=[OHIO, only("sex", "F")], years=[2021, 2022, 2023]), False),
    ("What about women only?", dict(filters=[OHIO]), False),
    ("What about women only?", dict(filters=[OHIO, only("sex", "F"), only("payer_type", "Medicaid")]), False),
    ("What about Georgia?", dict(filters=[only("state", "GA")]), True),
    ("What about Georgia?", dict(filters=[OHIO]), False),
    ("What about inpatient?", dict(filters=[OHIO, only("claim_type", "Institutional-IP")], group_by=[]), True),
    ("And 2023?", dict(filters=[OHIO], years=[2023]), True),
    ("And 2023?", dict(filters=[OHIO]), False),
    ("How many dollars was that?", dict(filters=[OHIO], metrics=["denied_dollars"]), True),
    ("How many dollars was that?", dict(filters=[OHIO], metrics=["denied_dollars"], years=[2021]), False),
])
def test_the_plan_changes_only_what_was_said(catalog, said, given, fits):
    assert (follow_up.changed_more(catalog, said, BEFORE, plan(**given)) is None) == fits


def test_a_provider_place_stays_a_provider_place(catalog):
    before = Before("Which Ohio provider was paid most in 2022?", "", [], [plan(
        metrics=["medical_paid"], group_by=["rendering_npi"], rank="highest", top=1, filters=[only("provider_state", "OH")]).model_dump()])
    same = dict(metrics=["medical_paid"], group_by=["rendering_npi"], rank="highest")
    assert follow_up.changed_more(catalog, "And Georgia?", before, plan(**same, top=1, filters=[only("provider_state", "GA")])) is None
    assert follow_up.changed_more(catalog, "And Georgia?", before, plan(**same, top=1, filters=[only("state", "GA")]))
    assert follow_up.changed_more(catalog, "And Georgia?", before, plan(**same, top=5, filters=[only("provider_state", "GA")]))


def test_a_follow_up_from_start_to_end(ask):
    lost_ohio, right = plan(filters=[only("sex", "F")]), plan(filters=[OHIO, only("sex", "F")])
    a = ask("What about women only?", READ, lost_ohio, right, WriterReply(answer="For women in Ohio, outpatient claims had [F1].", points=[], next_question=""))
    assert "state in ['OH']" in a.trace[1]["plan_problem"]
    assert a.read_as == a.question == READ.question and render(a).startswith("I read this as: ")
    assert a.requests[0]["filters"] == [f.model_dump() for f in (OHIO, only("sex", "F"))]
    assert a.before().question == READ.question and a.before().requests == a.requests


def test_a_new_question_is_left_as_it_was_typed(ask):
    said = "How many claims were there by month in 2021?"
    a = ask(said, Restated(kind="new", question="Something else"), LimitReached("stop"))
    assert a.question == said and a.read_as == "" and "WORKED OUT LIKE THIS" not in a.script.sent[1][2]


def test_a_follow_up_that_cannot_be_read_is_asked_again_in_full(ask):
    bad = Restated(kind="follow_up", question="What was the denial rate in 2022?")
    a = ask("What about women only?", bad, bad)
    assert a.status == "clarify" and "full question" in a.text and a.calls == 2 and "was refused" in a.script.sent[1][2]


def test_no_earlier_question_means_no_extra_call(ask):
    a = ask("What about women only?", LimitReached("stop"), before=None)
    assert len(a.script.sent) == 1 and a.read_as == ""


def test_no_period_is_added_when_nobody_named_one(catalog):
    before = Before("What did we spend on Lantus?", "", [], [])
    ask = lambda q: follow_up.problem(catalog, "And Ventolin?", Restated(kind="follow_up", question=q), before)
    assert ask("What did we spend on Ventolin?") is None and "period" in ask("What did we spend on Ventolin in each year?")


def test_a_group_too_small_to_rank_is_not_called_highest():
    from claims.checks import GroupSize
    measure = F.Measure("denial_rate", "Denial rate", "percent")
    sizes = {("OH",): GroupSize(12, 5), ("TX",): GroupSize(400, 80)}
    facts = F.build([measure], ["state"], [("OH", 30.0), ("TX", 11.0)], sizes, rule={"min_claims": 30, "min_members": 10})
    assert [f.small for f in facts[:2]] == [True, False] and "TOO SMALL" in facts[0].meaning
    check = lambda text: F.problems_with(text, facts, F.Scope([2022], []), [])
    assert "too small to rank" in check("Ohio had the highest denial rate, at [F1].")[0]
    assert check("Ohio had a denial rate of [F1].") == [] and check("Texas had the highest denial rate, at [F2].") == []


def test_a_comparison_with_every_state_is_not_told_as_one_state():
    facts = [F.Fact("F1", "Provider 1234567890 (ASC, TX): average cost per claim of all ASC providers, in every state", "$5")]
    check = lambda text: F.problems_with(text, facts, F.Scope([2022], []), [])
    assert "every state" in check("The average is [F1] for all ASC providers in Texas.")[0] and check("The average is [F1] for all ASC providers.") == []


def test_the_users_own_age_limit_may_be_repeated():
    app = Assistant(model=object())
    assert "over 40" in app._scope([], "Average stay for members over 40?").phrases


def test_counting_members_is_explained(catalog):
    count = plan(metrics=["er_visits"], group_by=["member_id"])
    assert "empty group_by" in catalog.problem_with(count)
    assert "group_by ['member_id']" in catalog.problem_with(count.model_copy(update={"rank": "highest", "top": 1}))
    odd = plan(action="custom_sql", metrics=[], custom_request="count members", filters=[Filter(column="er_visits", op="at_least", values=["1"])])
    assert "is a metric" in catalog.problem_with(odd)


def test_over_an_age_does_not_use_age_bands(catalog):
    from claims import checks
    assert checks.age_limit("Denial rate for members over 40?", "age_band") and checks.age_limit("Those older than 40?", "WHERE m.age_band IN ('40-49')")
    for fine in (("Members over 40?", "WHERE m.age > 40"), ("Members 40 and over?", "age_band"), ("Stays over 5 days by age band?", "age_band")):
        assert checks.age_limit(*fine) is None


def test_why_a_rate_changed_shows_the_change_first(ask):
    odd = plan(action="decline", metrics=[], years=[], group_by=[], decline_reason="not_in_data", decline_detail="a method to explain it")
    a = ask("Why did the share of denied claims move from 2021 to 2022?", odd, LimitReached("stop"), before=None)
    assert "Show how the number changed first" in a.trace[0]["plan_problem"]


def test_it_means_the_group_that_was_found(catalog):
    before = Before("Which state had the highest medical cost in 2022?", "California had the highest, at $5.", [["CA", "$5"]],
                    [plan(metrics=["medical_paid"], group_by=["state"], rank="highest", top=1).model_dump()])
    ask = lambda q: follow_up.problem(catalog, "Did it rise since 2021?", Restated(kind="follow_up", question=q), before)
    assert "'CA'" in ask("Did the state with the highest medical cost change from 2021 to 2022?")
    assert ask("Did medical cost in California rise from 2021 to 2022?") is None


def test_an_age_limit_with_an_approved_rate_goes_to_a_custom_step(ask):
    step = plan(action="custom_sql", metrics=[], group_by=[], custom_request="Denial rate for members with age over 40")
    a = ask("Denial rate for members over 40 in 2022?", step, LimitReached("stop"), before=None)
    assert a.trace[0]["plan_problem"] == ""


def test_why_a_rate_changed_ends_with_the_change_whatever_reason_the_model_gives(ask):
    rate = plan(years=[2021, 2022], group_by=["year"])
    odd = plan(action="decline", metrics=[], years=[], group_by=[], decline_reason="columns_missing", decline_detail="reasons for denials")
    say = WriterReply(answer="The denial rate was [F1] in 2021 and [F2] in 2022.", points=[], next_question="")
    a = ask("Why did the share of denied claims move from 2021 to 2022?", rate, odd, say, before=None)
    assert a.status == "answered" and "not why" in a.unanswered[0]


def test_the_app_never_picks_a_period_even_if_the_model_does(ask):
    picked = plan(years=[2021, 2022, 2023], group_by=[])
    assert ask("What is the denial rate?", picked, before=None).text == PERIOD_QUESTION
    assert ask("What is the denial rate for all years combined?", picked, LimitReached("stop"), before=None).status == "stopped"


def test_a_count_for_one_member_may_be_the_highest():
    from claims.checks import GroupSize
    facts = F.build([F.Measure("visits", "ER visits", "number")], ["member_id"], [("MBR1", 4)], {("MBR1",): GroupSize(4, 1)},
                    rule={"min_claims": 30, "min_members": 10})
    assert not facts[0].small


def test_the_first_and_last_of_the_big_groups_are_marked():
    from claims.checks import GroupSize
    big, small = GroupSize(400, 80), GroupSize(12, 5)
    rows, sizes = [("OH", 30.0), ("TX", 11.0), ("CA", 9.0), ("NY", 10.0)], {("OH",): small, ("TX",): big, ("CA",): big, ("NY",): big}
    facts = F.build([F.Measure("denial_rate", "Denial rate", "percent")], ["state"], rows, sizes, rule={"min_claims": 30, "min_members": 10})
    marked = {w: [f.groups[0] for f in facts if f"({w} of" in f.meaning] for w in ("HIGHEST", "LOWEST")}
    assert marked == {"HIGHEST": ["TX"], "LOWEST": ["CA"]}


def test_other_groups_are_not_described_without_numbers():
    facts = [F.Fact("F1", "Denial rate, TX", "11.00%", 0, ("TX",))]
    check = lambda text: F.problems_with(text, facts, F.Scope([2022], []), [])
    assert "without their numbers" in check("Texas had [F1]. Other states had rates between these values.")[0]
    assert check("Texas had [F1]. Some other states are too small to rank.") == []


def test_a_rate_for_chosen_members_is_not_read_as_finding_a_member(catalog):
    ask = lambda text: catalog.problem_with(plan(action="custom_sql", metrics=[], group_by=[], custom_request=text))
    assert ask("Work out the denied share for people on statins. Use member_id to return the link between the tables, as a rate.") is None
    assert "member_id" in ask("Return the member_id with the most prescriptions.")


def test_counting_providers_is_not_a_list_of_providers(catalog):
    listed = plan(metrics=["claim_count"], group_by=["rendering_npi"])
    assert "count distinct" in catalog.not_what_was_asked(listed, "How many different providers had claims in 2021?")
    assert catalog.not_what_was_asked(listed, "Claims by provider in 2021?") is None


def test_a_third_plan_is_allowed_only_when_the_second_problem_is_new(ask):
    one, two = plan(metrics=["made_up"]), plan(group_by=["zip_code"])
    assert ask("Denial rate by claim type in 2022?", one, one, before=None).calls == 2
    assert ask("Denial rate by claim type in 2022?", one, two, plan(), LimitReached("stop"), before=None).calls == 4


def test_a_plural_question_shows_several(ask):
    top = plan(metrics=["cost_per_claim"], group_by=["cpt_category"], rank="highest", top=1)
    for said, n in (("Which procedure categories cost the most per claim in 2022?", 5), ("Which procedure category costs the most per claim in 2022?", 1)):
        assert ask(said, top.model_copy(deep=True), LimitReached("stop"), before=None).trace[0]["plan"]["top"] == n


def test_the_chance_note_looks_at_every_group_compared(tmp_path):
    app = Assistant(model=object())
    step = app.calculate({"plan": plan(group_by=["state"], rank="highest", top=1), "steps": []}, None)["steps"][0]
    assert len(step.result.rows) == 1 and len(step.compared) == 10
    everyone = app.calculate({"plan": plan(group_by=["state"]), "steps": []}, None)["steps"][0]
    note = lambda x: any("could be chance" in c for c in app._caveats([x]))
    assert note(step) == note(everyone)


def test_a_denial_code_comes_with_its_reason(ask):
    a = ask("Denied claims by denial reason in 2022?", plan(metrics=["denied_claims"], group_by=["denial_reason"]), LimitReached("stop"), before=None)
    assert a.trace[0]["plan"]["group_by"] == ["denial_code"] and a.trace[0]["plan_problem"] == ""
    app = Assistant(model=object())
    step = app.calculate({"plan": plan(metrics=["denied_claims"], group_by=["denial_code"]), "steps": []}, None)["steps"][0]
    assert app._columns(step)[1] == "Reason" and len(app._table(step)[0][1]) > 5 and "reason:" in app._facts([step])[0].meaning


def test_a_why_step_never_uses_a_year_outside_the_data(catalog):
    early = plan(metrics=["why_total_cost"], group_by=[], years=[2021], base_year=2020)
    assert "closest to it in cost" in catalog.problem_with(early)


def test_cost_is_medical_and_pharmacy_unless_the_question_says_so(catalog):
    p = plan(metrics=["medical_paid"], group_by=["state"])
    assert "total_cost" in catalog.not_what_was_asked(p, "Which states had the biggest claims cost in 2022?")
    for fine in ("Medical cost by state in 2022?", "What did hospitals cost by state in 2022?"):
        assert catalog.not_what_was_asked(p, fine) is None
    assert catalog.not_what_was_asked(plan(metrics=["medical_paid"], group_by=["claim_type"]), "Cost by claim type in 2022?") is None
    assert "why_total_cost" in catalog.not_what_was_asked(plan(metrics=["why_medical_paid"], group_by=[]), "Why did cost rise?")


def test_only_the_users_own_cut_off_may_be_repeated_as_a_percent():
    app = Assistant(model=object())
    assert "top 20%" in app._scope([], "What do the top 20% of members cost?").phrases
    assert not any("12" in x for x in app._scope([], "Was the denial rate 12%?").phrases)


@pytest.mark.parametrize("said,year,base", [("Which year had the lowest pharmacy cost, and why?", 2022, 2021), ("Which year had the highest pharmacy cost, and why?", 2021, 2022)])
def test_the_year_asked_about_is_explained_against_the_other(ask, said, year, base):
    cost = plan(metrics=["pharmacy_paid"], years=[2021, 2022, 2023], group_by=["year"])
    wrong_way = plan(metrics=["why_pharmacy_paid"], years=[2021, 2022], group_by=[], base_year=year)
    a = ask(said, cost, wrong_way, LimitReached("stop"), before=None)
    assert [t["plan"]["base_year"] for t in a.trace if t["step"] == "planner"][1] == base


def test_a_gap_in_dollars_is_not_told_as_a_gap_in_cost_per_claim():
    app = Assistant(model=object())
    p = plan(metrics=["medical_paid"], years=[2023], group_by=["rendering_npi"], rank="highest", top=2, filters=[only("provider_state", "OH")])
    step = app.calculate({"plan": p, "steps": []}, None)["steps"][0]
    facts = app._facts([step])
    gap = next(f for f in facts if "as a percent" in f.meaning)
    a, b = gap.groups
    check = lambda text: [x for x in F.problems_with(text, facts, app._scope([step], "x"), app._labels([step])) if "not '" in x]
    assert check(f"The cost per claim for provider {a} is [{gap.id}] higher than that of provider {b}.")
    assert check(f"Provider {a} was paid [{gap.id}] more than provider {b}.") == []


def test_pended_claims_may_be_left_out_inside_the_sum():
    from claims import checks
    from claims.safety.database import Database
    db, table = Database(), "FROM mart.fact_medical_claim f WHERE f.service_year = 2022"
    good = f"SELECT sum(f.paid_amount) FILTER (WHERE f.claim_status <> 'Pended') AS value {table}"
    checks.right_statuses(good, "cost in 2022", db)
    for bad in (f"SELECT sum(f.paid_amount) AS value {table}", f"SELECT sum(f.paid_amount) FILTER (WHERE f.er_flag = 1) AS value {table}",
                f"SELECT sum(f.paid_amount) FILTER (WHERE f.claim_status <> 'Pended') / sum(f.paid_amount) AS value {table}"):
        with pytest.raises(checks.CheckFailed, match="Pended"):
            checks.right_statuses(bad, "cost in 2022", db)


def test_a_request_to_rank_shows_more_than_one(ask):
    top = plan(group_by=["provider_specialty"], rank="lowest", top=1)
    assert ask("Rank specialties by denied share in 2022", top, LimitReached("stop"), before=None).trace[0]["plan"]["top"] == 10


def test_most_and_least_have_to_be_true():
    facts = [F.Fact(f"F{i}", f"Number of denied claims, {g}", str(n), 0, (g,), measure="Denied claims") for i, (g, n) in enumerate([("Oncology", 20), ("Radiology", 79)], 1)]
    check = lambda text: F.problems_with(text, facts, F.Scope([2022], []), [])
    assert "Another group" in check("Oncology had the most denied claims, with [F1].")[0]
    assert "Another group" in check("Radiology had the lowest count, [F2].")[0]
    assert check("Radiology had the most denied claims, with [F2].") == [] and check("Oncology had the fewest denied claims, with [F1].") == []
    facts[1].partial = True
    assert "not by denied claims" in check("Radiology had the most denied claims, with [F2].")[0]


def test_a_claim_count_may_be_told_as_claims():
    facts = [F.Fact("F1", "Medical paid, OH", "$5", 0, ("OH",), measure="Medical paid"), F.Fact("F2", "Claim count, OH", "84", 0, ("OH",), measure="Claim count")]
    check = lambda text: F.problems_with(text, facts, F.Scope([2022], []), [])
    assert check("Ohio had [F1] in medical paid from [F2] claims.") == [] and check("Ohio had [F2] in medical paid.")


def test_highest_first_is_not_a_request_for_one(ask):
    top = plan(group_by=["state"], rank="highest", top=1)
    assert ask("Rank states by denied share in 2022, highest first.", top, LimitReached("stop"), before=None).trace[0]["plan"]["top"] == 10


def test_the_plain_answer_passes_for_providers_that_were_looked_up():
    app = Assistant(model=object())
    p = plan(metrics=["medical_paid", "claim_count", "cost_per_claim"], group_by=["rendering_npi"], filters=[only("rendering_npi", "1575695214", "1236418230")])
    step = app.calculate({"plan": p, "steps": []}, None)["steps"][0]
    facts = app._facts([step]); plain = app._plain(facts, [step], always=True)
    assert F.problems_with(plain, facts, app._scope([step], "Compare them"), app._labels([step])) == []
    assert app._left_unsaid(plain, facts, [step]) is None


def test_a_plain_answer_lists_every_rate_and_keeps_the_last_number():
    app = Assistant(model=object())
    step = app.calculate({"plan": plan(group_by=["payer_type"]), "steps": []}, None)["steps"][0]
    plain = app._plain(app._facts([step]), [step], always=True)
    assert all(r[0] in plain for r in step.result.rows)
    assert F.link("Ohio represented [F1].", [F.Fact("F1", "x", "$5")]) == "Ohio represented [F1]."


def test_a_level_is_not_told_as_a_change():
    facts = [F.Fact("F1", "Denial rate, OH", "9.00%", 0, ("OH",), measure="Denial rate"), F.Fact("F2", "Denial rate, TX", "11.00%", 0, ("TX",), measure="Denial rate"),
             F.Fact("F3", "Decrease in Denial rate, OH, 2021 to 2022", "1.00 percentage points", -1, ("OH",), measure="Denial rate")]
    check = lambda text: F.problems_with(text, facts, F.Scope([2021, 2022], []), [])
    assert "not a change" in check("In Ohio the rate dropped by [F1].")[0] and check("In Ohio the rate dropped by [F3].") == []
    assert check("Ohio had the largest drop, and its rate is [F1].") == []


# ---------- small slips in a plan that code puts right by itself ----------

def test_a_repeated_filter_is_dropped_but_a_real_one_is_not():
    app = Assistant(model=object())
    def filters(metric, column, value):
        p = plan(metrics=[metric], filters=[only(column, value)]); app._tidy(p, [], "x"); return p.filters
    assert filters("denied_claims", "claim_status", "Denied") == [] and filters("er_visits_per_1000", "pos_description", "Emergency Room") == []
    assert filters("medical_paid", "claim_status", "Pended") and filters("denied_claims", "claim_status", "Paid")
    assert filters("denied_claims", "claim_type", "Institutional-IP") and filters("er_visits", "pos_description", "Office")


def test_a_why_step_gets_its_second_year_from_the_base_year():
    app = Assistant(model=object())
    p = plan(metrics=["why_total_cost"], group_by=[], years=[2023], base_year=2022); app._tidy(p, [], "Why did cost change?")
    assert p.years == [2022, 2023] and p.base_year == 2022 and app.catalog.problem_with(p) is None
    p = plan(metrics=["why_total_cost"], group_by=[], years=[2022, 2023], base_year=0); app._tidy(p, [], "Why did cost change?")
    assert p.base_year == 2022
    p = plan(metrics=["why_total_cost"], group_by=[], years=[2023], base_year=0); app._tidy(p, [], "Why did cost change?")
    assert app.catalog.problem_with(p)  # no second year was named, so it is not guessed


def test_er_visits_already_mean_the_emergency_room():
    app = Assistant(model=object())
    step = app.calculate({"plan": plan(metrics=["er_visits_per_1000"], group_by=["state"]), "steps": []}, None)["steps"][0]
    part = lambda text: plan(action="finish", parts=[{"part": text, "step": 1, "decline_reason": "", "decline_detail": ""}])
    ask_er = "Which state has the most emergency room visits?"
    assert app._problem_with_finish(part(ask_er), [step], ask_er, False) is None
    assert "filter on" in app._problem_with_finish(part("Emergency room visits for inpatient claims by state"), [step], "x", False)


def test_an_opinion_word_is_asked_about(ask):
    no = lambda word: plan(action="decline", metrics=[], decline_reason="not_in_data", decline_detail=word)
    a = ask("Which specialty is worst?", no("worst"), before=None)
    assert a.status == "clarify" and "What do you mean by 'worst'" in a.text
    a = ask("How many Zorbax claims in 2022?", no("Zorbax"), before=None)
    assert a.status == "declined"


def test_two_groups_compared_come_with_their_gap():
    app = Assistant(model=object())
    step = app.calculate({"plan": plan(metrics=["medical_paid"], group_by=["state"], filters=[only("state", "OH", "TX")]), "steps": []}, None)["steps"][0]
    assert any(" than " in f.meaning for f in app._facts([step]))


# ---------- numbers that were wrong before anything was written ----------

def test_lists_joined_without_a_link_are_refused():
    from claims import checks
    from claims.safety.database import Database
    db = Database()
    head = ("WITH a AS (SELECT member_id, sum(paid_amount) AS c FROM mart.fact_medical_claim WHERE service_year = 2022 GROUP BY 1), "
            "t AS (SELECT sum(c) AS c FROM a), b AS (SELECT c FROM a WHERE c > 5000) ")
    with pytest.raises(checks.CheckFailed, match="without anything that links"):
        checks.joins_are_linked(head + "SELECT 100.0 * sum(b.c) / sum(a.c) AS value FROM b, a", db)
    for fine in ("SELECT 100.0 * sum(b.c) / any_value(t.c) AS value FROM b, t", "SELECT sum(a.c) AS value FROM a JOIN mart.dim_member m ON m.member_id = a.member_id",
                 "SELECT sum(a.c) AS value FROM a JOIN mart.dim_member m USING (member_id) CROSS JOIN t",
                 "SELECT sum(a.c) AS value FROM a, mart.dim_member m WHERE m.member_id = a.member_id"):
        assert checks.joins_are_linked(head + fine, db) == "ok"


def test_a_percent_is_out_of_100_and_a_top_percent_is_counted():
    from claims import checks
    with pytest.raises(checks.CheckFailed, match="100"):
        checks.percent_is_out_of_100("SELECT 1.0 * a / b AS value FROM t", "percent")
    assert checks.percent_is_out_of_100("SELECT 100.0 * a / b AS value FROM t", "percent") == "ok"
    with pytest.raises(checks.CheckFailed, match="ROW_NUMBER"):
        checks.top_percent_is_counted("SELECT percentile_disc(0.95) WITHIN GROUP (ORDER BY c) FROM t", "the top 5% of members")
    assert checks.top_percent_is_counted("SELECT percentile_disc(0.95) WITHIN GROUP (ORDER BY c) FROM t", "the 95th percentile") == "not asked"


def test_a_rate_multiplied_back_is_not_called_the_rate():
    from claims import approved
    app = Assistant(model=object())
    assert approved.metric_used(app.catalog, "SELECT 1 AS value", "total_pmpm multiplied by member_months") == ""
    assert approved.metric_used(app.catalog, "SELECT 1 AS value", "denial_rate, multiplied by 100") == "denial_rate"


def test_the_ranking_comes_with_the_step_about_its_groups():
    app = Assistant(model=object())
    one = app.calculate({"plan": plan(metrics=["medical_paid"], group_by=["rendering_npi"], rank="highest", top=2), "steps": []}, None)["steps"]
    npis = [str(r[0]) for r in one[0].result.rows]
    two = app.calculate({"plan": plan(metrics=["claim_count"], group_by=["rendering_npi"], filters=[only("rendering_npi", *npis)]), "steps": one}, None)["steps"]
    assert app._with_ranking([2], two) == [1, 2] and app._with_ranking([1], two) == [1]


# ---------- comparisons worked out by code ----------

def test_comparisons_match_the_table():
    rows = [("A", "F", 5.0), ("A", "M", 9.0), ("B", "F", 7.0), ("B", "M", 6.0), ("C", "F", 3.0), ("C", "M", 3.001)]
    said = " ".join(F.comparisons([F.Measure("x", "Denial rate", "percent")], ["plan_type", "sex"], rows))
    assert "higher for women than men in B." in said and "higher for men than women in A." in said and "same for women and men in C" in said and "widest gap was in A" in said
    assert "in A" not in " ".join(F.comparisons([F.Measure("x", "Denial rate", "percent")], ["plan_type", "sex"], rows, {("A", "M")}))
    assert F.comparisons([F.Measure("x", "Denial rate", "percent")], ["plan_type"], [("A", 1.0)]) == []


def test_every_two_way_plain_answer_passes_its_own_check():
    app = Assistant(model=object())
    for metric, groups in [("denial_rate", ["age_band", "network_status"]), ("total_pmpm", ["age_band", "sex"]), ("cost_per_claim", ["claim_type", "network_status"]),
                           ("denial_rate", ["income_band", "network_status"]), ("er_visits_per_1000", ["payer_type", "sex"]), ("denial_rate", ["state"])]:
        step = app.calculate({"plan": plan(metrics=[metric], group_by=groups), "steps": []}, None)["steps"][0]
        facts = app._facts([step]); plain = app._plain(facts, [step], always=True)
        assert F.problems_with(plain, facts, app._scope([step], "x"), app._labels([step])) == [], plain
        assert "highest" in plain or len(step.result.rows) <= F.MOST_PLAIN


def test_the_last_number_is_kept_and_broken_sentences_are_not():
    facts = [F.Fact("F1", "ER visits, A, F", "311.1", 0, ("A", "F"), measure="ER visits"), F.Fact("F2", "ER visits, A, M", "575.8", 0, ("A", "M"), measure="ER visits")]
    assert F.link("In A, men had [F2], compared to women [F1].", facts) == "In A, men had [F2], compared to women ([F1])."
    assert F.link("In A, men had [F2] and women have [F1].", facts).endswith("have [F1].")
    check = lambda text: " ".join(F.problems_with(text, facts, F.Scope([2022], []), []))
    assert "arithmetic" in check("In A, men were higher than women by [F2] minus [F1].")
    assert "not complete" in check("In A, men had [F2] and women have.") and "not complete" in check("In A, men had ([F2] visits.")
    assert "not higher" in check("In A, women had [F1], higher than men at [F2].") and check("In A, men had [F2], higher than women at [F1].") == ""


def test_a_long_plain_answer_says_when_small_groups_were_left_out():
    app = Assistant(model=object())
    step = app.calculate({"plan": plan(group_by=["state"], filters=[only("payer_type", "medicaid")], years=[2023]), "steps": []}, None)["steps"][0]
    facts = app._facts([step])
    assert any(f.small for f in facts) and app._plain(facts, [step], always=True).startswith("Among the groups big enough to rank, ")


# ---------- who changed the most ----------

SPLIT = [("Red", 2021, 500.0), ("Red", 2022, 480.0), ("Red", 2023, 400.0), ("Blue", 2021, 1800.0), ("Blue", 2022, 1790.0), ("Blue", 2023, 1710.0),
         ("Green", 2021, 90.0), ("Green", 2022, 95.0), ("Green", 2023, 97.0)]


def test_who_changed_the_most_is_worked_out_by_code():
    said = " ".join(F.comparisons([F.Measure("x", "Medical paid", "dollars")], ["claim_type", "year"], SPLIT))
    assert "2021 to 2023: fell the most in amount for Red, and in percent for Red." in said
    assert "2021 to 2023: rose the most in amount for Green" in said


def test_a_false_largest_change_is_refused():
    facts = F.build([F.Measure("x", "Medical paid", "dollars")], ["claim_type", "year"], SPLIT, {})
    of = lambda group, period, percent=False: next(f.id for f in facts if f.groups == (group,) and f"{period}{', as a percent' if percent else ''}" == f.meaning.split(f"{group}, ")[-1])
    bad = lambda text: F._not_the_biggest_change(text, facts)
    assert bad(f"The largest drop was in Blue claims, which decreased by [{of('Blue', '2021 to 2023')}].")
    assert not bad(f"The largest drop was in Red claims, which decreased by [{of('Red', '2021 to 2023')}].")
    assert bad(f"Blue fell the most, by [{of('Blue', '2021 to 2023', True)}].") and not bad(f"Red fell the most, by [{of('Red', '2021 to 2023', True)}].")
    assert bad(f"The largest drop was in Blue, from [{of('Blue', '2021')}] to [{of('Blue', '2023')}].")
    assert not bad(f"The largest increase was in Green, by [{of('Green', '2021 to 2022')}].") and not bad(f"Blue saw a drop of [{of('Blue', '2021 to 2022')}].")
    assert not F._not_the_most(f"Red fell the most, from [{of('Red', '2021')}] to [{of('Red', '2023')}].", facts)


def test_second_highest_is_not_a_claim_to_be_the_highest():
    paid = F.Measure("medical_paid", "Medical paid", "dollars")
    facts = F.build([paid], ["state"], [("Ohio", 900.0), ("Texas", 700.0)], {})
    facts += [F.Fact("F3", "difference in paid amount between top and second state", "$200", measure="difference in paid amount between top and second state")]
    scope = F.Scope([2022], [])
    assert not F.problems_with("Ohio was paid the most, with [F1]. The second-highest state, Texas, was paid [F2].", facts, scope, [])
    assert F.problems_with("Texas had the highest medical paid, at [F2].", facts, scope, [])
    three = F.build([paid], ["state"], [("Ohio", 900.0), ("Texas", 700.0), ("Utah", 100.0)], {})
    assert F._not_the_most("Utah had the second-highest medical paid, at [F3].", three) and not F._not_the_most("Utah had the third highest medical paid, at [F3].", three)
