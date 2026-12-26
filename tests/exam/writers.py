"""Compare models at writing only, from the same checked results.

  uv run python tests/exam/writers.py save            run the questions once and keep what the Writer was given
  uv run python tests/exam/writers.py <model> [n]     have one model write every answer (or the first n), with the app's own checks

The answers go to logs/writers-<model>.txt to be read, because code cannot see every false sentence.
Spending stops at MOST for all runs together, counted from the first "save".
"""
import copy, json, pickle, sys, threading, time
from concurrent.futures import ThreadPoolExecutor

import yaml

from claims.agents.graph import Asked, Assistant
from claims.agents.model import BedrockModel, Usage, load_config
from claims.ledger import Ledger
from claims.metrics import ROOT
from run import E, REPLY

SAVED, START, MOST = ROOT / "logs" / "writers.pickle", ROOT / "logs" / "writers-start.txt", 1.50
PRICES = {"zai.glm-5": (1.00, 3.20), "us.moonshotai.kimi-k3": (3.30, 16.50), "deepseek.v3.2": (0.62, 1.85)}  # AWS price list, us-east-2, 2026-12-25


def model(name=None):
    config = copy.deepcopy(load_config())
    if name:
        config["agents"]["writer"] = {"model": name, "max_tokens": 6000, "no_temperature": "kimi" in name}
        config["prices"] |= {k: {"input": a, "output": b} for k, (a, b) in PRICES.items()}
    limit = min(float(START.read_text()) + MOST, config["limits"]["project_cap"])
    return BedrockModel(config, Ledger(limit, limit))


def keep(job):
    key, q = job
    app, kept = Assistant(model()), []
    write = app.write
    app.write = lambda state, usage: (kept.append(copy.deepcopy(dict(state))), write(state, usage))[1]
    a = app.ask(q)
    if a.status == "clarify":
        a = app.ask(REPLY, Asked(a.question or q, a.text, a.calls, a.dollars))
    return key, q, kept[0] if kept else None, a.status, a.text, a.dollars, [t.get("plan_problem") for t in a.trace if t.get("plan_problem")]


def rewrite(name, item):
    key, q, state, *_ = item
    app, usage, state, first = Assistant(model(name)), Usage(), copy.deepcopy(state), None
    started = time.monotonic()
    try:
        while state.get("status") != "answered" and state["rewrites"] < 2:
            state |= app.write(state, usage)
            first = first or state["draft"].model_copy()
            state |= app.check_numbers(state, usage)
        out = app._finish(state | {"status": state.get("status") or "unverified", "message": "no wording passed the checks"})
        text = "\n".join([out.text, *("- " + p for p in out.points)])
    except Exception as e:
        text = f"STOPPED {type(e).__name__}: {e}"
    return key, q, text, state["rewrites"], usage, time.monotonic() - started


if __name__ == "__main__":
    what = sys.argv[1]
    if what == "save":
        START.write_text(str(BedrockModel().ledger.spent())) if not START.exists() else None
        words = yaml.safe_load((ROOT / "tests/exam/rewordings.yml").read_text())
        jobs = [(k, q) for k, v in E.items() for q in (v["question"], *words[k])]
        with ThreadPoolExecutor(5) as pool:
            out = list(pool.map(keep, jobs))
        SAVED.write_bytes(pickle.dumps(out))
        print(f"${sum(x[5] for x in out):.3f}")
        for key, q, state, status, text, _, problems in out:
            print(key, status, len(state["used"]) if state else "-", q[:60], "|", text[:110] if not state else "", problems)
    else:
        items = [x for x in pickle.loads(SAVED.read_bytes()) if x[2]][: int(sys.argv[2]) if len(sys.argv) > 2 else None]
        with ThreadPoolExecutor(5) as pool:
            out = list(pool.map(lambda x: rewrite(what, x), items))
        cost, seconds = sum(u.dollars for *_, u, _ in out), sorted(s for *_, s in out)
        head = f"{what}: {len(out)} answers, ${cost:.3f}, ${cost / len(out):.4f} each, middle {seconds[len(out) // 2]:.0f} s, refused once {sum(r == 1 for *_, r, _, _ in out)}, stopped {sum(t.startswith('STOPPED') for _, _, t, *_ in out)}"
        (ROOT / "logs" / f"writers-{what.split('.')[-1]}.txt").write_text(head + "\n\n" + "\n\n".join(f"== {k} {q}\n{t}" for k, q, t, *_ in out))
        print(head)
        print(*dict.fromkeys(t[:200] for _, _, t, *_ in out if t.startswith("STOPPED")), sep="\n")
