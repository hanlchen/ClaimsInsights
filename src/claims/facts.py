"""Turn checked results into numbered facts, and check that an answer uses nothing else.

The writer refers to a number as [F3] and this code puts the number in. If it types a number instead, that is
accepted only when it is exactly the text of a fact. Any other digit is refused, so a made-up number cannot
reach the user.
"""

import math
import re
from collections import defaultdict
from dataclasses import dataclass
from itertools import pairwise

from claims.plan import Catalog, Filter
from claims.checks import GroupSize, group_label

MAX_FACTS = 60


@dataclass
class Fact:
    id: str
    meaning: str
    text: str
    direction: int = 0  # +1 up, -1 down, for changes
    groups: tuple[str, ...] = ()  # the groups this number belongs to, without the period


def show(value: float | None, unit: str) -> str:
    if value is None:
        return "no data"
    if unit == "percent":
        return f"{value:.2f}%"
    if unit.startswith("dollars"):
        return f"${value:,.2f}" if abs(value) < 10_000 else f"${value:,.0f}"
    if "per 1,000" in unit or unit == "days":
        return f"{value:,.1f}"
    if unit in ("number", "claims per member per year"):
        return f"{value:,.2f}"
    return f"{value:,.0f}"


@dataclass
class Scope:
    """What the written answer may mention: every period and filter used by the steps behind it."""
    years: list[int]
    filters: list[Filter]
    phrases: tuple[str, ...] = ()  # such as "top 3", when the user asked for it


@dataclass
class Measure:
    """One value column of a result: an approved metric or a custom calculation."""
    key: str
    name: str
    unit: str


def build(measures: list[Measure], group_by: list[str], rows: list[tuple], sizes: dict[tuple, GroupSize],
          first: int = 1, about: str = "", must_name: tuple[str, ...] = (), most: int = MAX_FACTS) -> list[Fact]:
    """about: the filters and period behind these numbers. must_name: what a sentence has to name besides the group,
    because another step holds the same measure for something else."""
    facts: list[Fact] = []
    n = len(group_by)

    timed = [i for i, g in enumerate(group_by) if g in ("year", "month")]

    def add(meaning, text, direction=0, key=()):
        if len(facts) < most:
            facts.append(Fact(f"F{first + len(facts)}", meaning + (f" ({about})" if about else ""), text, direction,
                              tuple(group_label(k) for k in key) + must_name))

    def groups(key):
        return tuple(k for i, k in enumerate(key) if i not in timed)

    def label(key):
        return ", ".join(group_label(k) for k in key) or "the result asked for"

    for i, m in enumerate(measures):
        values = {r[:n]: None if r[n + i] is None else float(r[n + i]) for r in rows}
        for key, value in values.items():
            add(f"{m.name}, {label(key)}", show(value, m.unit), 0, groups(key))

        if "year" in group_by:
            at = group_by.index("year")
            series = defaultdict(dict)
            for key, value in values.items():
                if value is not None:
                    series[key[:at] + key[at + 1:]][key[at]] = value
            for other, by_year in series.items():
                years = sorted(by_year)
                pairs = list(pairwise(years)) + ([(years[0], years[-1])] if len(years) > 2 else [])
                for a, b in pairs:
                    change = by_year[b] - by_year[a]
                    shown = show(abs(change), m.unit)
                    if m.unit == "percent":
                        shown = shown.rstrip("%") + " percentage points"
                    way = (change > 0) - (change < 0)
                    word = {1: "Increase", -1: "Decrease", 0: "No change"}[way]
                    where = f", {label(other)}" if other else ""
                    add(f"{word} in {m.name}{where}, {a} to {b}", shown, way, other)
                    if m.unit != "percent" and by_year[a]:
                        add(f"{word} in {m.name}{where}, {a} to {b}, as a percent",
                            f"{abs(100 * change / by_year[a]):.1f}%", way, other)
        if m.key == "denial_rate":
            for key in values:
                if s := sizes.get(tuple(group_label(k) for k in key)):
                    add(f"Number of denied claims, {label(key)}", f"{s.denied:,}", 0, groups(key))
                    add(f"Number of decided claims, {label(key)}", f"{s.claims:,}", 0, groups(key))
    return facts


def p_value(groups: list[tuple[int, int]]) -> float:
    """Chance of seeing differences this large if every group had the same rate. groups: (denied, decided)."""
    hits, total = sum(h for h, _ in groups), sum(n for _, n in groups)
    df = len(groups) - 1
    if df < 1 or hits in (0, total):
        return 1.0
    rate = hits / total
    x = sum((h - n * rate) ** 2 / (n * rate * (1 - rate)) for h, n in groups)
    q, k = (math.erfc(math.sqrt(x / 2)), 1) if df % 2 else (math.exp(-x / 2), 2)
    while k < df:
        q += math.exp(-x / 2 + (k / 2) * math.log(x / 2) - math.lgamma(k / 2 + 1)) if x else 0
        k += 2
    return q


def notes(catalog: Catalog, measures: list[Measure], group_by: list[str], sizes: dict[tuple, GroupSize]) -> list[str]:
    """Caveats worked out by code: small groups, chance, then the metric's own caveats."""
    found, rules = [], catalog.config["rules"]
    small = rules["small_group"]
    tiny = [", ".join(k) or "this result" for k, s in sizes.items()
            if s.is_small(small)]
    if tiny:
        limit = f"under {small['min_claims']} claims or {small['min_members']} members"
        totals = all(m.unit in ("dollars", "claims") for m in measures)
        found.append((f"Small groups, so treat them with care ({limit}): " if totals else f"Too small to rank ({limit}): ")
                     + ("; ".join(sorted(tiny)) if len(tiny) <= 8 else f"{len(tiny)} groups") + ".")
    if any(m.key == "denial_rate" for m in measures) and len(sizes) > 1:
        at = group_by.index("year") if "year" in group_by and len(group_by) > 1 else None
        sets = defaultdict(list)
        for k, s in sizes.items():
            if s.claims:
                sets[None if at is None else k[at]].append((s.denied, s.claims))
        chance = [y for y, groups in sets.items() if len(groups) > 1 and p_value(groups) >= 0.05]
        if chance:
            when = "" if at is None or len(chance) == len(sets) else f" ({', '.join(sorted(chance))})"
            found.append(rules["chance_note"]["text"].rstrip(".") + when + ".")
    for m in measures:
        found += [c for c in catalog.metrics.get(m.key, {}).get("caveats", []) if c not in found]
    return found


CAUSAL = re.compile(r"\b(caus\w+|because|due to|driven by|led to|result(ed|s)? (of|in|from)|thanks to)\b", re.I)
NUMBER_WORDS = re.compile(
    r"\b(two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|dozen|twenty|thirty|forty|fifty|hundred|thousand|"
    r"million|billion|half|halved|third|quarter|twice|double\w*|triple\w*)\b", re.I)
UP = re.compile(r"\b(up|more|rose|rise|risen|increas\w+|grew|grow\w*|higher|climb\w*)\b", re.I)
DOWN = re.compile(r"\b(down|less|fewer|fell|fall\w*|decreas\w+|declin\w+|drop\w*|lower|shr[aiu]nk\w*|reduc\w+)\b", re.I)


# Words that can come right before a number at the end of a sentence.
BEFORE_A_NUMBER = set("was were is are be by to of at with had has from and or only just about than paid cost averaged "
                      "averaging reached reaching totaled totaling for exactly nearly versus vs between rose fell up down "
                      "increased decreased dropped".split())


def link(text: str, facts: list[Fact]) -> str:
    """Replace typed numbers that are exactly a fact's text with that fact's ID."""
    known = {f.id: f.text for f in facts}
    done = []
    text = re.sub(r"\[(F\d+(?:\s*,\s*F\d+)+)\]", lambda m: " ".join(f"[{x.strip()}]" for x in m[1].split(",")), text)
    for sentence in re.split(r"(?<=[.!?])\s+", text):
        for f in sorted(facts, key=lambda f: len(f.text), reverse=True):
            typed = rf"(?<![\w$.,\[-]){re.escape(f.text)}(?![\w%]|[.,]\d)"
            if re.search(r"\d", f.text) and re.search(typed, sentence):
                # Typed and also cited, as in "it was $5.00 [F3]": keep one of the two.
                sentence = re.sub(r"\s*\(?\[(F\d+)\]\)?", lambda m: "" if known.get(m[1]) == f.text else m[0], sentence)
                sentence = re.sub(typed, f"[{f.id}]", sentence)
        # An ID tacked on the end like a footnote, as in "Texas was higher than Ohio [F3]."
        end = re.search(r"([\w'%-]*)\s*((?:\[F\d+\]\s*)+)([.!?]?)$", sentence)
        if end and end[1].lower() not in BEFORE_A_NUMBER and "," not in sentence[max(0, end.start(2) - 2):end.start(2)]:
            sentence = sentence[:end.start(2)].rstrip() + end[3]
        if re.search(r"\w", sentence):
            done.append(sentence)
    return " ".join(done)


# Other ways to write a group's name.
ALSO_CALLED = {
    "CA": "California", "FL": "Florida", "GA": "Georgia", "IL": "Illinois", "MI": "Michigan", "NC": "North Carolina",
    "NY": "New York", "OH": "Ohio", "PA": "Pennsylvania", "TX": "Texas",
    "F": "female|females|women|woman", "M": "male|males|men|man",
    "In-Network": "in network", "Out-of-Network": "out of network",
    "Institutional-IP": "inpatient", "Institutional-OP": "outpatient",
}


def names_group(sentence: str, group: str) -> bool:
    ways = [re.escape(group), re.escape(group).replace("_", r"[ _-]"), ALSO_CALLED.get(group, "")]
    flags = 0 if len(group) <= 2 else re.I  # "OH" and "M" only in capitals
    return any(w and re.search(rf"(?<!\w)(?:{w})(?!\w)", sentence, flags if w != ways[2] else re.I) for w in ways)


def problem_with(text: str, facts: list[Fact], plan: Scope, labels: list[str], need_fact: bool = True) -> str | None:
    """Why this text may not be shown, or None."""
    known = {f.id: f for f in facts}
    used = re.findall(r"\[(F\d+)\]", text)
    for u in used:
        if u not in known:
            return f"There is no fact {u}."
    rest = re.sub(r"\[F\d+\]", " ", text)
    # Allowed outside facts: years in the plan, the rate names, and group names that contain digits.
    allowed = [str(y) for y in plan.years] + ["1,000 members"]
    allowed += plan.phrases
    allowed += [x for x in labels if re.search(r"\d", x) and not (x.isdigit() and len(x) < 3)]  # codes such as a DRG
    if len(plan.years) == 3:
        allowed += ["three years"]
    for flt in plan.filters:  # the user's own cut-off, only in the form it was asked
        if flt.op != "in" and len(flt.values) == 1:
            v = flt.values[0]
            allowed += [f"at least {v}", f"{v} or more", f"{v}+"] if flt.op == "at_least" else [f"at most {v}", f"{v} or fewer"]
    for a in sorted(allowed, key=len, reverse=True):
        rest = re.sub(rf"(?<![\w$.,]){re.escape(a)}(?![\d%]|[.,]\d)", " ", rest)
    stray = re.search(r"\S*\d\S*", rest) or NUMBER_WORDS.search(rest)
    if stray:
        return f"Do not type the number {stray.group(0)!r}. Use a fact like [F1], or leave it out."
    if need_fact and not used:
        return "The answer field itself must give the main number, written like [F1]."
    if CAUSAL.search(rest):
        return f"Do not say or suggest a cause ({CAUSAL.search(rest).group(0)!r})."
    for sentence in re.split(r"(?<=[.!?])\s+", text):
        for u in re.findall(r"\[(F\d+)\]", sentence):
            for group in known[u].groups:
                if not names_group(sentence, group):
                    return f"{u} is the number for {group!r}. Name {group!r} in the same sentence, or use another fact."
        ways = {known[u].direction for u in re.findall(r"\[(F\d+)\]", sentence)} - {0}
        if ways == {1} and not UP.search(sentence):
            return "Say that the increase is an increase, for example 'rose by [F5]'."
        if ways == {-1} and not DOWN.search(sentence):
            return "Say that the decrease is a decrease, for example 'fell by [F5]'."
    return None


def fill(text: str, facts: list[Fact]) -> str:
    known = {f.id: f.text for f in facts}
    return re.sub(r"\[(F\d+)\]", lambda m: known[m.group(1)], text)
