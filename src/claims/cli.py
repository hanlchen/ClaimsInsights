"""Ask one question in the terminal: uv run claims-ask "your question" [--trace]"""

import argparse
import json
import sys

from claims.agents.graph import Answer, Asked, Assistant


def table(columns: list[str], rows: list[list[str]]) -> str:
    widths = [max(len(str(x)) for x in col) for col in zip(columns, *rows)]
    lines = ["  ".join(str(x).ljust(w) for x, w in zip(r, widths)).rstrip() for r in [columns, *rows]]
    return "\n".join([lines[0], "  ".join("-" * w for w in widths), *lines[1:]])


def render(a: Answer) -> str:
    out = (["CUSTOM CALCULATION (no approved definition)"] if a.route == "custom calculation" else []) + [a.text]
    if a.rows:
        out.append(table(a.columns, a.rows))
    if a.points:
        out.append("\n".join(f"- {p}" for p in a.points))
    if a.assumptions:
        out.append("Assumptions made\n" + "\n".join(f"- {x}" for x in a.assumptions))
    if a.caveats:
        out.append("Keep in mind\n" + "\n".join(f"- {c}" for c in a.caveats))
    if a.next_question:
        out.append(f"You could ask next: {a.next_question}")
    if a.sql:
        details = [f"Route: {a.route}"] + a.definitions + ([f"Claims used: {a.claims_used:,}"] if a.claims_used else [])
        details += [f"Checks: {'; '.join(f'{k}: {v}' for k, v in a.checks.items())}"] if a.checks else []
        out.append("How this was worked out\n" + "\n".join(details + [f"SQL: {a.sql}"]))
    out.append(f"({a.calls} model calls, ${a.dollars:.4f}, {a.seconds} s. Synthetic data.)")
    return "\n\n".join(out)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("question")
    p.add_argument("--trace", action="store_true", help="show what every step did")
    args = p.parse_args()
    try:
        assistant = Assistant()
    except FileNotFoundError as e:
        sys.exit(str(e))

    def progress(s):
        print(f"  {s}...", file=sys.stderr)

    a = assistant.ask(args.question, progress=progress)
    first = args.question
    while a.status == "clarify" and sys.stdin.isatty():
        print(a.text)
        reply = input("> ").strip()
        if not reply:
            break
        a = assistant.ask(reply, Asked(first, a.text, a.calls, a.dollars), progress)
    if args.trace:
        for t in a.trace:
            print(json.dumps(t, indent=2, default=str))
    print("\n" + render(a))


if __name__ == "__main__":
    main()
