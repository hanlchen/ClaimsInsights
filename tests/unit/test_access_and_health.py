"""Who may come in, what is logged, and when an alert goes out."""

import json
import os

import psycopg
import pytest

from claims import health, runs
from claims.access import on_this_computer, visitor
from claims.runs import Runs

SERVER = "postgresql://claims_reader@db.example.com/claims"
SET_UP = {"auth": {"client_id": "x"}, "people": {"allowed": ["Ann@example.com"], "admins": ["boss@example.com"]}}


def person(email, verified=True, inside=True):
    return {"is_logged_in": inside, "email": email, "email_verified": verified}


def test_without_sign_in_the_page_opens_only_for_data_on_this_computer():
    assert visitor({}, {}, None).admin and visitor({}, {}, "postgresql://r@/claims?host=/tmp/pg&port=5433").may_ask
    for address in (SERVER, "postgresql://r@/claims", "postgresql://r@localhost,db.example.com/claims", "postgresql://r@localhost/claims?hostaddr=10.0.0.4"):
        assert not on_this_computer(address) and visitor({}, {}, address).problem == "not_set_up", address


@pytest.mark.parametrize("user,problem", [
    ({}, "sign_in"), (person("ann@example.com", inside=False), "sign_in"), (person("stranger@example.com"), "not_allowed"), (person(""), "not_allowed"),
    (person(None), "not_allowed"), (person("ann@example.com", verified=False), "not_allowed"), (person("ann@example.com", verified=None), "not_allowed")])
def test_only_invited_people_with_a_checked_address_come_in(user, problem):
    v = visitor(SET_UP, user, SERVER)
    assert v.problem == problem and not v.may_ask and not v.admin


def test_nobody_is_invited_when_the_list_is_missing():
    assert visitor({"auth": {"client_id": "x"}}, person("ann@example.com"), None).problem == "not_allowed"


def test_an_invited_person_may_ask_and_only_an_admin_sees_monitoring():
    ann, boss = visitor(SET_UP, person("ann@example.com"), SERVER), visitor(SET_UP, person("BOSS@example.com", "true"), SERVER)
    assert ann.may_ask and not ann.admin and boss.may_ask and boss.admin
    assert "ann" not in ann.who and "@" not in ann.who and ann.who != boss.who


ROW = {"status": "answered", "seconds": 9.0, "dollars": 0.01, "question": "How many?\0", "model_calls": [{}], "text": "5\0"}


def test_the_log_file_leaves_out_test_runs(tmp_path):
    log = Runs(tmp_path / "runs.jsonl")
    log.add(ROW), log.report(log.add(ROW, "local"), "too low", "local")
    asked, reports = log.since(1)
    assert len(asked) == 1 and asked[0]["id"] == reports[0]["run_id"] and reports[0]["note"] == "too low"
    assert len((tmp_path / "runs.jsonl").read_text().splitlines()) == 2


def test_the_pages_daily_limit_leaves_out_programs_that_use_the_api(tmp_path):
    log = Runs(tmp_path / "runs.jsonl")
    log.add(ROW, "local"), log.add(ROW, "api:ann")
    assert log.today() == 1 and len(log.since(1)[0]) == 2


def test_an_answer_is_not_lost_when_the_log_is_down(tmp_path):
    log = Runs(tmp_path / "runs.jsonl")
    log.address = f"postgresql://nobody@/claims?host={tmp_path}"
    log.report(log.add(ROW, "local"), "wrong")
    assert json.loads(log.file.read_text())["status"] == "answered" and log.reports.exists()


# It writes a row, so it never runs against the log of the real app.
@pytest.mark.skipif(not os.environ.get("CLAIMS_LOG_URL") or not on_this_computer(os.environ["CLAIMS_LOG_URL"]), reason="needs CLAIMS_LOG_URL on this computer")
def test_the_log_login_can_add_and_read_but_not_change_or_see_claims():
    log = Runs(runs.RUN_LOG)
    run = log.add(ROW, "test-login")
    log.report(run, "x'); DROP TABLE ops.run; --", "test-login")
    asked, reports = log.since(1)
    assert run in {r["id"] for r in asked} and run in {r["run_id"] for r in reports}
    for sql in ("DELETE FROM ops.run", "UPDATE ops.run SET who = ''", "TRUNCATE ops.report", "DROP TABLE ops.run", "SELECT * FROM mart.dim_member", "CREATE TABLE ops.x (a int)"):
        with psycopg.connect(log.address, autocommit=True) as con, pytest.raises(psycopg.Error):
            con.execute(sql)
    if reader := os.environ.get("CLAIMS_DATABASE_URL"):
        with psycopg.connect(reader) as con, pytest.raises(psycopg.Error):
            con.execute("SELECT * FROM ops.run")


def test_alerts():
    good, bad, slow = {**ROW}, {**ROW, "status": "stopped"}, {**ROW, "seconds": 60.0}
    failing = lambda rows, reports=(): [c.name for c in health.of_runs(rows, list(reports)) if not c.ok]
    assert failing([]) == [] and failing([good] * 10) == [] and failing([good] * 8 + [bad] * 2) == []
    assert failing([good] * 7 + [bad] * 3) == ["Failed questions"] and failing([bad] * 4) == []  # too few to say
    assert failing([slow] * 6) == ["Speed"] and failing([good], [{}]) == ["Answers reported as wrong"]
    assert health.of_spending(13.4, 15).ok and not health.of_spending(13.5, 15).ok
    assert not health.of_spending(14, 15).urgent and health.of_spending(15, 15).urgent


def test_only_an_urgent_problem_sends_the_email(monkeypatch, tmp_path):
    """With the real AWS library, up to the network, and only the settings the server has."""
    from botocore.client import BaseClient
    for name in [n for n in os.environ if n.startswith("AWS_")]:
        monkeypatch.delenv(name)
    keys = tmp_path / "aws"
    keys.write_text("[server]\naws_access_key_id = x\naws_secret_access_key = x\n")
    for name, value in {"AWS_PROFILE": "server", "AWS_REGION": "us-east-2", "AWS_SHARED_CREDENTIALS_FILE": str(keys), "AWS_CONFIG_FILE": str(tmp_path / "none")}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr("boto3.DEFAULT_SESSION", None)
    sent = []
    monkeypatch.setattr(BaseClient, "_make_api_call", lambda self, name, given: sent.append((self.meta.region_name, name, given["Namespace"], given["MetricData"][0]["Value"])))
    health.report([health.Check("a", True, ""), health.Check("b", False, "", urgent=False)])
    health.report([health.Check("a", False, "")])
    assert sent == [("us-east-2", "PutMetricData", "ClaimsInsights", 1), ("us-east-2", "PutMetricData", "ClaimsInsights", 0)]


def test_a_spending_record_that_cannot_be_opened_is_a_finding_and_not_a_crash(monkeypatch):
    def closed(self):
        raise PermissionError("read-only")
    monkeypatch.setattr(health.Ledger, "spent", closed)
    monkeypatch.setattr(health.Runs, "since", lambda self, days: ([], []))
    spending = next(c for c in health.checks() if c.name == "Model spending")
    assert not spending.ok and spending.urgent
