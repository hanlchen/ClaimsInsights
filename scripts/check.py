"""Everything that must pass before a release: uv run python scripts/check.py [--scored]

Runs all tests on the local file and, when CLAIMS_DATABASE_URL is set, on PostgreSQL too. --scored also asks the model
the test questions with known answers (about $0.30). Ends with an error if anything fails."""

import os
import re
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PARTS = (["tests/unit/test_graph.py"], ["tests", "--ignore", "tests/unit/test_graph.py"])
# The least that must be right. "fresh" are harder rewordings, where the model's choice of words varies between runs.
SCORED = {"main": 12, "fresh": 21}


def together(jobs: dict[str, tuple[list[str], dict]]) -> dict[str, tuple[int, str]]:
    running = {name: subprocess.Popen([sys.executable, *command], cwd=ROOT, env=env, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
               for name, (command, env) in jobs.items()}
    return {name: (p.communicate()[0], p.returncode)[::-1] for name, p in running.items()}


def main() -> None:
    started, bad = time.time(), []
    file_only = {k: v for k, v in os.environ.items() if k not in ("CLAIMS_DATABASE_URL", "CLAIMS_LOG_URL", "CLAIMS_QUEUE_URL", "CLAIMS_OWNER_URL")}
    on = {"local file": file_only} | ({"PostgreSQL": dict(os.environ)} if os.environ.get("CLAIMS_DATABASE_URL") else {})
    for name, (code, out) in together({f"tests on {where}, part {i}": (["-m", "pytest", "-q", *part], env)
                                       for where, env in on.items() for i, part in enumerate(PARTS, 1)}).items():
        print(f"{'ok  ' if not code else 'FAIL'}  {name}: {out.strip().splitlines()[-1]}")
        if code:
            bad.append(name)
            print("\n".join(line for line in out.splitlines() if line.startswith(("FAILED", "ERROR"))))
    if "PostgreSQL" not in on:
        print("skip  tests on PostgreSQL: CLAIMS_DATABASE_URL is not set")
    if "--scored" in sys.argv and not bad:  # no money is spent when a test has already failed
        for name, (code, out) in together({what: (["tests/exam/run.py", what], dict(os.environ)) for what in SCORED}).items():
            score = re.search(r"run 1: (\d+) of (\d+)", out)
            good = not code and score and int(score[1]) >= SCORED[name]
            print(f"{'ok  ' if good else 'FAIL'}  scored test {name}: " + (out.strip() if score else out.strip()[-300:]))
            bad += [] if good else [name]
    print(f"\n{'Do not release. Failed: ' + ', '.join(bad) if bad else 'Ready to release.'} ({time.time() - started:.0f} s)")
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
