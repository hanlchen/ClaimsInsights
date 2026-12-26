"""Spending limits, tested without spending anything."""

import json

import botocore.exceptions as aws
import pytest
from pydantic import BaseModel

from claims.agents.model import BedrockModel, LimitReached, ModelFailed, Usage
from claims.ledger import Ledger, LedgerError, OverBudget

CONFIG = {
    "region": "x", "agents": {"planner": {"model": "m", "max_tokens": 1000}},
    "prices": {"m": {"input": 1.0, "output": 10.0}},
    "limits": {"calls_per_question": 10, "dollars_per_question": 0.25, "project_cap": 10, "approved_up_to": 5},
}


class Reply(BaseModel):
    word: str


class FakeAWS:
    """Stands in for Bedrock. Each item is a reply text or an error to raise."""
    def __init__(self, *items):
        self.items, self.requests = list(items), []

    def converse(self, **request):
        self.requests.append(request)
        item = self.items.pop(0) if self.items else '{"word": "hi"}'
        if isinstance(item, Exception):
            raise item
        return {"output": {"message": {"content": [{"text": item}]}}, "stopReason": "end_turn",
                "usage": {"inputTokens": 100, "outputTokens": 10}}


def client_error(code):
    return aws.ClientError({"Error": {"Code": code, "Message": "no"}}, "Converse")


@pytest.fixture
def ledger(tmp_path):
    path = tmp_path / "spend.jsonl"
    Ledger.start(path, 0.0)
    return Ledger(10, 5, path)


def model(ledger, *items, **limits):
    config = {**CONFIG, "limits": {**CONFIG["limits"], **limits}}
    return BedrockModel(config, ledger, FakeAWS(*items))


def test_real_cost_replaces_the_reservation(ledger):
    usage = Usage()
    assert model(ledger).ask("planner", "s", "m", Reply, usage).word == "hi"
    assert ledger.spent() == pytest.approx(0.0002) == usage.dollars
    assert usage.calls == 1


def test_a_crash_keeps_the_full_amount(ledger):
    ledger.reserve(1.25)
    assert Ledger(10, 5, ledger.path).spent() == 1.25  # read again from disk


@pytest.mark.parametrize("spent,ok", [(4.90, True), (4.995, False), (9.99, False)])
def test_stops_at_the_approved_amount(tmp_path, spent, ok):
    Ledger.start(tmp_path / "l", spent)
    m = model(Ledger(10, 5, tmp_path / "l"))
    if ok:
        m.ask("planner", "s", "m", Reply, Usage())
    else:
        with pytest.raises(OverBudget):
            m.ask("planner", "s", "m", Reply, Usage())
        assert m.client.requests == []


def test_never_passes_the_hard_cap_even_if_more_is_approved(tmp_path):
    Ledger.start(tmp_path / "l", 9.999)
    with pytest.raises(OverBudget):
        Ledger(10, 50, tmp_path / "l").reserve(0.01)


@pytest.mark.parametrize("damage", ["not json\n", '{"id": "a"}\n', '{"id": "a", "dollars": -5}\n', '{"id": "a", "dollars": NaN}\n'])
def test_damaged_record_blocks_calls(ledger, damage):
    with open(ledger.path, "a") as f:
        f.write(damage)
    m = model(ledger)
    with pytest.raises(LedgerError):
        m.ask("planner", "s", "m", Reply, Usage())
    assert m.client.requests == []


def test_missing_or_empty_record_blocks_calls(tmp_path):
    with pytest.raises(LedgerError):
        model(Ledger(10, 5, tmp_path / "none")).ask("planner", "s", "m", Reply, Usage())
    (tmp_path / "empty").touch()
    with pytest.raises(LedgerError):
        model(Ledger(10, 5, tmp_path / "empty")).ask("planner", "s", "m", Reply, Usage())


def test_record_cannot_be_restarted(ledger):
    with pytest.raises(FileExistsError):
        Ledger.start(ledger.path, 0.0)


def test_question_limits(ledger):
    m, usage = model(ledger), Usage()
    for _ in range(10):
        m.ask("planner", "s", "m", Reply, usage)
    with pytest.raises(LimitReached):
        m.ask("planner", "s", "m", Reply, usage)
    with pytest.raises(LimitReached):
        m.ask("planner", "s", "m", Reply, Usage(dollars=0.245))
    assert len(m.client.requests) == 10


def test_bad_replies_are_retried_once(ledger):
    assert model(ledger, "not json").ask("planner", "s", "m", Reply, Usage()).word == "hi"
    with pytest.raises(ModelFailed):
        model(ledger, "not json", '{"other": 1}').ask("planner", "s", "m", Reply, Usage())


def test_refused_calls_cost_nothing_but_unknown_errors_count_in_full(ledger, monkeypatch):
    monkeypatch.setattr("time.sleep", lambda s: None)
    with pytest.raises(ModelFailed, match="AccessDenied"):
        model(ledger, client_error("AccessDeniedException")).ask("planner", "s", "m", Reply, Usage())
    assert ledger.spent() == 0
    assert model(ledger, client_error("ThrottlingException")).ask("planner", "s", "m", Reply, Usage()).word == "hi"
    before = ledger.spent()
    with pytest.raises(ModelFailed):
        model(ledger, aws.ReadTimeoutError(endpoint_url="x")).ask("planner", "s", "m", Reply, Usage())
    assert ledger.spent() - before > 0.01


def test_every_call_has_an_output_limit_and_a_strict_format(ledger):
    m = model(ledger)
    m.ask("planner", "s", "m", Reply, Usage())
    r = m.client.requests[0]
    assert r["inferenceConfig"]["maxTokens"] == 1000
    schema = json.loads(r["outputConfig"]["textFormat"]["structure"]["jsonSchema"]["schema"])
    assert schema["additionalProperties"] is False and schema["required"] == ["word"]


def test_an_expired_sign_in_costs_nothing_but_a_timeout_counts_in_full(ledger):
    from botocore.exceptions import LoginRefreshRequired, NoCredentialsError, ReadTimeoutError
    from claims.agents.model import ModelFailed, NotSignedIn
    before = ledger.spent()
    for error in (LoginRefreshRequired(), NoCredentialsError()):
        usage = Usage()
        with pytest.raises(NotSignedIn, match="aws login"):
            model(ledger, error).ask("planner", "s", "m", Reply, usage)
        assert ledger.spent() == before and usage.dollars == 0
    with pytest.raises(ModelFailed):
        model(ledger, ReadTimeoutError(endpoint_url="x")).ask("planner", "s", "m", Reply, Usage())
    assert ledger.spent() > before


def test_a_blank_reply_is_asked_for_again_with_some_variation(monkeypatch):
    from pydantic import BaseModel
    from claims.agents.model import BedrockModel, Usage

    class Reply(BaseModel):
        word: str

    used, replies = [], [(" \n \n", "max_tokens"), ('{"word": "yes"}', "end_turn")]
    model = BedrockModel.__new__(BedrockModel)
    monkeypatch.setattr(model, "_call", lambda *a: used.append(a[-1]) or replies.pop(0), raising=False)
    assert model.ask("planner", "", "", Reply, Usage()).word == "yes" and used == [0.0, 0.3]
