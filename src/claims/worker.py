"""Answer the questions in the queue: uv run claims-worker [--workers 3]

Each worker takes one question, answers it with the same Assistant.ask() as the page, saves the answer and takes the next. More copies of this
program may run at the same time. Ctrl+C (or a stop from the server) lets every worker finish its question first."""

import argparse
import logging
import random
import signal
import threading
from dataclasses import asdict
from typing import Callable

from claims.agents.graph import Asked, Assistant
from claims.follow_up import Before
from claims.queue import MOST_TRIES, MOST_WAITS, Job, Queue

LOOK_AGAIN = 1.0      # seconds between looks at an empty queue
FIRST_PAUSE = 10.0    # seconds after "too many requests". It doubles each time


def pause_after(tries: int) -> float:
    """Longer each time, and a little different for each worker, so that they do not all come back together."""
    return FIRST_PAUSE * 2 ** (tries - 1) * random.uniform(0.8, 1.2)


def _context(earlier: dict | None) -> tuple[Asked | None, Before | None]:
    """A reply either answers the app's own question or follows up on an answer, as on the page."""
    if not earlier:
        return None, None
    if earlier["status"] == "clarify":
        return Asked(earlier["question"], earlier["text"], earlier["calls"], earlier["dollars"]), None
    return None, Before(earlier["question"], " ".join([earlier["text"], *earlier["points"]]), earlier["rows"][:10], earlier["requests"])


def answer(queue: Queue, assistant: Assistant, job: Job, known: dict) -> float:
    """Work on one question. Returns how many seconds this worker should rest: not 0 when the AI service is too busy."""
    def alive(_step: str):
        try:
            queue.still_working(job)
        except Exception:  # losing one sign of life is no reason to lose the answer
            logging.warning("Question %s: the queue could not be told that work goes on", job.id)

    try:
        assistant.who = f"api:{job.caller}"
        asked, before = _context(job.earlier)
        found = assistant.ask(job.question, asked, alive, before, known)
    except Exception:
        logging.exception("Question %s could not be answered", job.id)
        if job.tries >= MOST_TRIES:
            queue.finish(job, {"status": "stopped", "text": "Something went wrong, so there is no answer."}, "failed")
        else:
            queue.put_back(job, pause_after(job.tries))
        return 0
    if found.stopped_by == "busy" and job.tries < MOST_WAITS:
        rest = pause_after(job.tries)
        queue.put_back(job, rest)
        return rest
    kept = {k: v for k, v in asdict(found).items() if k != "trace"}
    queue.finish(job, kept, "failed" if found.status == "stopped" else "done")
    return 0


def work(queue: Queue, make: Callable[[], Assistant], known: dict, stop: threading.Event):
    assistant = None
    while not stop.is_set():
        rest = LOOK_AGAIN
        try:
            assistant = assistant or make()
            if job := queue.take():
                rest = answer(queue, assistant, job, known)
        except Exception:  # the database is away: keep trying. A question already taken returns to the queue by itself
            logging.exception("This worker cannot reach what it needs, and tries again")
            rest = 5.0
        if rest:
            stop.wait(rest)


def start(queue: Queue, make: Callable[[], Assistant], workers: int, stop: threading.Event) -> list[threading.Thread]:
    known: dict = {}  # answers given before, shared by the workers of this program
    threads = [threading.Thread(target=work, args=(queue, make, known, stop), name=f"worker-{n}") for n in range(1, workers + 1)]
    for t in threads:
        t.start()
    return threads


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--workers", type=int, default=3, choices=range(1, 51), metavar="1-50", help="questions answered at the same time (3)")
    args = p.parse_args()
    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(threadName)s %(message)s")
    queue, stop = Queue(connections=min(args.workers + 1, 10)), threading.Event()
    for s in (signal.SIGINT, signal.SIGTERM):
        signal.signal(s, lambda *_: stop.set())
    threads = start(queue, Assistant, args.workers, stop)
    print(f"{args.workers} workers are ready. Ctrl+C stops them after the question they are on.", flush=True)
    stop.wait()
    print("Stopping.", flush=True)
    for t in threads:
        t.join()
    queue.close()


if __name__ == "__main__":
    main()
