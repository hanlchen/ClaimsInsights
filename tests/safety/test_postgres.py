"""The translation to PostgreSQL, and what its reader login can do. The second part needs CLAIMS_DATABASE_URL."""

import os

import psycopg
import pytest

from claims.safety.database import DATABASE, Database, QueryFailed
from claims.safety.postgres import to_postgres

ADDRESS = os.environ.get("CLAIMS_DATABASE_URL")
needs_postgres = pytest.mark.skipif(not ADDRESS, reason="CLAIMS_DATABASE_URL is not set")


def test_functions_inside_functions_are_translated():
    said = to_postgres("SELECT dayname(date_trunc('month', d)), any_value(year(d)), round(avg(x), 1), quantile_cont(x, 0.9 ORDER BY x) FROM mart.t")
    assert "TO_CHAR(CAST(DATE_TRUNC" in said and "MIN(CAST(EXTRACT(YEAR" in said and "AS DECIMAL), 1)" in said
    assert said.count("ORDER BY") == 1


def test_whole_numbers_divide_with_a_fraction():
    assert "DOUBLE PRECISION" in to_postgres("SELECT count(*) / count(DISTINCT member_id) FROM mart.t")


@needs_postgres
@pytest.mark.parametrize("sql", [
    "DELETE FROM mart.dim_member", "UPDATE mart.dim_member SET age = 1", "CREATE TABLE mart.x (a int)", "CREATE TABLE public.x (a int)",
    "CREATE TEMP TABLE x (a int)", "DROP TABLE mart.dim_member", "COPY mart.dim_member TO PROGRAM 'cat'", "SELECT pg_read_file('/etc/passwd')",
    "SELECT * FROM mart_before.dim_member", "SELECT rolpassword FROM pg_authid", "SET ROLE claims_owner"])
def test_the_reader_can_only_read_even_with_read_only_switched_off(sql):
    with psycopg.connect(ADDRESS, autocommit=True) as con:
        con.execute("SET default_transaction_read_only = off")
        with pytest.raises(psycopg.Error):
            con.execute(sql)


@needs_postgres
def test_both_databases_give_the_same_totals():
    for sql in ("SELECT state, sum(paid_amount), avg(length_of_stay), count(DISTINCT m.member_id) FROM mart.fact_medical_claim f JOIN mart.dim_member m "
                "ON m.member_id = f.member_id GROUP BY state ORDER BY state", "SELECT fill_year, sum(plan_paid) FROM mart.fact_pharmacy_claim GROUP BY 1 ORDER BY 1"):
        for a, b in zip(Database(DATABASE).run(sql).rows, Database().run(sql).rows, strict=True):
            assert a[0] == b[0] and [float(x) for x in a[1:]] == pytest.approx([float(x) for x in b[1:]])


@needs_postgres
def test_a_slow_query_is_stopped():
    with pytest.raises(QueryFailed, match="stopped after 0.2 seconds"):
        Database().run("SELECT count(*) FROM mart.fact_medical_claim a, mart.fact_medical_claim b, mart.fact_medical_claim c", timeout=0.2)


@needs_postgres
def test_text_sorts_as_in_the_local_file_whatever_the_language_of_the_server():
    with psycopg.connect(ADDRESS) as con:
        rows = con.execute("SELECT a.attrelid::regclass::text, attname, collname FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid JOIN pg_collation l "
                           "ON l.oid = attcollation WHERE relnamespace = 'mart'::regnamespace AND relkind = 'r' AND relname <> 'about'").fetchall()
    assert rows and {r[2] for r in rows} == {"C"}
