"""The saved catalog matches the data, every column has a meaning, and every fact in a meaning is true."""

import re

import pytest
import yaml

from claims import data_catalog
from claims.plan import COLUMNS_FILE
from claims.safety.database import Database

GUIDE = yaml.safe_load(COLUMNS_FILE.read_text())
CHECKS = [(v, c) for v, checks in GUIDE["checks"].items() for c in checks]
FACT = re.compile(r"\d|\b(always|every|exactly|same as|never below|only on|empty|all under|one value|one row)\b", re.I)


@pytest.fixture(scope="module")
def db():
    return Database()


def test_saved_catalog_matches_the_data(db):
    assert data_catalog.load() == data_catalog.generate(db), "Run: uv run claims-catalog"


def test_every_column_has_a_meaning():
    for view, v in data_catalog.load().items():
        assert set(GUIDE[view]["columns"]) == set(v["columns"]), view
        assert all(len(m.strip()) > 5 for m in GUIDE[view]["columns"].values())


@pytest.mark.parametrize("view,check", CHECKS, ids=[f"{v}.{c['column']}: {c['says'][:40]}" for v, c in CHECKS])
def test_facts_in_meanings_are_true(db, view, check):
    text = GUIDE[view]["about"] if check["column"] == "about" else GUIDE[view]["columns"][check["column"]]
    assert check["says"] in text, "The meaning no longer says this"
    assert db.run(f"SELECT {check['sql']} FROM mart.{view}").rows[0][0] is True


def test_every_fact_has_a_check():
    missing = []
    for view in data_catalog.load():
        for column, text in {"about": GUIDE[view]["about"], **GUIDE[view]["columns"]}.items():
            for words in [c["says"] for v, c in CHECKS if v == view and c["column"] == column] + GUIDE["not_facts"]:
                text = text.replace(words, " ")
            text = re.sub(r"\b\w*_\w*\b", " ", text)  # column names
            if FACT.search(text):
                missing.append((view, column, FACT.search(text).group(0), text.strip()[:90]))
    assert not missing, missing
