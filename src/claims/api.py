"""Let other programs ask questions: uv run claims-api

uv run claims-api                               start it on this computer, port 8502
uv run claims-api key NAME [--per-day 100]      make a key for one program (needs CLAIMS_OWNER_URL). It is shown once
uv run claims-api remove NAME                   the key stops working

POST /questions {"question": "...", "reply_to": 12}   gives {"id": 13, "status": "waiting"} at once. reply_to is optional
GET  /questions/13                                    gives the status, and the answer when there is one

Every request needs the header  Authorization: Bearer KEY. The workers (claims-worker) do the answering."""

import argparse
import json
import logging
import os
import sys

from psycopg import Error
from psycopg_pool import PoolTimeout
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from claims.queue import NoSuchQuestion, Queue, TooMany, new_key, remove_key

LONGEST = 1000        # characters in a question, as on the page
MOST_BYTES = 16_000   # in a request
BIGGEST_ID = 2**63 - 1
SHOWN = ("status", "text", "points", "unanswered", "caveats", "next_question", "read_as", "assumptions", "definitions")
SHOWN_STEP = ("reason", "about", "columns", "rows", "definitions", "sql")


class Refused(Exception):
    def __init__(self, code: int, why: str):
        self.code, self.why = code, why


def _public(answer: dict | None) -> dict | None:
    """What a caller sees. Costs, prompts and settings stay inside."""
    if not answer:
        return None
    return {k: answer[k] for k in SHOWN if k in answer} | {"steps": [{k: s[k] for k in SHOWN_STEP if k in s} for s in answer.get("steps", [])]}


async def _caller(request: Request, queue: Queue) -> str:
    kind, _, key = request.headers.get("authorization", "").partition(" ")
    name = await run_in_threadpool(queue.caller, key.strip()) if kind.lower() == "bearer" and key.strip() else None
    if not name:
        raise Refused(401, "A valid key is needed, in the header Authorization: Bearer KEY.")
    return name


async def _body(request: Request) -> tuple[str, int | None]:
    data = b""
    async for part in request.stream():
        data += part
        if len(data) > MOST_BYTES:
            raise Refused(413, "The request is too long.")
    try:
        given = json.loads(data)
    except (ValueError, RecursionError):
        raise Refused(400, "The request must be JSON.") from None
    if not isinstance(given, dict) or set(given) - {"question", "reply_to"}:
        raise Refused(400, 'Send {"question": "..."} and, for a reply, "reply_to".')
    question, reply_to = given.get("question"), given.get("reply_to")
    if not isinstance(question, str) or not (question := " ".join(question.replace("\0", "").split())):
        raise Refused(400, "question must be a text that is not empty.")
    if len(question) > LONGEST:
        raise Refused(400, f"A question has {LONGEST} characters at most.")
    if reply_to is not None and (type(reply_to) is not int or not 0 < reply_to <= BIGGEST_ID):
        raise Refused(400, "reply_to must be the id of an earlier question.")
    try:
        question.encode()
    except UnicodeEncodeError:
        raise Refused(400, "question holds characters that are not valid text.") from None
    return question, reply_to


def make_app(queue: Queue) -> Starlette:
    async def ask(request: Request):
        caller = await _caller(request, queue)
        question, reply_to = await _body(request)
        try:
            id = await run_in_threadpool(queue.add, caller, question, reply_to)
        except TooMany as e:
            raise Refused(429, str(e)) from None
        except NoSuchQuestion:
            raise Refused(404, "There is no answered question with the id in reply_to.") from None
        return JSONResponse({"id": id, "status": "waiting"}, 202, {"Location": f"/questions/{id}"})

    async def look(request: Request):
        caller, id = await _caller(request, queue), request.path_params["id"]
        found = await run_in_threadpool(queue.get, caller, id) if id <= BIGGEST_ID else None
        if not found:
            raise Refused(404, "There is no question with this id.")
        return JSONResponse({"id": id, "status": found["status"], "question": found["question"], "answer": _public(found["answer"])})

    async def health(request: Request):
        await run_in_threadpool(queue.counts)
        return JSONResponse({"status": "ok"})

    async def refused(request: Request, e: Refused):
        return JSONResponse({"error": e.why}, e.code)

    async def away(request: Request, e: Exception):
        logging.error("The queue cannot be used: %s", type(e).__name__)
        return JSONResponse({"error": "The service cannot take questions right now. Please try again."}, 503)

    return Starlette(routes=[Route("/questions", ask, methods=["POST"]), Route("/questions/{id:int}", look), Route("/health", health)],
                     exception_handlers={Refused: refused, Error: away, PoolTimeout: away})


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("what", nargs="?", choices=("start", "key", "remove"), default="start")
    p.add_argument("name", nargs="?")
    p.add_argument("--per-day", type=int, default=100, help="questions this key may ask in 24 hours (100)")
    p.add_argument("--port", type=int, default=8502)
    args = p.parse_args()
    if args.what == "start":
        import uvicorn
        uvicorn.run(make_app(Queue()), host="127.0.0.1", port=args.port, log_level="warning")  # only this computer can reach it
        return
    owner = os.environ.get("CLAIMS_OWNER_URL")
    if not owner or not args.name:
        sys.exit("Give a name, and set CLAIMS_OWNER_URL to the address of the database first.")
    if args.what == "remove":
        print("Removed." if remove_key(owner, args.name) else "There is no key with this name.")
        return
    try:
        key = new_key(owner, args.name, args.per_day)
    except ValueError as e:
        sys.exit(str(e))
    print(f"The key for {args.name}, {args.per_day} questions a day. It is not shown again:\n{key}")


if __name__ == "__main__":
    main()
