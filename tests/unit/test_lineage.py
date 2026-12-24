"""The claims and members behind a value, against counts written by hand."""

import pytest

from claims.lineage import CannotTrace, claims_behind
from claims.safety.database import Database

M, P, D = "mart.fact_medical_claim", "mart.fact_pharmacy_claim", "mart.dim_member"
STAY = "service_year = 2021 AND claim_type = 'Institutional-IP'"
STAYS = f"SELECT count(*), count(DISTINCT member_id) FROM {M} WHERE {STAY}"


@pytest.fixture(scope="module")
def db():
    return Database()


@pytest.mark.parametrize("sql,want", [
    (f"SELECT avg(f.length_of_stay) AS value FROM {M} f WHERE {STAY}", STAYS),
    # through a list of different members: the claims that put them on the list
    (f"WITH s AS (SELECT DISTINCT f.member_id FROM {M} f WHERE {STAY}) "
     f"SELECT avg(m.age) AS value FROM s JOIN {D} m ON m.member_id = s.member_id", STAYS),
    # a filter in a later step also applies to the claims of an earlier step
    (f"WITH c AS (SELECT f.claim_id, f.member_id, f.service_units FROM {M} f), t AS (SELECT m.member_id FROM {D} m WHERE m.state = 'TX') "
     "SELECT sum(c.service_units) AS value FROM c JOIN t ON t.member_id = c.member_id",
     f"SELECT count(*), count(DISTINCT member_id) FROM {M} JOIN {D} USING (member_id) WHERE state = 'TX'"),
    # a rate counts its bottom number, whether it is worked out in one step or two
    (f"WITH t AS (SELECT count(*) AS n, sum(f.er_flag) AS e FROM {M} f WHERE f.service_year = 2022) SELECT 100.0 * t.e / t.n AS value FROM t",
     f"SELECT count(*), count(DISTINCT member_id) FROM {M} WHERE service_year = 2022"),
    (f"WITH a AS (SELECT count(*) AS n FROM {M} f WHERE f.er_flag = 1), b AS (SELECT count(*) AS n FROM {M} f) "
     "SELECT 100.0 * a.n / b.n AS value FROM a CROSS JOIN b", f"SELECT count(*), count(DISTINCT member_id) FROM {M}"),
    # members only, so there are no claims to count
    (f"SELECT count(*) AS value FROM {D} m WHERE m.state = 'TX'", f"SELECT NULL, count(*) FROM {D} WHERE state = 'TX'"),
    # both kinds of claim
    (f"WITH a AS (SELECT sum(f.paid_amount) AS d FROM {M} f), b AS (SELECT sum(p.plan_paid) AS d FROM {P} p) "
     "SELECT a.d + b.d AS value FROM a CROSS JOIN b",
     f"SELECT (SELECT count(*) FROM {M}) + (SELECT count(*) FROM {P}), (SELECT count(*) FROM {D})"),
    (f"SELECT avg(f.service_units) AS value FROM {M} f WHERE f.service_year = 1999", "SELECT 0, 0"),
])
def test_single_results(db, sql, want):
    assert claims_behind(sql, [], db) == {(): db.run(want).rows[0]}



@pytest.mark.parametrize("sql", [
    f"SELECT m.state AS state, sum(f.paid_amount) AS value FROM {M} f JOIN {D} m ON m.member_id = f.member_id GROUP BY m.state",
    f"WITH c AS (SELECT f.member_id, sum(f.paid_amount) AS d FROM {M} f GROUP BY f.member_id) "
    f"SELECT m.state AS state, sum(c.d) AS value FROM c JOIN {D} m ON m.member_id = c.member_id GROUP BY 1 ORDER BY 2 DESC",
    # a share of the total: the total is not behind each state
    f"WITH t AS (SELECT sum(f.paid_amount) AS d FROM {M} f), s AS (SELECT m.state, sum(f.paid_amount) AS d FROM {M} f "
    f"JOIN {D} m ON m.member_id = f.member_id GROUP BY m.state) SELECT s.state, 100.0 * s.d / t.d AS value FROM s CROSS JOIN t",
    f"SELECT m.state AS state, rank() OVER (ORDER BY sum(f.paid_amount)) AS value FROM {M} f JOIN {D} m ON m.member_id = f.member_id GROUP BY m.state",
])
def test_grouped_results(db, sql):
    want = db.run(f"SELECT state, count(*), count(DISTINCT member_id) FROM {M} JOIN {D} USING (member_id) GROUP BY 1").rows
    assert claims_behind(sql, ["state"], db) == {(s,): (c, n) for s, c, n in want}


@pytest.mark.parametrize("sql", [
    f"SELECT count(*) AS value FROM {M} f UNION SELECT count(*) AS value FROM {P} p",
    f"SELECT (SELECT count(*) FROM {M}) AS value", f"SELECT count(*) AS value FROM (SELECT * FROM {M}) x",
    f"WITH c(a) AS (SELECT f.member_id FROM {M} f) SELECT count(*) AS value FROM c",
    f"WITH c AS (SELECT DISTINCT * FROM {M}) SELECT count(*) AS value FROM c",
])
def test_what_cannot_be_traced_is_refused_not_guessed(db, sql):
    with pytest.raises(CannotTrace):
        claims_behind(sql, [], db)
