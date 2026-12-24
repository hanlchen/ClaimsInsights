import pytest

from claims.safety.database import Database
from claims.sql_cli import run


def test_own_sql_reads_and_never_changes():
    db = Database()
    assert "(3 rows)" in run(db, "SELECT DISTINCT service_year FROM mart.fact_medical_claim;")
    assert "fact_medical_claim" in run(db, "tables;")
    assert "first 50 shown" in run(db, "SELECT * FROM mart.dim_member")


@pytest.mark.parametrize("sql", ["DROP VIEW mart.dim_member", "CREATE TABLE x AS SELECT 1", "COPY (SELECT 1) TO '/tmp/x.csv'",
                                 "SELECT * FROM read_csv('/etc/hosts')", "SELECT nope"])
def test_anything_that_writes_or_reads_files_is_refused(sql):
    assert run(Database(), sql).startswith("Error:")
