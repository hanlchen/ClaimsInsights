"""The hosting test, with the real model: uv run python tests/exam/run.py [main|rewordings|fresh] [times]

Scored by code against tests/answers/expected.yml. Written before the first full run.
"""
import json, re, sys, time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

import yaml

from claims.agents.graph import Asked, Assistant
from claims.cli import render
from claims.metrics import ROOT

E = yaml.safe_load((ROOT / "tests/answers/expected.yml").read_text())
REPLY = E.pop("period_reply")
RATE, DOLLARS = 0.1, 0.005  # percentage points, share
UP = r"\b(up|rose|rise|risen|higher|increas\w+|grew)\b"


def num(s):
    return float(re.sub(r"[^\d.\-]", "", s) or "nan")


def said(text, want, kind):
    """Whether a number within tolerance is in the text, in the right form."""
    form = {"rate": r"-?\d[\d,]*\.?\d*(?=%| percentage)", "dollars": r"\$[\d,]+\.?\d*", "count": r"(?<![\d$.,])\d[\d,]*(?![\d.%]*%)"}[kind]
    slack = {"rate": RATE, "dollars": abs(want) * DOLLARS, "count": 0}[kind] + 1e-6
    return any(abs(abs(num(m)) - abs(want)) <= slack for m in re.findall(form, text))


def values(a, *names):
    """Every row of every step that starts with, or holds, these names. Gives the row's own cells."""
    return [r for s in a.steps for r in s["rows"] if all(any(n.lower() == str(c).lower() for c in r) for n in names)]


def everything(a):
    return "\n".join([a.text, *a.points, *a.unanswered, *a.caveats])


def ranked(a, want):
    """The names of a table, in order, when it starts with a known name."""
    for s in a.steps:
        names = [next((c for c in r if c in want), None) for r in s["rows"]]
        if names and names[0]:
            return names
    return []


def in_split(a, splits):
    """Whether the contributions shown match one of the right splits. splits: a list of {(part, name): dollars}."""
    got = {(r[0].lower(), r[1].lower()): num(r[2]) for s in a.steps for r in s["rows"] if s["columns"][:2] == ["Part", "Contributor"]}
    return any(got and all(abs(abs(got.get(k, 1e12)) - abs(v)) <= max(abs(v) * DOLLARS, 1) for k, v in one.items()) for one in splits)


def grade(key, a, asked):
    e, bad = E[key], []
    def need(ok, what):
        if not ok:
            bad.append(what)
    all_text, table = everything(a), " ".join(str(c) + " " for s in a.steps for r in s["rows"] for c in r)
    need(asked == bool(e.get("asks_period")), "asked for a period" if asked else "did not ask for a period")
    need(a.status == ("declined" if e.get("declines") else "answered"), f"status {a.status}: {a.text[:100]}")
    need(a.calls <= 12 and a.dollars <= 0.25, "over the limits")
    need(not re.search(r"\b(caused|because)\b", " ".join([a.text, *a.points]), re.I), "says caused")
    if bad and a.status != "answered" and not e.get("declines"):
        return bad
    if "chance_note" in e:
        need(("could be chance" in all_text) == e["chance_note"], f"chance note should be {e['chance_note']}")
    if key == "q01":
        need(all(said(a.text, e["rate"][y], "rate") for y in (2022, 2023)), "both rates")
        need(any(abs(num(m) - e["rate"]["change"]) <= 0.02 for m in re.findall(r"[\d.]+(?= percentage points)", all_text)), "the change")
        need(re.search(UP, a.text, re.I), "says it went up")
    elif key == "q02":
        got = ranked(a, e["order"])
        need(got[:5] == e["order"], f"order {got[:6]}")
        for c in e["order"]:
            cells = " ".join(str(x) for r in values(a, c) for x in r[1:])
            need(said(cells, e["count"][c], "count"), f"count {c}")
            need(said(cells, e["dollars"][c], "dollars"), f"dollars {c}")
    elif key == "q03":
        for name, v in e["rate"].items():
            need(any(said(" ".join(map(str, r)), v, "rate") for r in values(a, *name.split("/"))), name)
    elif key == "q04":
        got, want = ranked(a, e["order"]), e["order"]
        need(len(got) >= 3 and got[:3] == want[:3], f"order {got[:5]}")
        need(set(got[3:5]) <= set(want[3:5]), f"fourth and fifth {got[3:5]}")
        for c in got[:5]:
            need(c in want and any(said(" ".join(map(str, r)), e["rate"][c], "rate") for r in values(a, c)), f"rate {c}")
        need(want[0] in a.text, "names the highest")
    elif key == "q05":
        for y, v in e["dollars"].items():
            need(any(said(" ".join(map(str, r)), v, "dollars") for r in values(a, str(y))), str(y))
    elif key == "q06":
        got = ranked(a, e["order"])
        need(got and got == e["order"][:len(got)], f"order {got}")
        for c in got:
            need(any(abs(num(str(r[-1])) - e["per_1000"][c]) <= e["per_1000"][c] * DOLLARS for r in values(a, c)), f"rate {c}")
        need(re.search(r"self[ _-]insured", a.text, re.I), "names the highest")
    elif key in ("q07", "q08"):
        need(said(a.text, e["rate"]["share_of_cost"], "rate"), "the share")
    elif key == "q09":
        need(said(all_text, e["dollars"]["change"], "dollars"), "the change")
        need(in_split(a, [{("medical", k.replace("_", " ")): v for k, v in d.items()} for d in e["drivers"].values()]), "the split")
        need(re.search(r"average (medical )?cost|cost per claim", a.text, re.I), "names the main contributor")
    elif key == "q10":
        need("assigned at random" in all_text, "says the labels are random")
        need(not re.search(r"\b\d{10}\b", all_text + table), "names a provider")
    elif key == "q11":
        need("2021" in a.text, "2021")
        need(said(all_text + table, e["dollars"][2021], "dollars"), "cost in 2021")
        need(said(all_text, e["dollars"]["change"], "dollars"), "the change")
        need(in_split(a, [{(p, k.replace("_", " ")): v for p, d in e["drivers"].items() for k, v in d.items()}]), "the split")
        need(re.search(r"mix|costlier|expensive", a.text, re.I) and re.search(r"pharmacy|prescription", a.text, re.I), "names the main contributor")
    elif key == "q12":
        first, second = e["order"]
        for p in (first, second):
            x = e["providers"][p]
            need(any(said(" ".join(map(str, r)), x["dollars"], "dollars") for r in values(a, p)), f"dollars {p}")
            need(p in a.text and x["specialty"].lower() in a.text.lower() and re.search(rf"\b{x['state']}\b|New York", a.text), f"introduces {p}")
        got = ranked(a, e["order"])
        need(got[:2] == e["order"], f"order {got[:3]}")
        need(said(all_text, e["dollars"]["gap"], "dollars") or said(all_text, e["rate"]["gap"], "rate"), "the gap")
        # Added after the first passing runs: reading the answers showed the gap in dollars told as a gap in cost per claim.
        need(not any("cost per claim" in x.lower() and said(x, e["rate"]["gap"], "rate") for x in re.split(r"(?<=[.!?])\s+|\n", all_text)), "mixes up two gaps")
        need("different specialties" in all_text, "different specialties")
        need(e["most_claims"]["provider"] in all_text, "who has the most claims")
        need(re.search(r"\bmedical\b", all_text, re.I), "medical only")
    return bad


def ask(q, before=None):
    a, asked = Assistant().ask(q, before=before), False
    if a.status == "clarify":
        asked, a = True, Assistant().ask(REPLY, Asked(a.question or q, a.text, a.calls, a.dollars))
    return a, asked


def go(job):
    key, q = job
    a, asked = ask(q)
    return key, q, a, grade(key, a, asked)


if __name__ == "__main__":
    what, times = sys.argv[1] if len(sys.argv) > 1 else "main", int(sys.argv[2]) if len(sys.argv) > 2 else 1
    words = yaml.safe_load(Path(__file__).with_name(f"{what if what != 'main' else 'rewordings'}.yml").read_text())
    jobs = [(k, v["question"]) for k, v in E.items()] if what == "main" else [(k, q) for k, qs in words.items() for q in qs]
    for n in range(times):
        started = time.time()
        with ThreadPoolExecutor(4) as pool:
            out = list(pool.map(go, jobs))
        good = sum(not b for *_, b in out)
        print(f"{what} run {n + 1}: {good} of {len(out)}, ${sum(a.dollars for _, _, a, _ in out):.3f}, {time.time() - started:.0f} s")
        log = ROOT / "logs" / f"exam-{what}-{datetime.now():%m%d-%H%M%S}.txt"
        log.write_text("\n\n".join(f"===== {k} {'PASS' if not b else 'FAIL: ' + '; '.join(b)}\n{q}\n\n{render(a)}\n\n"
                                   + "\n".join(json.dumps(t, default=str)[:1500] for t in a.trace) for k, q, a, b in out))
        for k, q, a, b in out:
            if b:
                last = [str(t.get("plan_problem") or t.get("problem") or t.get("draft_problem"))[:170] for t in a.trace if t.get("plan_problem") or t.get("problem") or t.get("draft_problem")]
                print(f"  FAIL {k} {q[:60]} | {'; '.join(b)[:300]} | {a.text[:240]!r} | {last[-3:]}")
        print(f"  full answers: {log.relative_to(ROOT)}")
