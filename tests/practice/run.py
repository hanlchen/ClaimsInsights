"""Score the practice questions with the real model: uv run python tests/practice/run.py <label> [times] [old|new|which]"""
import json, re, sys, time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import duckdb, yaml

from claims.agents.graph import Asked, Assistant
from claims.metrics import ROOT

label, times = sys.argv[1], int(sys.argv[2]) if len(sys.argv) > 2 else 2
Q = yaml.safe_load(Path(__file__).with_name("questions.yml").read_text())
if len(sys.argv) > 3:
    Q = [q for q in Q if q.get("set", "new" if q.get("new") else "old") == sys.argv[3]]
con = duckdb.connect(str(ROOT / "data" / "claims.duckdb"), read_only=True)
truth = [con.execute(q["sql"].replace("from M", "from mart.fact_medical_claim").replace("from P", "from mart.fact_pharmacy_claim")).fetchall() for q in Q]
con.close()  # the app opens the same file with stricter settings


def number(s):
    s = re.sub(r"[$,%]", "", s)
    return float(s), 0.5 * 10 ** -(len(s.split(".")[1]) if "." in s else 0) + 1e-9


def right(a, want, top=False):
    if a.status != "answered":
        return False
    got = {r[0] if len(r) > 1 else "": number(r[-1]) for r in a.rows}
    want = {str(w[0]) if len(w) > 1 else "": float(w[-1]) for w in want}
    if top:
        best = max(want, key=want.get)
        return best in got and best in a.text and all(abs(got[k][0] - want[k]) <= got[k][1] for k in got if k in want)
    return got.keys() == want.keys() and all(abs(got[k][0] - want[k]) <= got[k][1] for k in want)


def go(i):
    q, _, reply = Q[i]["q"].partition("|")
    assistant = Assistant()
    a = assistant.ask(q)
    if "sign-in has expired" in a.text:
        raise SystemExit(a.text)
    if a.status == "clarify":
        a = assistant.ask(reply or "Use the year in the question", Asked(q, a.text, a.calls, a.dollars))
    retries = sum(bool(t.get("problem") or t.get("plan_problem")) for t in a.trace)
    return i, right(a, truth[i], Q[i].get("top", False)), retries, a


started = time.time()
with ThreadPoolExecutor(5) as pool:
    results = list(pool.map(go, [i for i in range(len(Q)) for _ in range(times)]))
wrong = sum(a.status == "answered" and not ok for _, ok, _, a in results)
print(f"{label}: right {sum(ok for _, ok, _, _ in results)}/{len(results)}, wrong answer shown {wrong}, "
      f"no answer {sum(a.status != 'answered' for *_, a in results)}, retries {sum(r for _, _, r, _ in results)}, "
      f"calls {sum(a.calls for *_, a in results)}, ${sum(a.dollars for *_, a in results):.3f}, {time.time() - started:.0f} s")
for i, ok, retries, a in results:
    if not ok:
        last = next((t.get("problem") or t.get("plan_problem") for t in reversed(a.trace) if t.get("problem") or t.get("plan_problem")), "")
        print(f"  {Q[i]['q'][:60]} | {a.status} | {a.text[:110]!r} | want {[tuple(map(str, w)) for w in truth[i][:2]]} | {str(last)[:130]} | {a.sql[:260]}")
