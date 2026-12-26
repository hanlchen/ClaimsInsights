"""The chart choice and the page, with scripted model replies. Costs nothing."""


import pytest
from streamlit.testing.v1 import AppTest

from claims.agents import graph
from claims.agents.graph import Assistant, WriterReply
from claims.agents.model import NotSignedIn
from claims.chart import chart_for, number
from claims.metrics import ROOT
from claims.plan import PERIOD_QUESTION
from claims.safety.database import DATABASE
from test_graph import Script, plan

pytestmark = pytest.mark.skipif(not DATABASE.exists(), reason="run claims-build first")
PAGE = str(ROOT / "app" / "streamlit_app.py")
SAY = WriterReply(answer="Ohio had [F1].", points=[], next_question="What about Texas?")


@pytest.fixture(scope="module")
def result():
    app = Assistant(model=object())
    def go(metric, groups, **more):
        step = app.calculate({"plan": plan(metrics=[metric], group_by=groups, years=(2021, 2022, 2023), **more), "steps": []}, None)["steps"][0]
        assert not step.problem
        return app._details(step)
    return go


def test_the_chart_fits_the_result(result):
    kind = lambda *a, **k: getattr(chart_for(result(*a, **k)), "kind", None)
    assert kind("denial_rate", ["year"]) == "columns" and kind("denial_rate", ["state"]) == "bars"
    assert kind("denial_rate", ["claim_type", "network_status"]) == "pairs" and kind("medical_paid", ["year", "claim_type"]) == "lines"
    assert kind("medical_paid", ["year", "age_band"]) is None
    assert kind("denial_rate", []) is None and kind("denial_rate", ["provider_specialty"]) is None and kind("denial_rate", ["state", "claim_type"]) is None


def test_a_change_is_drawn_part_by_part_without_the_total(result):
    app = Assistant(model=object())
    step = app.calculate({"plan": plan(metrics=["why_total_cost"], years=(2021, 2022), group_by=(), base=2021), "steps": []}, None)["steps"][0]
    c = chart_for(app._details(step))
    assert c.kind == "change" and len(c.rows) == 6 and any(r["value"] < 0 for r in c.rows) and any(r["value"] > 0 for r in c.rows)


def test_two_years_and_many_groups_are_drawn_as_pairs():
    rows = [[g, y, f"${v},000"] for v, g in enumerate("ABCDE", 1) for y in ("2022", "2023")]
    c = chart_for({"groups": 2, "columns": ["Age band", "Year", "Pharmacy paid"], "rows": rows, "small": []})
    assert c.kind == "pairs" and {r["series"] for r in c.rows} == {"2022", "2023"} and len(c.rows) == 10


def test_the_chart_shows_the_same_numbers_as_the_table(result):
    x = result("medical_paid", ["rendering_npi"], rank="highest", top=3)
    c = chart_for(x)
    assert [r["shown"] for r in c.rows] == [r[-1] for r in x["rows"]] and x["rows"][0][1] in c.rows[0]["label"]
    assert number("-$1,200.50") == -1200.5 and number("13.2%") == 13.2 and number("no data") is None


def test_small_groups_are_marked(result):
    x = result("total_pmpm", ["age_band", "sex"])
    assert any(x["small"]) and any("small group" in r["shown"] for r in chart_for(x).rows)
    assert not any(result("medical_paid", ["age_band"])["small"])  # a total can be small, and is still a fair total


@pytest.fixture
def page(monkeypatch, tmp_path):
    def go(*replies):
        script = Script(*replies)
        monkeypatch.setattr(graph, "BedrockModel", lambda: script)
        monkeypatch.setattr(Assistant.__init__, "__defaults__", (None, None, tmp_path / "runs.jsonl"))
        at = AppTest.from_file(PAGE, default_timeout=30).run()
        assert not at.exception
        return at, script
    return go


def words(at):
    return " ".join(str(x.value) for x in [*at.markdown, *at.caption, *at.warning, *at.info]).replace("\\", "")


def test_the_page_says_the_data_is_synthetic_and_whose_it_is(page):
    at, _ = page()
    assert "synthetic" in words(at) and "XpertSystems.ai" in words(at) and "CC-BY-NC-4.0" in words(at)


def test_a_question_then_a_period_then_an_answer(page):
    states = plan(metrics=["medical_paid"], years=(2022,), group_by=("state",), rank="highest", top=2)
    at, script = page(states, states, SAY.model_copy(update={"answer": "The top state had [F1]."}), SAY.model_copy(update={"answer": "The top state had [F1]."}))
    at.chat_input[0].set_value("Which state had the highest medical cost?").run()
    assert PERIOD_QUESTION in words(at)
    next(b for b in at.button if b.label == "2022").click().run()
    assert not at.exception and at.dataframe and at.code and "SELECT" in at.code[0].value
    assert "The user replied: 2022" in script.sent[1][2].replace("\\n", " ")


def test_a_problem_is_shown_in_plain_words(page):
    at, _ = page(NotSignedIn("Your AWS sign-in has expired. Run: aws login"))
    at.chat_input[0].set_value("Denial rate in 2022?").run()
    assert "sign-in has expired" in words(at) and not at.exception
    at, _ = page(RuntimeError("secret detail"))
    at.chat_input[0].set_value("Denial rate in 2022?").run()
    assert "Something went wrong" in words(at) and "secret detail" not in words(at) and not at.exception


def test_a_new_conversation_forgets_the_last_one(page):
    at, _ = page(NotSignedIn("Expired."))
    at.chat_input[0].set_value("Denial rate in 2022?").run()
    next(b for b in at.button if b.label == "New conversation").click().run()
    assert "Expired" not in words(at) and any("inpatient stay" in b.label for b in at.button)
