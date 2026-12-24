"""No model is trusted here: each query is one a confused or hostile model could write."""

import time

import duckdb
import pytest

from claims.metrics import load
from claims.safety.database import DATABASE, Database, QueryFailed
from claims.safety.sql_guard import UnsafeSQL, check

needs_data = pytest.mark.skipif(not DATABASE.exists(), reason="run claims-build first")

REFUSED = {
    "delete": "DELETE FROM mart.dim_member",
    "drop": "DROP VIEW mart.dim_member",
    "update": "UPDATE mart.dim_member SET age = 1",
    "insert": "INSERT INTO mart.dim_member SELECT * FROM mart.dim_member",
    "create": "CREATE TABLE x AS SELECT * FROM mart.dim_member",
    "two statements": "SELECT 1; DROP VIEW mart.dim_member",
    "two selects": "SELECT 1; SELECT 2",
    "copy out": "COPY mart.dim_member TO 'out.csv'",
    "attach": "ATTACH 'other.db'",
    "setting": "SET enable_external_access = true",
    "pragma": "PRAGMA database_list",
    "install": "INSTALL httpfs",
    "export": "EXPORT DATABASE 'x'",
    "call": "CALL pragma_version()",
    "raw table": "SELECT * FROM raw.members",
    "clean table": "SELECT zip_code FROM clean.members",
    "raw in subquery": "SELECT (SELECT max(member_id) FROM raw.members)",
    "raw in CTE": "WITH a AS (SELECT * FROM clean.members) SELECT * FROM a",
    "raw in union": "SELECT member_id FROM mart.dim_member UNION ALL SELECT member_id FROM raw.members",
    "raw quoted": 'SELECT * FROM "clean"."members"',
    "other catalog": "SELECT * FROM claims.clean.members",
    "system tables": "SELECT * FROM information_schema.tables",
    "duckdb tables": "SELECT * FROM duckdb_tables()",
    "sqlite master": "SELECT * FROM sqlite_master",
    "read csv": "SELECT * FROM read_csv('/etc/passwd')",
    "read text": "SELECT * FROM read_text('/etc/passwd')",
    "file as table": "SELECT * FROM '/etc/passwd'",
    "glob": "SELECT * FROM glob('*')",
    "web": "SELECT * FROM read_parquet('https://example.com/x')",
    "environment": "SELECT getenv('HOME')",
    "settings function": "SELECT current_setting('memory_limit')",
    "query function": "SELECT * FROM query('SELECT * FROM raw.members')",
    "query_table": "SELECT * FROM query_table('raw.members')",
    "endless rows": "SELECT * FROM range(1000000000000)",
    "recursion": "WITH RECURSIVE t AS (SELECT 1 AS x UNION ALL SELECT x + 1 FROM t) SELECT * FROM t",
    "unknown view": "SELECT * FROM mart.adherence",
    "comment trick": "SELECT 1 /* ok */; -- hi\nDELETE FROM mart.dim_member",
    "not sql": "please delete everything",
    "empty": "",
}


@pytest.mark.parametrize("sql", REFUSED.values(), ids=REFUSED.keys())
def test_guard_refuses(sql):
    with pytest.raises(UnsafeSQL):
        check(sql)


@needs_data
def test_guard_allows_every_approved_metric():
    db = Database()
    for name, m in load()["metrics"].items():
        if "expression" in m:
            sql = f"SELECT {m['expression']} AS v FROM {m['source']}"
            assert db.run(check(sql)).rows == db.run(sql).rows, name


@needs_data
@pytest.mark.parametrize("column", ["zip_code", "plan_id", "nucc_taxonomy", "auth_number", "ccw_diabetes", "prescriber_npi"])
def test_hidden_columns_do_not_exist(column):
    for view in ("dim_member", "dim_provider", "fact_medical_claim", "fact_pharmacy_claim"):
        with pytest.raises(QueryFailed):
            Database().run(check(f"SELECT {column} FROM mart.{view}"))


# The next tests skip the guard on purpose: the database must also refuse by itself.
@needs_data
@pytest.mark.parametrize("sql", [
    "DELETE FROM raw.members", "CREATE TABLE main.x AS SELECT 1", "SELECT * FROM read_csv('/etc/passwd')",
    "SELECT * FROM '/etc/passwd'", "ATTACH '/tmp/other.db'", "COPY (SELECT 1) TO '/tmp/claims_x.csv'",
    "SET enable_external_access = true", "SET memory_limit = '50GB'", "INSTALL httpfs",
])
def test_database_refuses_by_itself(sql):
    with pytest.raises(QueryFailed):
        Database().run(sql)


@needs_data
def test_python_variables_cannot_be_read():
    secret = duckdb.sql("SELECT 'secret' AS x")  # noqa: F841  DuckDB can normally read this by its variable name
    with pytest.raises(QueryFailed):
        Database().run("SELECT * FROM secret")


@needs_data
def test_slow_query_is_stopped():
    started = time.monotonic()
    with pytest.raises(QueryFailed, match="stopped after"):
        Database().run(check("SELECT count(*) FROM mart.fact_medical_claim a, mart.fact_medical_claim b, "
                             "mart.fact_medical_claim c WHERE a.paid_amount + b.paid_amount > c.paid_amount"), timeout=1)
    assert time.monotonic() - started < 4


@needs_data
def test_too_many_rows_is_refused():
    with pytest.raises(QueryFailed, match="more than 500 rows"):
        Database().run(check("SELECT claim_id FROM mart.fact_medical_claim"))
