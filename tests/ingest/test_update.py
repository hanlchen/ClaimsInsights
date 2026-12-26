"""New data: every change that matters is found, and nothing is replaced unless all checks pass. Uses copies, never the real files."""

import shutil

import duckdb
import pytest
import yaml

from claims import data_catalog, update
from claims.ingest import build as B
from claims.safety.database import DATABASE

pytestmark = pytest.mark.skipif(not (update.RAW / "members.csv").exists(), reason="the source files are not here")


@pytest.fixture
def new(tmp_path):
    folder = tmp_path / "new"
    shutil.copytree(update.RAW, folder)
    return folder


def change(folder, name, query):
    """Rewrite one file with the result of a query on it, where t is the file."""
    path, out = folder / f"{name}.csv", folder / f"{name}.out"
    with duckdb.connect() as con:
        con.execute("CREATE TABLE t AS SELECT * FROM read_csv(?, header=true, all_varchar=true, nullstr='', delim=',', quote='\"')", [str(path)])
        con.execute(f"COPY ({query}) TO '{out}' (HEADER, DELIMITER ',')")
    out.replace(path)


def found(folder):
    return [(f.level, f.text) for f in update.compare(update.RAW, folder)]


def test_the_same_files_have_no_findings(new):
    assert found(new) == []


@pytest.mark.parametrize("name,query,level,words", [
    ("medical_claims", "SELECT * RENAME (paid_amount AS amount_paid) FROM t", "STOP", ["paid_amount is gone", "renamed to", "amount_paid", "metric"]),
    ("medical_claims", "SELECT * EXCLUDE (paid_amount) FROM t", "STOP", ["paid_amount is gone", "metric"]),
    ("members", "SELECT *, 'x' AS loyalty_tier FROM t", "CHECK", ["New column loyalty_tier", "cannot see it"]),
    ("medical_claims", "SELECT * REPLACE (CASE WHEN rowid = 5 THEN 'n/a' ELSE paid_amount END AS paid_amount) FROM t", "STOP", ["1 values are not a valid", "'n/a'"]),
    ("medical_claims", "SELECT * REPLACE (CASE WHEN rowid = 5 THEN 'Voided' ELSE claim_status END AS claim_status) FROM t", "STOP", ["Voided", "decide"]),
    ("members", "SELECT * REPLACE (CASE WHEN rowid = 5 THEN 'ZZ' ELSE state END AS state) FROM t", "CHECK", ["new values: ZZ"]),
    ("medical_claims", "SELECT * REPLACE (CASE WHEN rowid = 5 THEN '2024-02-01' ELSE service_date_from END AS service_date_from) FROM t", "STOP", ["2024"]),
    ("medical_claims", "SELECT * FROM t LIMIT 5000", "CHECK", ["5,000 rows", "complete"]),
    ("members", "SELECT * REPLACE (CASE WHEN rowid % 3 = 0 THEN NULL ELSE state END AS state) FROM t", "CHECK", ["state is blank on 3"]),
], ids=["renamed", "removed", "added", "wrong type", "new claim status", "new state", "new year", "fewer rows", "more blanks"])
def test_a_change_is_found(new, name, query, level, words):
    change(new, name, query)
    assert any(at == level and all(w in text for w in words) for at, text in found(new)), found(new)


def test_a_missing_file_stops_it(new):
    (new / "providers.csv").unlink()
    assert ("STOP", "The file is missing.") in found(new)


@pytest.fixture
def copy(tmp_path, monkeypatch):
    """A copy of the project's data for take_into_use to work on."""
    home = tmp_path / "home"
    (home / "docs").mkdir(parents=True)
    shutil.copytree(update.ROOT / "config", home / "config")
    shutil.copytree(update.RAW, home / "raw")
    shutil.copy2(DATABASE, home / "claims.duckdb")
    for name, value in {"ROOT": home, "RAW": home / "raw", "DATABASE": home / "claims.duckdb", "PINS": home / "config" / "sources.yml"}.items():
        monkeypatch.setattr(update, name, value)
    monkeypatch.setattr(data_catalog, "FILE", home / "config" / "catalog.yml")
    return home


def everything(home):
    return {p.relative_to(home): B.sha256(p) for p in home.rglob("*") if p.is_file()}


def test_good_data_is_taken_into_use_with_its_catalog(new, copy):
    change(new, "members", "SELECT * REPLACE (CASE WHEN rowid = 5 THEN 'ZZ' ELSE state END AS state) FROM t")
    assert update.take_into_use(new) == []
    catalog = yaml.safe_load((copy / "config" / "catalog.yml").read_text())
    assert "ZZ" in catalog["dim_member"]["columns"]["state"]["values"]
    assert yaml.safe_load((copy / "config" / "sources.yml").read_text())["members"]["sha256"] == B.sha256(new / "members.csv")
    assert B.sha256(copy / "claims.before.duckdb") == B.sha256(DATABASE)  # the way back


def test_data_that_makes_a_column_meaning_false_changes_nothing(new, copy):
    change(new, "members", "SELECT * FROM t LIMIT 400")  # the meaning says 500 members
    before = everything(copy)
    assert update.take_into_use(new)
    assert everything(copy) == before
