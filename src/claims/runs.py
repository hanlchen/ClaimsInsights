"""The record of every question: a file, or the table ops.run in PostgreSQL when CLAIMS_LOG_URL is set.

The login in CLAIMS_LOG_URL can add and read rows. It cannot change or delete them, and it cannot see the claims data."""

import json
import logging
import os
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import psycopg

from claims.metrics import ROOT

RUN_LOG = ROOT / "logs" / "runs.jsonl"
LOGGER = "claims_logger"
SETUP = ("CREATE SCHEMA IF NOT EXISTS ops",
         """CREATE TABLE IF NOT EXISTS ops.run (id text PRIMARY KEY, at timestamptz NOT NULL, who text NOT NULL, status text NOT NULL,
            seconds real NOT NULL, dollars real NOT NULL, question text NOT NULL, row jsonb NOT NULL)""",
         "CREATE INDEX IF NOT EXISTS run_at ON ops.run (at)",
         "CREATE TABLE IF NOT EXISTS ops.report (run_id text NOT NULL, at timestamptz NOT NULL, who text NOT NULL, note text NOT NULL)",
         f"GRANT USAGE ON SCHEMA ops TO {LOGGER}", f"GRANT SELECT, INSERT ON ops.run, ops.report TO {LOGGER}")


def now() -> datetime:
    return datetime.now(timezone.utc)


class Runs:
    def __init__(self, file: Path = RUN_LOG):
        self.file, self.reports = Path(file), Path(file).with_name("reports.jsonl")
        self.address = os.environ.get("CLAIMS_LOG_URL") if self.file == RUN_LOG else None

    def _connect(self):
        return psycopg.connect(self.address, autocommit=True, connect_timeout=5, options="-c statement_timeout=10000")

    @staticmethod
    def _append(path: Path, row: dict):
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a") as f:
            f.write(json.dumps(row, default=str) + "\n")

    def add(self, row: dict, who: str = "") -> str:
        """Keep one question. A log that cannot be reached must not cost the user the answer, so the file is the fallback."""
        row = {"id": uuid.uuid4().hex, "at": now().isoformat(timespec="seconds"), "who": who, **row}
        if self.address:
            try:
                text = json.dumps(row, default=str, allow_nan=False).replace("\\u0000", "")
                with self._connect() as con:
                    con.execute("INSERT INTO ops.run VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                                (row["id"], row["at"], who, row["status"], row["seconds"], row["dollars"], row["question"].replace("\0", ""), text))
                return row["id"]
            except (psycopg.Error, ValueError):
                logging.exception("The run log could not be reached, so this question is in the file")
        self._append(self.file, row)
        return row["id"]

    def report(self, run_id: str, note: str, who: str = ""):
        """Someone says an answer looks wrong."""
        row = {"run_id": run_id, "at": now().isoformat(timespec="seconds"), "who": who, "note": note[:1000].replace("\0", "")}
        if self.address:
            try:
                with self._connect() as con:
                    con.execute("INSERT INTO ops.report VALUES (%(run_id)s, %(at)s, %(who)s, %(note)s)", row)
                return
            except psycopg.Error:
                logging.exception("The run log could not be reached, so this report is in the file")
        self._append(self.reports, row)

    def since(self, days: float) -> tuple[list[dict], list[dict]]:
        """The questions people asked on the page, and what they reported, oldest first. Test runs have no "who" and are left out."""
        start = now() - timedelta(days=days)
        if self.address:
            with self._connect() as con:
                rows = [r[0] for r in con.execute("SELECT row FROM ops.run WHERE at >= %s AND who <> '' ORDER BY at", (start,)).fetchall()]
                found = con.execute("SELECT run_id, at, who, note FROM ops.report WHERE at >= %s ORDER BY at", (start,)).fetchall()
            return rows, [dict(zip(("run_id", "at", "who", "note"), (r[0], r[1].isoformat(timespec="seconds"), *r[2:]))) for r in found]
        return ([r for r in self._recent(self.file, start) if r.get("who")], self._recent(self.reports, start))

    def today(self) -> int:
        """How many questions were asked on the page in the last 24 hours. Programs that use the API have their own limits."""
        if self.address:
            with self._connect() as con:
                return con.execute("SELECT count(*) FROM ops.run WHERE at >= %s AND who <> '' AND who NOT LIKE 'api:%%'", (now() - timedelta(days=1),)).fetchone()[0]
        return sum(not r["who"].startswith("api:") for r in self.since(1)[0])

    @staticmethod
    def _recent(path: Path, start: datetime) -> list[dict]:
        if not path.exists():
            return []
        with open(path) as f:
            return [r for r in map(json.loads, f) if datetime.fromisoformat(r["at"]) >= start]
