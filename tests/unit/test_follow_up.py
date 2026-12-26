"""Follow-ups: only the part the user names may change. Scripted model replies, so it costs nothing."""

import pytest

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
    from claims import facts as F
    from claims.checks import GroupSize
    measure = F.Measure("denial_rate", "Denial rate", "percent")
    sizes = {("OH",): GroupSize(12, 5), ("TX",): GroupSize(400, 80)}
    facts = F.build([measure], ["state"], [("OH", 30.0), ("TX", 11.0)], sizes, rule={"min_claims": 30, "min_members": 10})
    assert [f.small for f in facts[:2]] == [True, False] and "TOO SMALL" in facts[0].meaning
    check = lambda text: F.problems_with(text, facts, F.Scope([2022], []), [])
    assert "too small to rank" in check("Ohio had the highest denial rate, at [F1].")[0]
    assert check("Ohio had a denial rate of [F1].") == [] and check("Texas had the highest denial rate, at [F2].") == []


def test_a_comparison_with_every_state_is_not_told_as_one_state():
    from claims import facts as F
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
    from claims import facts as F
    from claims.checks import GroupSize
    facts = F.build([F.Measure("visits", "ER visits", "number")], ["member_id"], [("MBR1", 4)], {("MBR1",): GroupSize(4, 1)},
                    rule={"min_claims": 30, "min_members": 10})
    assert not facts[0].small


def test_the_first_and_last_of_the_big_groups_are_marked():
    from claims import facts as F
    from claims.checks import GroupSize
    big, small = GroupSize(400, 80), GroupSize(12, 5)
    rows, sizes = [("OH", 30.0), ("TX", 11.0), ("CA", 9.0), ("NY", 10.0)], {("OH",): small, ("TX",): big, ("CA",): big, ("NY",): big}
    facts = F.build([F.Measure("denial_rate", "Denial rate", "percent")], ["state"], rows, sizes, rule={"min_claims": 30, "min_members": 10})
    marked = {w: [f.groups[0] for f in facts if f"({w} of" in f.meaning] for w in ("HIGHEST", "LOWEST")}
    assert marked == {"HIGHEST": ["TX"], "LOWEST": ["CA"]}


def test_other_groups_are_not_described_without_numbers():
    from claims import facts as F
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
