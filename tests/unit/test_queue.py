"""The API, the queue and the workers, on a database of their own that is made and removed here. No model is asked."""

import os
import threading
import time
import uuid
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

import psycopg
import pytest
from psycopg.conninfo import make_conninfo
from starlette.testclient import TestClient

from claims import queue as Q, worker
from claims.access import on_this_computer
from claims.agents.graph import Answer
from claims.api import make_app

OWNER, QUEUE = os.environ.get("CLAIMS_OWNER_URL"), os.environ.get("CLAIMS_QUEUE_URL")
pytestmark = pytest.mark.skipif(not (OWNER and QUEUE and on_this_computer(OWNER) and on_this_computer(QUEUE)),
                                reason="needs CLAIMS_OWNER_URL and CLAIMS_QUEUE_URL on this computer")


@pytest.fixture(scope="module")
def database():
    name = f"claims_test_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(OWNER, autocommit=True) as con:
        con.execute(f"CREATE DATABASE {name}")
    owner = make_conninfo(OWNER, dbname=name)
    try:
        with psycopg.connect(owner) as con:
            con.execute("CREATE SCHEMA ops")
            for line in Q.SETUP * 2:  # safe to run again
                con.execute(line)
        yield owner, make_conninfo(QUEUE, dbname=name)
    finally:
        with psycopg.connect(OWNER, autocommit=True) as con:
            con.execute(f"DROP DATABASE {name} WITH (FORCE)")


@pytest.fixture
def queue(database):
    with psycopg.connect(database[0]) as con:
        con.execute("TRUNCATE ops.queue, ops.caller")
    q = Q.Queue(database[1])
    q.owner = database[0]
    q.keys = {name: Q.new_key(database[0], name, 1000) for name in ("ann", "bob")}
    yield q
    q.close()


def sql(queue, text, *values):
    with psycopg.connect(queue.owner) as con:
        done = con.execute(text, values)
        return done.fetchall() if done.description else None


class Stub:
    """Stands in for the Assistant. Counts how often each question was worked on."""
    def __init__(self, reply=None, seconds=0.0):
        self.reply, self.seconds, self.asked, self.seen, self.who = reply or (lambda q: Answer("answered", f"about {q}", question=q)), seconds, Counter(), [], ""

    def ask(self, question, earlier=None, progress=lambda s: None, before=None, known=None):
        if not before and not earlier and question.lower() in known:
            return known[question.lower()]
        self.asked[question.lower()] += 1
        self.seen.append((question, earlier, before, self.who))
        progress("Planning")
        time.sleep(self.seconds)
        found = self.reply(question)
        if isinstance(found, Exception):
            raise found
        known[question.lower()] = found
        return found


def run_until_empty(queue, stub, workers=4, seconds=30):
    stop = threading.Event()
    threads = worker.start(queue, lambda: stub, workers, stop)
    end = time.time() + seconds
    while queue.counts() and time.time() < end:
        time.sleep(0.05)
    stop.set()
    [t.join() for t in threads]
    assert not queue.counts()


def client(queue, name="ann"):
    return TestClient(make_app(queue), headers={"Authorization": f"Bearer {queue.keys[name]}"})


# ---------- the queue ----------

def test_no_two_workers_get_the_same_question(queue):
    ids = [queue.add("ann", f"question {n}") for n in range(60)]
    with ThreadPoolExecutor(12) as pool:
        got = [j.id for j in pool.map(lambda _: queue.take(), range(60)) if j]
    while job := queue.take():
        got.append(job.id)
    assert sorted(got) == ids


def test_a_question_of_a_lost_worker_goes_to_another_and_only_the_new_answer_counts(queue):
    id = queue.add("ann", "x")
    lost = queue.take()
    assert queue.take() is None
    sql(queue, "UPDATE ops.queue SET taken_at = now() - interval '4 minutes'")
    queue.still_working(lost)
    sql(queue, "UPDATE ops.queue SET taken_at = taken_at - interval '4 minutes'")
    assert queue.take() is None  # it showed a sign of life
    sql(queue, "UPDATE ops.queue SET taken_at = now() - interval '6 minutes'")
    new = queue.take()
    assert new.id == id and new.tries == 2
    assert not queue.finish(lost, {"text": "old"}) and not queue.put_back(lost, 0)
    assert queue.finish(new, {"text": "new"}) and queue.get("ann", id)["answer"] == {"text": "new"}


def test_a_question_whose_workers_keep_disappearing_is_given_up(queue):
    id = queue.add("ann", "x")
    for _ in range(Q.MOST_TRIES):
        assert queue.take()
        sql(queue, "UPDATE ops.queue SET taken_at = now() - interval '6 minutes'")
    assert queue.take() is None and queue.get("ann", id)["status"] == "failed"


def test_one_callers_long_list_does_not_hold_up_another(queue):
    for n in range(20):
        queue.add("ann", f"a{n}")
    queue.add("bob", "b")
    assert [queue.take().caller for _ in range(3)] == ["ann", "bob", "ann"]


def test_the_days_limit_holds_when_questions_come_together(queue):
    Q.new_key(queue.owner, "small", 5)

    def add(n):
        try:
            return queue.add("small", f"q{n}")
        except Q.TooMany:
            return None
    with ThreadPoolExecutor(10) as pool:
        assert sum(x is not None for x in pool.map(add, range(30))) == 5
    sql(queue, "UPDATE ops.queue SET at = now() - interval '25 hours'")
    assert queue.add("small", "tomorrow")


def test_the_queue_login_can_do_nothing_else(queue, database):
    queue.add("ann", "x")
    for text in ("DELETE FROM ops.queue", "TRUNCATE ops.queue", "UPDATE ops.queue SET question = 'y'", "UPDATE ops.queue SET caller = 'bob'",
                 "INSERT INTO ops.caller (name, key_hash, per_day) VALUES ('me', 'x', 9)", "UPDATE ops.caller SET per_day = 9999", "DROP TABLE ops.queue"):
        with psycopg.connect(database[1]) as con, pytest.raises(psycopg.errors.InsufficientPrivilege):
            con.execute(text)
    with psycopg.connect(QUEUE) as con, pytest.raises(psycopg.errors.InsufficientPrivilege):
        con.execute("SELECT * FROM mart.dim_member")


def test_stuck_means_waiting_and_nobody_working(queue):
    assert not queue.stuck()
    queue.add("ann", "x"), queue.add("ann", "y")
    assert not queue.stuck()
    sql(queue, "UPDATE ops.queue SET ready_at = now() - interval '11 minutes'")
    assert queue.stuck()
    queue.take()
    assert not queue.stuck()


# ---------- the workers ----------

def test_500_questions_at_once(queue):
    api = client(queue)
    with ThreadPoolExecutor(50) as pool:
        replies = list(pool.map(lambda n: api.post("/questions", json={"question": f"question {n}"}), range(500)))
    assert {r.status_code for r in replies} == {202}
    stub = Stub(seconds=0.01)
    run_until_empty(queue, stub, workers=10)
    assert len(stub.asked) == 500 and set(stub.asked.values()) == {1}  # every one answered, none twice
    found = api.get(f"/questions/{replies[123].json()['id']}").json()
    assert found["status"] == "done" and found["answer"]["text"] == "about question 123"


def test_the_same_question_many_times_asks_the_model_once(queue):
    queue.add("ann", "Total cost?")
    stub, first = Stub(seconds=0.3), queue.take()
    ids = [queue.add("ann", "total COST?") for _ in range(20)]
    assert queue.take() is None  # the first one is still being answered
    known = {}
    worker.answer(queue, stub, first, known)
    while job := queue.take():
        worker.answer(queue, stub, job, known)
    assert sum(stub.asked.values()) == 1 and all(queue.get("ann", i)["answer"]["text"] == "about Total cost?" for i in ids)


def test_two_free_workers_do_not_take_the_same_words_at_the_same_moment(queue):
    for round in range(10):
        for _ in range(8):
            queue.add("ann", f"same words {round}")
    with ThreadPoolExecutor(8) as pool:
        got = [j.question for j in pool.map(lambda _: queue.take(), range(40)) if j]
    assert len(got) == len(set(got)) == 10


def test_when_the_ai_is_busy_the_question_waits_and_the_worker_rests(queue):
    id, busy = queue.add("ann", "x"), Stub(lambda q: Answer("stopped", "busy", stopped_by="busy"))
    rests = []
    for _ in range(Q.MOST_WAITS):
        job = queue.take()
        rests.append(worker.answer(queue, busy, job, {}))
        assert queue.take() is None  # not before its pause is over
        sql(queue, "UPDATE ops.queue SET ready_at = now()")
    assert all(b > a for a, b in zip(rests, rests[1:-1])) and rests[-1] == 0
    assert queue.get("ann", id)["status"] == "failed"


def test_a_spending_limit_is_not_tried_again(queue):
    id = queue.add("ann", "x")
    assert worker.answer(queue, Stub(lambda q: Answer("stopped", "no money", stopped_by="budget")), queue.take(), {}) == 0
    assert queue.get("ann", id)["status"] == "failed"


def test_an_unexpected_error_does_not_stop_the_worker(queue, monkeypatch):
    monkeypatch.setattr(worker, "pause_after", lambda tries: 0)
    bad, good = queue.add("ann", "bad"), queue.add("ann", "good")
    run_until_empty(queue, Stub(lambda q: RuntimeError("secret detail") if q == "bad" else Answer("answered", "fine")), workers=1)
    found = client(queue).get(f"/questions/{bad}")
    assert found.json()["status"] == "failed" and "secret" not in found.text and queue.get("ann", good)["status"] == "done"


def test_a_stopped_worker_finishes_its_question(queue):
    id, stop, stub = queue.add("ann", "x"), threading.Event(), Stub(seconds=0.5)
    threads = worker.start(queue, lambda: stub, 1, stop)
    while not stub.seen:
        time.sleep(0.01)
    queue.add("ann", "later")
    stop.set(), threads[0].join()
    assert queue.get("ann", id)["status"] == "done" and queue.counts() == {"waiting": 1}


def test_a_reply_carries_what_came_before(queue):
    stub = Stub(lambda q: Answer("clarify", "Which year?", question=q, calls=1) if q == "cost?" else Answer("answered", "$5", ["a point"], question="full " + q))
    first = queue.add("ann", "cost?")
    worker.answer(queue, stub, queue.take(), {})
    second = queue.add("ann", "2023", first)
    worker.answer(queue, stub, queue.take(), {})
    queue.add("ann", "and 2022?", second)
    worker.answer(queue, stub, queue.take(), {})
    (_, a1, b1, who), (_, a2, b2, _), (_, a3, b3, _) = stub.seen
    assert (a1, b1, who) == (None, None, "api:ann") and (a2.question, a2.clarification, a2.calls, b2) == ("cost?", "Which year?", 1, None)
    assert a3 is None and (b3.question, b3.answer) == ("full 2023", "$5 a point")


# ---------- the API ----------

def test_only_a_valid_key_comes_in_and_each_sees_only_its_own(queue):
    ann, bob = client(queue), client(queue, "bob")
    id = ann.post("/questions", json={"question": "mine"}).json()["id"]
    assert ann.get(f"/questions/{id}").json() == {"id": id, "status": "waiting", "question": "mine", "answer": None}
    assert bob.get(f"/questions/{id}").status_code == 404 and ann.get(f"/questions/{2**70}").status_code == 404
    assert bob.post("/questions", json={"question": "why?", "reply_to": id}).status_code == 404
    for header in ({}, {"Authorization": "Bearer wrong"}, {"Authorization": "Bearer "}, {"Authorization": f"Basic {queue.keys['ann']}"}):
        assert TestClient(make_app(queue), headers=header).post("/questions", json={"question": "x"}).status_code == 401
    old = queue.keys["ann"]
    Q.new_key(queue.owner, "ann", 10)
    assert queue.caller(old) is None and Q.remove_key(queue.owner, "bob") and queue.caller(queue.keys["bob"]) is None
    assert sql(queue, "SELECT count(*) FROM ops.caller WHERE key_hash = %s", old)[0][0] == 0  # the key itself is not kept


@pytest.mark.parametrize("body,code", [
    (b"no", 400), (b"[]", 400), (b"{}", 400), (b'{"question": 5}', 400), (b'{"question": "  "}', 400), (b'{"question": "\\u0000"}', 400),
    (b'{"question": "x", "who": "bob"}', 400), (b'{"question": "x", "reply_to": true}', 400), (b'{"question": "x", "reply_to": 99999999999999999999}', 400),
    (b'{"question": "\\ud800"}', 400), (b'{"question": "' + b"x" * 1001 + b'"}', 400), (b"x" * 20_000, 413), (b"[" * 15_000, 400), (b'{"question": "x", "reply_to": 7}', 404)])
def test_a_bad_request_is_refused(queue, body, code):
    r = client(queue).post("/questions", content=body)
    assert r.status_code == code and r.json()["error"] and not queue.counts()


def test_the_limit_and_a_lost_database_have_their_own_answers(queue):
    queue.keys["one"] = Q.new_key(queue.owner, "one", 1)
    api = client(queue, "one")
    assert [api.post("/questions", json={"question": "x"}).status_code for _ in range(2)] == [202, 429]
    queue.close()
    assert api.get("/health").status_code == 503


def test_costs_and_settings_stay_inside(queue):
    id = queue.add("ann", "x")
    full = Answer("answered", "ok", dollars=0.5, calls=3, run_id="r", requests=[{"a": 1}], trace=[{"secret": 1}], steps=[{"sql": "SELECT 1", "rows": [["1"]], "route": "r"}])
    worker.answer(queue, Stub(lambda q: full), queue.take(), {})
    shown = client(queue).get(f"/questions/{id}").json()["answer"]
    assert shown["steps"] == [{"rows": [["1"]], "sql": "SELECT 1"}] and not {"dollars", "calls", "requests", "trace", "run_id"} & set(shown)
