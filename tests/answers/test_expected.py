"""The locked answers must match both the hand-readable SQL and a separate calculation in plain Python."""

import csv
import hashlib
import math
from collections import defaultdict
from decimal import Decimal

import duckdb
import pytest
import yaml

from claims.ingest.build import ROOT, build

RAW = ROOT / "data" / "raw"
HERE = ROOT / "tests" / "answers"
pytestmark = pytest.mark.skipif(not (RAW / "members.csv").exists(), reason="run claims-build first")
E = yaml.safe_load((HERE / "expected.yml").read_text())
TENTH_OF_CENT = 0.0051


@pytest.fixture(scope="module")
def sql(tmp_path_factory):
    db = tmp_path_factory.mktemp("db") / "claims.duckdb"
    build(RAW, db)
    with duckdb.connect(str(db), read_only=True) as con:
        def run(q):
            cur = con.execute((HERE / f"{q}.sql").read_text())
            names = [d[0] for d in cur.description]
            return [dict(zip(names, r)) for r in cur.fetchall()]
        yield run


def read(name):
    with open(RAW / f"{name}.csv", newline="") as f:
        return list(csv.DictReader(f))


@pytest.fixture(scope="module")
def data():
    members = {r["member_id"]: r for r in read("members")}
    medical = read("medical_claims")
    for r in medical:
        r["year"], r["payer"] = int(r["service_date_from"][:4]), members[r["member_id"]]["payer_type"]
        r["paid"] = Decimal(r["paid_amount"])
    return members, medical, [r for r in medical if r["claim_status"] != "Pended"]


def close(a, b):
    assert float(a) == pytest.approx(float(b), abs=TENTH_OF_CENT)


def rates(claims, key):
    n, d = defaultdict(int), defaultdict(int)
    for r in claims:
        n[key(r)] += 1
        d[key(r)] += r["claim_status"] == "Denied"
    return {k: (d[k], n[k], 100 * d[k] / n[k]) for k in n}


def p_value(groups):
    """Chi-square test that all groups share one rate. groups: (hits, total)."""
    rate = sum(h for h, _ in groups) / sum(n for _, n in groups)
    x = sum((h - n * rate) ** 2 / (n * rate * (1 - rate)) for h, n in groups)
    df = len(groups) - 1
    # Upper tail of the chi-square distribution, built up two degrees of freedom at a time.
    q, k = (math.erfc(math.sqrt(x / 2)), 1) if df % 2 else (math.exp(-x / 2), 2)
    while k < df:
        q += math.exp(-x / 2 + (k / 2) * math.log(x / 2) - math.lgamma(k / 2 + 1))
        k += 2
    return q


def test_p_value_against_published_table():
    # 5% critical values: 3.841 (1 df), 7.815 (3 df), 14.067 (7 df), 36.415 (24 df)
    def tail(x, df):
        q, k = (math.erfc(math.sqrt(x / 2)), 1) if df % 2 else (math.exp(-x / 2), 2)
        while k < df:
            q += math.exp(-x / 2 + (k / 2) * math.log(x / 2) - math.lgamma(k / 2 + 1))
            k += 2
        return q
    for x, df in [(3.841, 1), (7.815, 3), (14.067, 7), (36.415, 24)]:
        assert tail(x, df) == pytest.approx(0.05, abs=0.0001)


def test_the_app_must_ask_exactly_when_no_period_is_given():
    for q in [k for k in E if k.startswith("q")]:
        says_period = any(w in E[q]["question"] for w in ("2022", "2023", "each year", "What year"))
        assert E[q].get("asks_period", False) == (not says_period and not E[q].get("declines", False)), q


def test_q01(sql, data):
    r = rates(data[2], lambda c: c["year"])
    for row in sql("q01"):
        close(row["denial_rate"], E["q01"]["rate"][row["service_year"]])
        close(r[row["service_year"]][2], E["q01"]["rate"][row["service_year"]])
    close(r[2023][2] - r[2022][2], E["q01"]["rate"]["change"])
    assert (p_value([r[2022][:2], r[2023][:2]]) >= 0.05) == E["q01"]["chance_note"]


def test_q02(sql, data):
    count, billed = defaultdict(int), defaultdict(Decimal)
    for c in data[1]:
        if c["claim_status"] == "Denied":
            count[c["denial_code_carc"]] += 1
            billed[c["denial_code_carc"]] += Decimal(c["billed_amount"])
    top = sorted(count, key=count.get, reverse=True)[:5]
    rows = sql("q02")
    assert [r["denial_code"] for r in rows] == top == E["q02"]["order"]
    for r in rows:
        k = r["denial_code"]
        assert r["denied"] == count[k] == E["q02"]["count"][k]
        close(r["billed"], billed[k])
        close(billed[k], E["q02"]["dollars"][k])


def test_q03(sql, data):
    r = rates(data[2], lambda c: f"{c['payer']}/{c['network_status']}")
    got = {f"{x['payer_type']}/{x['network_status']}": x for x in sql("q03")}
    assert got.keys() == r.keys() == E["q03"]["rate"].keys()
    for k, want in E["q03"]["rate"].items():
        close(got[k]["denial_rate"], want)
        close(r[k][2], want)
    assert [k for k, x in got.items() if x["decided"] < 30 or x["members"] < 10] == E["q03"]["small_groups"]
    assert (p_value([v[:2] for v in r.values()]) >= 0.05) == E["q03"]["chance_note"]


def test_q04(sql, data):
    r = rates(data[2], lambda c: c["provider_specialty"])
    rows = sql("q04")
    assert [x["provider_specialty"] for x in rows[:5]] == E["q04"]["order"]
    assert sorted(r, key=lambda k: (-r[k][2], k))[:5] == E["q04"]["order"]
    for k, want in E["q04"]["rate"].items():
        close(r[k][2], want)
        close(next(x for x in rows if x["provider_specialty"] == k)["denial_rate"], want)
    assert [x for x in rows if x["decided"] < 30 or x["members"] < 10] == E["q04"]["small_groups"]
    assert (p_value([v[:2] for v in r.values()]) >= 0.05) == E["q04"]["chance_note"]


def test_q05(sql, data):
    for row in sql("q05"):
        want = E["q05"]["dollars"][row["year"]]
        close(row["medical_pmpm"], want)
        close(sum(c["paid"] for c in data[2] if c["year"] == row["year"]) / 6000, want)


def test_q06(sql, data):
    members, medical, _ = data
    visits = {(c["payer"], c["member_id"], c["service_date_from"]) for c in medical if c["er_flag"] == "1"}
    rows = sql("q06")
    assert [r["payer_type"] for r in rows] == E["q06"]["order"]
    for r in rows:
        k = r["payer_type"]
        n = sum(m["payer_type"] == k for m in members.values())
        close(r["er_visits_per_1000"], E["q06"]["per_1000"][k])
        close(12000 * sum(v[0] == k for v in visits) / (n * 36), E["q06"]["per_1000"][k])
        assert n >= 10


def member_costs(data):
    cost = dict.fromkeys(data[0], Decimal(0))
    for c in data[2]:
        cost[c["member_id"]] += c["paid"]
    for c in read("pharmacy_claims"):
        cost[c["member_id"]] += Decimal(c["plan_paid"])
    return cost


def test_q07(sql, data):
    cost, (row,) = member_costs(data), sql("q07")
    high = [m for m, r in data[0].items() if int(r["n_chronic_conditions"]) >= 3]
    part, whole = sum(cost[m] for m in high), sum(cost.values())
    assert row["members_3_plus"] == len(high) == E["q07"]["count"]["members_3_plus"]
    for got, want in [(part, E["q07"]["dollars"]["cost_3_plus"]), (row["cost_3_plus"], part),
                      (whole, E["q07"]["dollars"]["cost_all"]), (row["cost_all"], whole),
                      (100 * part / whole, E["q07"]["rate"]["share_of_cost"]),
                      (row["share_of_cost"], E["q07"]["rate"]["share_of_cost"])]:
        close(got, want)


def test_q08(sql, data):
    costs, (row,) = sorted(member_costs(data).values(), reverse=True), sql("q08")
    assert row["top_members"] == E["q08"]["count"]["top_members"] == 50
    assert costs[49] > costs[50]  # no tie at the cut-off
    close(sum(costs[:50]), E["q08"]["dollars"]["top_cost"])
    close(row["top_cost"], sum(costs[:50]))
    close(100 * sum(costs[:50]) / sum(costs), E["q08"]["rate"]["share_of_cost"])
    close(row["share_of_cost"], E["q08"]["rate"]["share_of_cost"])


def test_q09(sql, data):
    want = E["q09"]
    by = {"claim_type": "claim_type", "payer_type": "payer", "provider_specialty": "provider_specialty"}
    rows = {r["split_by"]: r for r in sql("q09")}
    assert rows.keys() == want["drivers"].keys()
    for split, key in by.items():
        n = {y: defaultdict(int) for y in (2022, 2023)}
        paid = {y: defaultdict(float) for y in (2022, 2023)}
        for c in data[2]:
            if c["year"] in n:
                n[c["year"]][c[key]] += 1
                paid[c["year"]][c[key]] += float(c["paid"])
        n0, n1, p0, p1 = n[2022], n[2023], paid[2022], paid[2023]
        t0, t1 = sum(n0.values()), sum(n1.values())
        average = {g: p0[g] / n0[g] for g in n0}
        at_new_count_old_average = sum(n1[g] * average[g] for g in n0)
        volume = t1 * sum(p0.values()) / t0 - sum(p0.values())
        hand = {"volume": volume, "mix": at_new_count_old_average - sum(p0.values()) - volume,
                "average_cost": sum(p1.values()) - at_new_count_old_average}
        for part, value in hand.items():
            close(value, want["drivers"][split][part])
            close(rows[split][part], value)
        assert sum(want["drivers"][split].values()) == pytest.approx(want["dollars"]["change"], abs=0.02)
        close(rows[split]["change"], want["dollars"]["change"])
        close(sum(p1.values()), want["dollars"][2023])


def test_q10_labels_look_random(data):
    n, h = defaultdict(int), defaultdict(int)
    for c in data[1]:
        n[c["rendering_npi"]] += 1
        h[c["rendering_npi"]] += c["fraud_label"] == "1"
    assert p_value([(h[k], n[k]) for k in n]) >= 0.05


def test_q11(sql, data):
    want, rows = E["q11"], {r["part"]: r for r in sql("q11")}
    medical = [(c["year"], c["claim_type"], float(c["paid"])) for c in data[2]]
    pharmacy = [(int(c["fill_date"][:4]), c["therapeutic_class"], float(c["plan_paid"])) for c in read("pharmacy_claims")]
    cost = {y: sum(p for a, _, p in medical + pharmacy if a == y) for y in (2021, 2022, 2023)}
    for y in cost:
        close(cost[y], want["dollars"][y])
    first, second = sorted(cost, key=cost.get, reverse=True)[:2]
    assert (first, second) == (want["highest_year"], 2022)
    for part, claims in (("medical", medical), ("pharmacy", pharmacy)):
        n, paid = defaultdict(int), defaultdict(float)
        for y, g, p in claims:
            n[y, g] += 1
            paid[y, g] += p
        groups = {g for _, g in n}
        t0, t1 = (sum(n[y, g] for g in groups) for y in (second, first))
        p0, p1 = (sum(paid[y, g] for g in groups) for y in (second, first))
        old_average = sum(n[first, g] * paid[second, g] / n[second, g] for g in groups)
        volume = t1 * p0 / t0 - p0
        for name, value in {"volume": volume, "mix": old_average - p0 - volume, "average_cost": p1 - old_average}.items():
            close(value, want["drivers"][part][name])
            close(rows[part][name], value)
        assert (rows[part]["highest_year"], rows[part]["next_year"]) == (first, second)
    assert sum(sum(d.values()) for d in want["drivers"].values()) == pytest.approx(want["dollars"]["change"], abs=0.03)
    close(cost[first] - cost[second], want["dollars"]["change"])


def test_q12(sql, data):
    want, rows = E["q12"], sql("q12")
    state = {p["provider_npi"]: p["state"] for p in read("providers")}
    paid, n, specialty = defaultdict(Decimal), defaultdict(int), {}
    for c in data[2]:
        k = c["rendering_npi"]
        paid[k] += c["paid"]
        n[k] += 1
        specialty[k] = c["provider_specialty"]
    top = sorted(paid, key=paid.get, reverse=True)[:2]
    assert top == want["order"] == [r["npi"] for r in rows[:2]]
    for k, row in zip(top, rows):
        w, same = want["providers"][k], [j for j in paid if specialty[j] == specialty[k]]
        hand = {"specialty": specialty[k], "state": state[k], "claims": n[k], "specialty_providers": len(same),
                "specialty_rank": 1 + sum(paid[j] > paid[k] for j in same)}
        assert hand == {x: w[x] for x in hand} == {x: row[x] for x in hand}
        for name, value in {"cost_per_claim": paid[k] / n[k],
                            "specialty_cost_per_claim": sum(paid[j] for j in same) / sum(n[j] for j in same)}.items():
            close(value, w[name])
            close(row[name], value)
        close(paid[k], w["dollars"])
        close(row["paid"], paid[k])
    close(paid[top[0]] - paid[top[1]], want["dollars"]["gap"])
    close(100 * (paid[top[0]] / paid[top[1]] - 1), want["rate"]["gap"])
    most = max(n, key=n.get)
    assert list(n.values()).count(n[most]) == 1 and next(r["npi"] for r in rows if r["claims_rank"] == 1) == most
    assert want["most_claims"] == {"provider": most, "specialty": specialty[most], "state": state[most], "claims": n[most]}


def test_answers_are_unchanged_since_approval():
    """Locked at A4. If this fails, the answers changed and need Han's approval again."""
    for line in (HERE / "locked.sha256").read_text().splitlines():
        digest, name = line.split()
        assert hashlib.sha256((HERE / name).read_bytes()).hexdigest() == digest, name
