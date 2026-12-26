"""Is the app well? uv run claims-health [address of the page] [--report]

Prints each check and ends with an error if one fails, so that a timer on the server can send an email."""

import os
import statistics
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass

from claims.agents.model import load_config
from claims.ledger import Ledger, LedgerError
from claims.queue import Queue
from claims.runs import Runs
from claims.safety.database import Database, QueryFailed

FAILED = ("stopped", "unverified")
MOST_FAILED = 0.2     # of the questions in a day
FEWEST = 5            # fewer questions than this say nothing about a rate
SLOW = 30             # seconds, for the middle answer
NEAR_CAP = 0.9        # of the spending limit


@dataclass
class Check:
    name: str
    ok: bool
    says: str
    urgent: bool = True  # an urgent failure sends the email. The others wait on the Monitoring page


def of_runs(runs: list[dict], reports: list[dict]) -> list[Check]:
    bad = sum(r["status"] in FAILED for r in runs)
    times = [r["seconds"] for r in runs if r["status"] == "answered" and r["model_calls"]]
    middle = statistics.median(times) if times else 0
    return [Check("Failed questions", len(runs) < FEWEST or bad / len(runs) <= MOST_FAILED, f"{bad} of {len(runs)} in the last day"),
            Check("Speed", len(times) < FEWEST or middle <= SLOW, f"{middle:.0f} seconds for the middle answer" if times else "no answers in the last day"),
            Check("Answers reported as wrong", not reports, f"{len(reports)} in the last day", urgent=False)]


def of_spending(spent: float, limit: float) -> Check:
    return Check("Model spending", spent < NEAR_CAP * limit, f"${spent:.2f} of ${limit:.2f}", urgent=spent >= limit)


def checks(page: str | None = None) -> list[Check]:
    found = []
    try:
        db = Database()
        n = db.run("SELECT count(*) FROM mart.dim_member").rows[0][0]
        found.append(Check("Claims data", n > 0 and bool(db.files()["catalog"]), f"readable, version {db.version()}"))
    except (QueryFailed, FileNotFoundError, OSError) as e:
        found.append(Check("Claims data", False, str(e)[:200]))
    try:
        found += of_runs(*Runs().since(1))
    except Exception as e:  # the log is down: say so and go on with the other checks
        found.append(Check("Run log", False, f"cannot be read: {type(e).__name__}"))
    limits = load_config()["limits"]
    try:
        ledger = Ledger(limits["project_cap"], limits["approved_up_to"])
        found.append(of_spending(ledger.spent(), ledger.limit))
    except (LedgerError, OSError) as e:
        found.append(Check("Model spending", False, f"the record cannot be used: {e}"))
    if os.environ.get("CLAIMS_QUEUE_URL"):
        try:
            queue = Queue(connections=1)
            try:
                n = queue.counts()
                found.append(Check("The queue", not queue.stuck(), f"{n.get('waiting', 0)} waiting, {n.get('working', 0)} being answered"))
            finally:
                queue.close()
        except Exception as e:
            found.append(Check("The queue", False, f"cannot be read: {type(e).__name__}"))
    if page:
        try:
            with urllib.request.urlopen(f"{page.rstrip('/')}/_stcore/health", timeout=10) as r:
                found.append(Check("The page", r.status == 200, "answers"))
        except (urllib.error.URLError, OSError) as e:
            found.append(Check("The page", False, f"does not answer: {e}"))
    return found


def report(found: list[Check]) -> None:
    """Tell AWS: 1 when nothing urgent is wrong. No news for 15 minutes also sets off the alarm."""
    import boto3
    healthy = all(c.ok or not c.urgent for c in found)
    boto3.client("cloudwatch", region_name=load_config()["region"]).put_metric_data(Namespace="ClaimsInsights", MetricData=[{"MetricName": "Healthy", "Value": int(healthy)}])


def main() -> None:
    page = [a for a in sys.argv[1:] if a != "--report"]
    found = checks(page[0] if page else None)
    for c in found:
        print(f"{'ok  ' if c.ok else 'FAIL'}  {c.name}: {c.says}")
    if "--report" in sys.argv:
        report(found)
        print("AWS has been told.")
        return  # the alarm is what speaks now, so the timer's own run counts as done
    sys.exit(0 if all(c.ok for c in found) else 1)


if __name__ == "__main__":
    main()
