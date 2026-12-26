"""Record model spending on disk and refuse any call that could pass a limit.

Bedrock has no prepaid limit, so this file is what enforces the $10 cap. It fails closed: if the record is
missing or damaged, no call is made. Before a call its highest possible cost is written down. Afterwards the
real cost replaces it. If the program dies in between, the full amount keeps counting.
"""

import fcntl
import json
import sys
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from claims.metrics import ROOT

LEDGER_FILE = ROOT / "logs" / "spend.jsonl"


class LedgerError(Exception):
    """The spending record cannot be trusted, so nothing may be spent."""


class OverBudget(Exception):
    pass


class Ledger:
    def __init__(self, cap: float, approved_up_to: float, path: Path = LEDGER_FILE):
        self.path, self.limit = Path(path), min(cap, approved_up_to)
        self.cap = cap

    @staticmethod
    def start(path: Path, already_spent: float):
        """Create the record once. Refuses to replace an existing one."""
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "x") as f:
            f.write(json.dumps({"type": "opening", "id": "opening", "dollars": already_spent}) + "\n")

    @contextmanager
    def _locked(self):
        try:
            f = open(self.path, "r+")
        except FileNotFoundError:
            raise LedgerError(f"{self.path} is missing. No model calls until it is restored.") from None
        with f:
            fcntl.flock(f, fcntl.LOCK_EX)
            yield f

    @staticmethod
    def _total(f) -> float:
        amounts: dict[str, float] = {}
        try:
            for line in f:
                row = json.loads(line)
                dollars = float(row["dollars"])
                if not 0 <= dollars < 1000:
                    raise ValueError("amount out of range")
                amounts[row["id"]] = dollars  # a "settled" row replaces its "reserved" row
        except (ValueError, KeyError, TypeError) as e:
            raise LedgerError(f"The spending record is damaged ({e}). No model calls until it is fixed.") from None
        if "opening" not in amounts:
            raise LedgerError("The spending record has no opening line. No model calls until it is fixed.")
        return sum(amounts.values())

    @staticmethod
    def _append(f, **row):
        f.seek(0, 2)
        f.write(json.dumps({"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), **row}) + "\n")
        f.flush()

    def spent(self) -> float:
        with self._locked() as f:
            return self._total(f)

    def check_room_for(self, dollars: float):
        spent = self.spent()
        if spent + dollars > self.limit:
            raise OverBudget(
                f"Spent ${spent:.2f}. This could cost up to ${dollars:.2f} more, which passes the approved "
                f"${self.limit:.2f} (hard cap ${self.cap:.2f}). Ask Han before raising it."
            )

    def reserve(self, dollars: float, **details) -> str:
        with self._locked() as f:
            spent = self._total(f)
            if spent + dollars > self.limit:
                raise OverBudget(
                    f"Spent ${spent:.2f}. The next call could pass the approved ${self.limit:.2f} "
                    f"(hard cap ${self.cap:.2f}). Ask Han before raising it."
                )
            call_id = uuid.uuid4().hex
            self._append(f, type="reserved", id=call_id, dollars=dollars, **details)
            return call_id

    def add_from_elsewhere(self, source: str, dollars: float):
        """Count what another copy of the app spent. The same source again replaces the amount, so nothing counts twice."""
        with self._locked() as f:
            self._total(f)
            self._append(f, type="settled", id=f"hosted-{source}", dollars=dollars)

    def settle(self, call_id: str, dollars: float, **details):
        with self._locked() as f:
            self._append(f, type="settled", id=call_id, dollars=dollars, **details)


if __name__ == "__main__":  # python -m claims.ledger start <dollars already spent>
    if len(sys.argv) == 3 and sys.argv[1] == "start":
        Ledger.start(LEDGER_FILE, float(sys.argv[2]))
        print(f"Started {LEDGER_FILE}")
    else:
        sys.exit("usage: python -m claims.ledger start <dollars already spent>")
