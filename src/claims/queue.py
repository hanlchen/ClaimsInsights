"""Questions waiting for an answer: the table ops.queue in PostgreSQL. The API adds to it and the workers take from it.

The login in CLAIMS_QUEUE_URL can add and update questions and read who may ask. It cannot delete anything, make keys, or see the claims data.
A worker owns a question only while the row says "working" with its own number of tries. So a worker that was given up on cannot overwrite
the answer of the one that took over."""

import hashlib
import json
import os
import re
import secrets
from dataclasses import dataclass

import psycopg
from psycopg_pool import ConnectionPool

QUEUER = "claims_queue"
SETUP = (
    """CREATE TABLE IF NOT EXISTS ops.caller (name text PRIMARY KEY, key_hash text NOT NULL UNIQUE, per_day int NOT NULL,
       at timestamptz NOT NULL DEFAULT now())""",
    """CREATE TABLE IF NOT EXISTS ops.queue (id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY, caller text NOT NULL, question text NOT NULL,
       reply_to bigint REFERENCES ops.queue, status text NOT NULL DEFAULT 'waiting' CHECK (status IN ('waiting', 'working', 'done', 'failed')),
       tries int NOT NULL DEFAULT 0, at timestamptz NOT NULL DEFAULT now(), ready_at timestamptz NOT NULL DEFAULT now(), taken_at timestamptz,
       done_at timestamptz, answer jsonb)""",
    "CREATE INDEX IF NOT EXISTS queue_open ON ops.queue (status, id) WHERE status IN ('waiting', 'working')",
    "CREATE INDEX IF NOT EXISTS queue_caller ON ops.queue (caller, at)",
    f"GRANT USAGE ON SCHEMA ops TO {QUEUER}", f"GRANT SELECT ON ops.caller, ops.queue TO {QUEUER}",
    f"GRANT INSERT (caller, question, reply_to), UPDATE (status, tries, ready_at, taken_at, done_at, answer) ON ops.queue TO {QUEUER}")

SILENT = 300       # seconds without a sign of life before a question is given to another worker
MOST_TRIES = 3     # for a question whose worker keeps disappearing
MOST_WAITS = 5     # for a question the AI service is too busy for
GAVE_UP = {"status": "stopped", "text": "This question could not be answered after several tries."}


class TooMany(Exception):
    """This caller has used up the day's questions."""


class NoSuchQuestion(Exception):
    """The question being replied to does not exist, belongs to someone else, or has no answer yet."""


@dataclass
class Job:
    id: int
    caller: str
    question: str
    tries: int
    earlier: dict | None = None   # the answer this is a reply to


def key_hash(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def new_key(owner: str, name: str, per_day: int) -> str:
    """A key for one calling program. Only its fingerprint is kept, so it can be shown once. The same name again replaces the old key."""
    if not re.fullmatch(r"[a-z0-9-]{1,40}", name):
        raise ValueError("A name has only small letters, numbers and dashes, 40 at most.")
    if per_day < 1:
        raise ValueError("The number of questions a day must be 1 or more.")
    key = secrets.token_urlsafe(32)
    with psycopg.connect(owner) as con:
        con.execute("INSERT INTO ops.caller (name, key_hash, per_day) VALUES (%s, %s, %s) "
                    "ON CONFLICT (name) DO UPDATE SET key_hash = excluded.key_hash, per_day = excluded.per_day", (name, key_hash(key), per_day))
    return key


def remove_key(owner: str, name: str) -> bool:
    with psycopg.connect(owner) as con:
        return con.execute("DELETE FROM ops.caller WHERE name = %s", (name,)).rowcount == 1


class Queue:
    def __init__(self, address: str | None = None, connections: int = 5):
        address = address or os.environ.get("CLAIMS_QUEUE_URL")
        if not address:
            raise SystemExit("Set CLAIMS_QUEUE_URL to the address of the queue first.")
        self.pool = ConnectionPool(address, min_size=1, max_size=connections, timeout=15, check=ConnectionPool.check_connection, open=True,
                                   kwargs={"options": "-c statement_timeout=10000"})

    def close(self):
        self.pool.close()

    # ---------- for the API ----------

    def caller(self, key: str) -> str | None:
        with self.pool.connection() as con:
            found = con.execute("SELECT name FROM ops.caller WHERE key_hash = %s", (key_hash(key),)).fetchone()
        return found[0] if found else None

    def add(self, caller: str, question: str, reply_to: int | None = None) -> int:
        with self.pool.connection() as con:
            # One at a time for each caller. Otherwise questions sent together could all pass the day's limit.
            con.execute("SELECT pg_advisory_xact_lock(hashtextextended('claims-queue ' || %s, 0))", (caller,))
            limit, used = con.execute("SELECT (SELECT per_day FROM ops.caller WHERE name = %s), "
                                      "(SELECT count(*) FROM ops.queue WHERE caller = %s AND at > now() - interval '1 day')", (caller, caller)).fetchone()
            if used >= (limit or 0):
                raise TooMany(f"This key may ask {limit or 0} questions in 24 hours, and they are used up.")
            if reply_to is not None and not con.execute("SELECT 1 FROM ops.queue WHERE id = %s AND caller = %s AND status = 'done'", (reply_to, caller)).fetchone():
                raise NoSuchQuestion
            return con.execute("INSERT INTO ops.queue (caller, question, reply_to) VALUES (%s, %s, %s) RETURNING id",
                               (caller, question, reply_to)).fetchone()[0]

    def get(self, caller: str, id: int) -> dict | None:
        """One question of this caller. Someone else's looks the same as one that does not exist."""
        with self.pool.connection() as con:
            found = con.execute("SELECT status, question, answer FROM ops.queue WHERE id = %s AND caller = %s", (id, caller)).fetchone()
        return dict(zip(("status", "question", "answer"), found)) if found else None

    # ---------- for the workers ----------

    def take(self) -> Job | None:
        """The next question. Callers with the fewest questions being worked on go first, so a long list does not hold up everyone else.
        A question that is being answered for someone right now waits, and then gets the same answer without asking the model again."""
        with self.pool.connection() as con:
            # One worker chooses at a time, for a few milliseconds. Otherwise two could take the same words from two rows at the same moment.
            con.execute("SELECT pg_advisory_xact_lock(hashtextextended('claims-queue take', 0))")
            self._give_back_abandoned(con)
            found = con.execute("""
                UPDATE ops.queue SET status = 'working', taken_at = now(), tries = tries + 1
                WHERE id = (SELECT q.id FROM ops.queue q
                            LEFT JOIN (SELECT caller, count(*) AS n FROM ops.queue WHERE status = 'working' GROUP BY caller) busy ON busy.caller = q.caller
                            WHERE q.status = 'waiting' AND q.ready_at <= now()
                              AND (q.reply_to IS NOT NULL OR NOT EXISTS (SELECT 1 FROM ops.queue w WHERE w.status = 'working' AND w.reply_to IS NULL
                                                                           AND lower(w.question) = lower(q.question)))
                            ORDER BY coalesce(busy.n, 0), q.id LIMIT 1 FOR UPDATE OF q SKIP LOCKED)
                RETURNING id, caller, question, tries, reply_to""").fetchone()
            if not found:
                return None
            earlier = con.execute("SELECT answer FROM ops.queue WHERE id = %s", (found[4],)).fetchone()[0] if found[4] else None
        return Job(*found[:4], earlier)

    @staticmethod
    def _give_back_abandoned(con):
        con.execute("""UPDATE ops.queue SET status = CASE WHEN tries >= %(most)s THEN 'failed' ELSE 'waiting' END,
                         answer = CASE WHEN tries >= %(most)s THEN %(gave_up)s::jsonb END, done_at = CASE WHEN tries >= %(most)s THEN now() END
                       WHERE id IN (SELECT id FROM ops.queue WHERE status = 'working' AND taken_at < now() - make_interval(secs => %(silent)s)
                                    FOR UPDATE SKIP LOCKED)""", {"most": MOST_TRIES, "gave_up": json.dumps(GAVE_UP), "silent": SILENT})

    def still_working(self, job: Job):
        self._change(job, "taken_at = now()")

    def finish(self, job: Job, answer: dict, status: str = "done") -> bool:
        """False: another worker has taken over, and its answer counts."""
        text = json.dumps(answer, default=str).replace("\\u0000", "")
        return self._change(job, "status = %s, answer = %s::jsonb, done_at = now()", status, text)

    def put_back(self, job: Job, seconds: float) -> bool:
        return self._change(job, "status = 'waiting', ready_at = now() + make_interval(secs => %s)", seconds)

    def _change(self, job: Job, what: str, *values) -> bool:
        with self.pool.connection() as con:
            return con.execute(f"UPDATE ops.queue SET {what} WHERE id = %s AND status = 'working' AND tries = %s", (*values, job.id, job.tries)).rowcount == 1

    # ---------- for the health check ----------

    def counts(self) -> dict[str, int]:
        with self.pool.connection() as con:
            return dict(con.execute("SELECT status, count(*) FROM ops.queue WHERE status IN ('waiting', 'working') GROUP BY status").fetchall())

    def stuck(self, minutes: int = 10) -> bool:
        """Questions are waiting and no worker has taken one, or shown a sign of life, for this long."""
        with self.pool.connection() as con:
            return con.execute("""SELECT EXISTS (SELECT 1 FROM ops.queue WHERE status = 'waiting' AND ready_at < now() - make_interval(mins => %(m)s))
                                  AND NOT EXISTS (SELECT 1 FROM ops.queue WHERE taken_at > now() - make_interval(mins => %(m)s))""", {"m": minutes}).fetchone()[0]
