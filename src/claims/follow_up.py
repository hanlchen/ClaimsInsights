"""Follow-up questions. The model writes the message out as a full question; code checks that only the part asked about changed."""

import re
from dataclasses import dataclass, field

from claims import facts as F
from claims.plan import YEARS, Catalog, Plan, Strict

SHORT = re.compile(r"^\s*(?:(?:ok|okay|so|then|now)[, ]+)*(?:(?:what|how) about\b|and\b|but\b|only\b|just\b|same\b|instead\b|why\s*\?*$|why (?:is|was|did) (?:that|it|this)\b)"
                   r"|\bonly\s*\??$|\binstead\s*\??$", re.I)
PERIOD = re.compile(r"\b(20\d\d|years?|all time|ever|combined|yearly|annual(?:ly)?|months?|monthly|quarters?|period|side by side)\b", re.I)
WIDER = re.compile(r"\b(all|every|everyone|everybody|any|each|overall|total|regardless|without|not just|drop|remove|by|per|across|which|other|rest)\b", re.I)
WHY = re.compile(r"\b(why|caus\w+|drove|driv\w+|explain)\b", re.I)
POINTS = re.compile(r"\b(it|its|that|this|they|their|them|there)\b", re.I)
FILLER = set("a about also and as but claims do does for from have how i in instead it just look looking me members much now of ok okay on only patients "
             "people please providers same show so tell that the then there these this those to what with year you".split())


class Restated(Strict):
    kind: str       # follow_up or new
    question: str


@dataclass
class Before:
    """The last question, how it was worked out, and what was answered."""
    question: str
    answer: str = ""
    rows: list = field(default_factory=list)
    requests: list = field(default_factory=list)   # the settings of each step used

    @property
    def years(self) -> list[int]:
        return self.requests[0]["years"] if self.requests else []


def _numbers(text: str) -> set[str]:
    return set(re.findall(r"\d+", text))


def problem(catalog: Catalog, said: str, reply: Restated, before: Before) -> str | None:
    """Why this full question does not say the same as the follow-up, or None."""
    if reply.kind not in ("follow_up", "new"):
        return "kind must be follow_up or new."
    if reply.kind == "new":
        return "This message is not complete by itself, so it is a follow_up." if SHORT.search(said) else None
    full = reply.question.strip()
    if not full:
        return "Write the full question."
    filters = " ".join(str(v) for r in before.requests for f in r["filters"] for v in f["values"])
    known = " ".join([said, before.question, before.answer, filters, " ".join(map(str, before.years)),
                      " ".join(str(c) for row in before.rows for c in row)])
    if extra := _numbers(full) - _numbers(known):
        return f"{sorted(extra)[0]!r} was not in the conversation."
    was, now = (F.named_groups(catalog, t) for t in (before.question, said))
    if extra := [v for c, v in F.named_groups(catalog, full) if (c, v) not in F.named_groups(catalog, known)]:
        return f"{extra[0]!r} was not in the conversation."
    if missing := [v for c, v in now if not F.names_group(full, v)]:
        return f"The user now asks about {missing[0]!r}, and the question does not say so."
    if not WIDER.search(said):
        for column, v in was:
            if column not in {c for c, _ in now} and not F.names_group(full, v):
                return f"The earlier question was about {v!r}, and the user did not change that. Keep it."
        for drug in {n for pair in catalog.brands.items() for n in pair}:
            if F.names_group(before.question, drug) and not F.names_group(full, drug) \
                    and not any(F.names_group(said, n) for pair in catalog.brands.items() for n in pair):
                return f"The earlier question was about {drug!r}, and the user did not change that. Keep it."
    if not before.years and PERIOD.search(full) and not PERIOD.search(f"{said} {before.question}"):
        return "Nobody has named a period yet, so do not add one."
    first = before.requests[0] if len(before.requests) == 1 else {}
    if first.get("rank") and first["top"] == 1 and before.rows and POINTS.search(said):
        found = str(before.rows[0][0])
        if not F.names_group(full, found):
            return f"The message points at {found!r}, which the answer found. Name it, and ask about its amount."
    if before.years and not PERIOD.search(full):
        return f"Say the period. The earlier question covered {', '.join(map(str, before.years))}."
    return None


def only_names_groups(catalog: Catalog, said: str) -> bool:
    """Whether a follow-up names nothing but groups or years, such as "What about Ohio?". Then nothing else may change."""
    rest = said
    named = F.named_groups(catalog, said)
    for _, v in named:
        for way in [re.escape(v), re.escape(v).replace("_", r"[ _-]"), F.ALSO_CALLED.get(v, "")]:
            rest = re.sub(rf"(?<!\w)(?:{way})(?!\w)", " ", rest, flags=0 if way == re.escape(v) and len(v) <= 2 else re.I) if way else rest
    years = re.findall(r"\b20\d\d\b", rest)
    words = re.findall(r"[a-z]+", re.sub(r"\b20\d\d\b|'s\b", " ", rest).lower())
    return bool(named or years) and not set(words) - FILLER


def changed_more(catalog: Catalog, said: str, before: Before, plan: Plan) -> str | None:
    """What a plan changes that the follow-up did not ask to change, or None. Looks at the first step only."""
    if not before.requests or plan.action not in ("run_step", "custom_sql"):
        return None
    old = before.requests[0]
    if not PERIOD.search(said) and not WHY.search(said) and plan.years and set(plan.years) != set(old["years"]):
        return f"The follow-up does not change the period. Keep years as {old['years']}."
    if len(before.requests) > 1 or not only_names_groups(catalog, said):
        return None
    named: dict[str, set] = {}
    for c, v in F.named_groups(catalog, said):
        named.setdefault(c, set()).add(v)
    had = {f["column"] for f in old["filters"]}
    if "state" in named and "provider_state" in had:
        named["provider_state"] = named.pop("state")
    years = sorted({int(y) for y in re.findall(r"\b20\d\d\b", said)} & set(YEARS)) or old["years"]
    wrong = []
    if sorted(plan.years) != sorted(years):
        wrong.append(f"years {years}")
    if plan.action != old["action"]:
        wrong.append(f"action {old['action']}")
    if plan.action == "run_step" and set(plan.metrics) != set(old["metrics"]):
        wrong.append(f"metrics {old['metrics']}")
    have = {(f.column, f.op): set(f.values) for f in plan.filters}
    for f in old["filters"]:
        if f["column"] not in named and have.get((f["column"], f["op"])) != set(f["values"]):
            wrong.append(f"the filter {f['column']} {f['op']} {f['values']}")
    if extra := {c for c, _ in have} - {f["column"] for f in old["filters"]} - named.keys() - {"provider_state"}:
        wrong.append(f"no filter on {' or '.join(sorted(extra))}")
    if plan.action == "run_step":
        for c, values in named.items():
            ways = [c, "provider_state"] if c == "state" else [c]
            if not any(have.get((w, "in")) == values for w in ways) and not any(w in plan.group_by for w in ways):
                wrong.append(f"a filter {c} in {sorted(values)}")
    single = {f.column for f in plan.filters if f.op != "in" or len(f.values) == 1} | ({"year"} if len(years) == 1 else set())
    groups = [g for g in old["group_by"] if g not in single]
    if groups and not set(groups) <= set(plan.group_by):
        wrong.append(f"group_by {groups}")
    if groups and old["rank"] and (plan.rank, plan.top) != (old["rank"], old["top"]):
        wrong.append(f"rank {old['rank']!r} and top {old['top']}")
    return f"The follow-up changes only what it names. The step must have: {'; '.join(wrong)}." if wrong else None
