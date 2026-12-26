"""Ask one question in the terminal: uv run claims-ask "your question" [--trace]"""

import argparse
import json
import sys

from claims.agents.graph import Answer, Asked, Assistant


def table(columns: list[str], rows: list[list[str]]) -> str:
    widths = [max(len(str(x)) for x in col) for col in zip(columns, *rows)]
    lines = ["  ".join(str(x).ljust(w) for x, w in zip(r, widths)).rstrip() for r in [columns, *rows]]
    return "\n".join([lines[0], "  ".join("-" * w for w in widths), *lines[1:]])


def how(step: dict) -> str:
    lines = [f"Route: {step['route']}"] + step["definitions"]
    both = "fact_medical_claim" in step["sql"] and "fact_pharmacy_claim" in step["sql"]
    lines += [f"Claims used: {step['claims_used']:,}{' (medical claims and prescriptions)' if both else ''}"] if step["claims_used"] else []
    lines += [f"Checks: {'; '.join(f'{k}: {v}' for k, v in step['checks'].items())}"] if step["checks"] else []
    return "\n".join(lines + [f"SQL: {step['sql']}"])


def render(a: Answer) -> str:
    many = len(a.steps) > 1
    custom = [i for i, x in enumerate(a.steps, 1) if x["route"] == "custom calculation"]
    out = []
    if custom:
        where = f" in step {' and '.join(map(str, custom))}" if many else ""
        free = [i for i in custom if not a.steps[i - 1]["checks"].get("claim statuses", "").startswith("as the approved")]
        out.append(f"CUSTOM CALCULATION{where} ({'no approved definition' if free else 'approved definition, for a group you chose'})")
    if a.read_as:
        out.insert(0, f"I read this as: {a.read_as}")
    out += [a.text] + a.unanswered
    if a.points:
        out.append("\n".join(f"- {p}" for p in a.points))
    for i, x in enumerate(a.steps, 1):
        title = f"Step {i}: {x['reason']}{' (' + x['about'] + ')' if x['about'] else ''}\n" if many else ""
        out.append(title + table(x["columns"], x["rows"]))
    if found := [f"- {f'Step {i}: ' if many else ''}{t}" for i, x in enumerate(a.steps, 1) for t in x["assumptions"]]:
        out.append("Assumptions made\n" + "\n".join(found))
    if a.caveats:
        out.append("Keep in mind\n" + "\n".join(f"- {c}" for c in a.caveats))
    if a.next_question:
        out.append(f"You could ask next: {a.next_question}")
    if a.steps:
        out.append("How this was worked out\n" + "\n\n".join((f"Step {i}\n" if many else "") + how(x) for i, x in enumerate(a.steps, 1)))
    elif a.sql:
        out.append(f"Last query tried\nSQL: {a.sql}")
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

    question, before = args.question, None
    while question:
        a = assistant.ask(question, progress=progress, before=before)
        while a.status == "clarify" and sys.stdin.isatty():
            print(a.text)
            reply = input("> ").strip()
            if not reply:
                break
            a = assistant.ask(reply, Asked(a.question, a.text, a.calls, a.dollars), progress)
        if args.trace:
            for t in a.trace:
                print(json.dumps(t, indent=2, default=str))
        print("\n" + render(a))
        if a.status == "stopped" or not sys.stdin.isatty():
            break
        before = a.before() if a.status != "clarify" else before
        question = input("\nAsk a follow-up or a new question, or press Enter to finish\n> ").strip()


if __name__ == "__main__":
    main()
