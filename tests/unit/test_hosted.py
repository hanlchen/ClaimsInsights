"""The parts of scripts/hosted.py that can be tested without a server."""

import sys

import pytest

from claims.ledger import Ledger, LedgerError
from claims.metrics import ROOT

sys.path.insert(0, str(ROOT / "scripts"))
from hosted import spent_there  # noqa: E402


def test_the_servers_spending_counts_once(tmp_path):
    server, mac = Ledger(15, 15, tmp_path / "server.jsonl"), Ledger(15, 15, tmp_path / "mac.jsonl")
    Ledger.start(server.path, 12.5), Ledger.start(mac.path, 12.5)
    server.settle(server.reserve(0.2), 0.05), server.reserve(0.1)  # one finished call, one that never reported back
    import json
    used = spent_there([json.loads(x) for x in server.path.read_text().splitlines()])
    assert used == pytest.approx(0.15)
    mac.add_from_elsewhere("db-1", used), mac.add_from_elsewhere("db-1", used)
    assert mac.spent() == pytest.approx(12.65)
    mac.add_from_elsewhere("db-2", 0.10)
    assert mac.spent() == pytest.approx(12.75)


def test_a_damaged_record_takes_nothing(tmp_path):
    (tmp_path / "x.jsonl").write_text("oops")
    with pytest.raises(LedgerError):
        Ledger(15, 15, tmp_path / "x.jsonl").add_from_elsewhere("db-1", 1)
