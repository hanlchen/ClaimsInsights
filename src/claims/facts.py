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

from claims.plan import PLACE, Catalog, Filter
from claims.checks import GroupSize, group_label

MAX_FACTS = 60


@dataclass
class Fact:
    id: str
    meaning: str
    text: str
    direction: int = 0  # +1 up, -1 down, for changes
    groups: tuple[str, ...] = ()  # the groups this number belongs to, without the period
    covers: tuple[str, ...] | None = None  # the columns its step was split or filtered by. None: not known, as for custom SQL
    measure: str = ""  # the name of what it measures, so that two measures are not swapped
    small: bool = False  # a rate or average of a group too small to rank
    step: int = 0  # the step it comes from. Highest and lowest are judged within one step
    partial: bool = False  # from a ranking of something else, so groups that are not shown may have more
    say: str = ""  # a ready sentence with this fact, for the plain answer that code writes


def show(value: float | None, unit: str) -> str:
    if value is None:
        return "no data"
    if unit == "percent":
        return f"{value:.2f}%"
    if unit == "percentage points":
        return f"{value:.2f} percentage points"
    if unit.startswith("dollars"):
        return ("-" if value < 0 else "") + (f"${abs(value):,.2f}" if abs(value) < 10_000 else f"${abs(value):,.0f}")
    if "per 1,000" in unit or unit == "days":
        return f"{value:,.1f}"
    if unit in ("number", "claims per member per year"):
        return f"{value:,.0f}" if unit == "number" and value == int(value) else f"{value:,.2f}"
    return f"{value:,.0f}"


@dataclass
class Scope:
    """What the written answer may mention: every period and filter used by the steps behind it."""
    years: list[int]
    filters: list[Filter]
    named: tuple[tuple[str, str], ...] = ()  # column and value, for each group the user named, such as inpatient claims
    phrases: tuple[str, ...] = ()  # such as "top 3", when the user asked for it


@dataclass
class Measure:
    """One value column of a result: an approved metric or a custom calculation."""
    key: str
    name: str
    unit: str


def build(measures: list[Measure], group_by: list[str], rows: list[tuple], sizes: dict[tuple, GroupSize],
          first: int = 1, about: str = "", must_name: tuple[str, ...] = (), most: int = MAX_FACTS,
          rule: dict | None = None) -> list[Fact]:
    """about: the filters and period behind these numbers. must_name: what a sentence has to name besides the group,
    because another step holds the same measure for something else."""
    facts: list[Fact] = []
    n = len(group_by)

    timed = [i for i, g in enumerate(group_by) if g in ("year", "month")]

    def add(meaning, text, direction=0, key=(), measure=""):
        if len(facts) < most:
            facts.append(Fact(f"F{first + len(facts)}", meaning + (f" ({about})" if about else ""), text, direction,
                              tuple(group_label(k) for k in key) + must_name, measure=measure or m.name))

    def groups(key):
        return tuple(k for i, k in enumerate(key) if i not in timed)

    def label(key):
        words = [f"{g.split('_')[-1]} {k}" if isinstance(k, int) and g not in ("year", "month") else group_label(k) for g, k in zip(group_by, key)]
        return ", ".join(words) or "the result asked for"

    for i, m in enumerate(measures):
        values = {r[:n]: None if r[n + i] is None else float(r[n + i]) for r in rows}
        for key, value in values.items():
            size = sizes.get(tuple(group_label(k) for k in key))
            room = len(facts) < most
            small = bool(rule and size and size.is_small(rule) and groups(key)
                         and (m.unit in ("percent", "days") or " per " in m.unit))  # not for counts, such as one member's visits
            add(f"{m.name}, {label(key)}" + (" (TOO SMALL TO RANK: never call it highest or lowest)" if small else ""), show(value, m.unit), 0, groups(key))
            if small and room:
                facts[-1].small = True

        # When some groups are too small to rank, say which ones are first and last among the rest.
        plain = [f for f in facts if f.measure == m.name and f.direction == 0 and not f.small and f.groups]
        if any(f.small for f in facts) and not timed and len(plain) > 1:
            by_size = [f for f in plain if values.get(next(k for k in values if tuple(group_label(x) for x in k) == f.groups[:n])) is not None]
            by_size.sort(key=lambda f: values[next(k for k in values if tuple(group_label(x) for x in k) == f.groups[:n])])
            if len(by_size) > 1:
                by_size[-1].meaning += " (HIGHEST of the groups big enough to rank)"
                by_size[0].meaning += " (LOWEST of the groups big enough to rank)"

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
                    add(f"Number of denied claims, {label(key)}", f"{s.denied:,}", 0, groups(key), "Denied claims")
                    add(f"Number of decided claims, {label(key)}", f"{s.claims:,}", 0, groups(key), "Decided claims")
    return facts


MOST_PLAIN = 8  # numbers in a plain answer. The table always shows all of them


def plain_answer(steps: list[tuple[list[Fact], str, str, dict]]) -> str:
    """The answer in code's own plain words. Each step gives its facts, the name of its measure, its rank and who its providers are.
    It goes through the same check as the Writer's text."""
    said = []
    for facts, name, rank, who in steps:
        ready = [f.say for f in facts if f.say]
        level = [f for f in facts if not f.say and f.direction == 0 and not f.meaning.startswith("Provider ")]
        rows = [f for f in level if f.measure in ("", name) or (not rank and not f.meaning.startswith("Number of"))]
        if len(rows) > MOST_PLAIN and not rank:  # too many to read out, and the table has them all
            value = lambda f: float(re.sub(r"[^\d.\-]", "", f.text) or 0)
            big = sorted((f for f in rows if f.measure in ("", name) and not f.small and f.groups), key=value)
            label = lambda f: ", ".join(f.groups)
            if len(big) > 1:
                among = "Among the groups big enough to rank, " if any(f.small for f in rows) else ""
                said.append(f"{among}{label(big[-1])} had the highest {name.lower()}, at [{big[-1].id}]. {label(big[0])} had the lowest, at [{big[0].id}].")
                said += ready
                continue
        rows = rows[:MOST_PLAIN if len(rows) <= MOST_PLAIN else 3]
        for i, f in enumerate(rows):
            if any("LARGEST CONTRIBUTOR" in x.meaning for x in facts):
                break
            if rank and f.groups:
                p = who.get(f.groups[0])
                label = ", for ".join([f"Provider {p.npi} ({p.specialty}, {p.state})" if p else f.groups[0], *f.groups[1:]])
                also = "".join(f", and {x.measure.lower()} of [{x.id}]" for x in level
                               if x.groups == f.groups and x.measure not in ("", name) and not x.meaning.startswith("Number of"))
                said.append(f"{label} had the {rank} {name.lower()}, at [{f.id}]{also}." if i == 0 else f"{label} was next, at [{f.id}]{also}.")
            elif f.groups and (p := who.get(f.groups[0])):
                said.append(f"Provider {p.npi} ({p.specialty}, {p.state}) had {(f.measure or name).lower()} of [{f.id}].")
            else:
                said.append(f"{re.sub(r' [(](?:TOO SMALL|HIGHEST|LOWEST)[^)]*[)]', '', f.meaning)}: [{f.id}].")
        said += ready
    return " ".join(said)


SAY = {"F": "women", "M": "men", "In-Network": "in-network", "Out-of-Network": "out-of-network"}


def _biggest_changes(measures: list[Measure], at: int, rows: list[tuple], small: set) -> list[str]:
    """Which group rose and fell the most between two years, in amount and in percent."""
    said = []
    for i, m in enumerate(measures):
        value = {(r[1 - at], r[at]): float(r[2 + i]) for r in rows if r[2 + i] is not None and tuple(group_label(k) for k in r[:2]) not in small}
        years = sorted({y for _, y in value})
        for a, b in list(pairwise(years)) + ([(years[0], years[-1])] if len(years) > 2 else []):
            change = {g: value[g, b] - value[g, a] for g, y in value if y == a and (g, b) in value}
            percent = {g: 100 * c / value[g, a] for g, c in change.items() if value[g, a]}
            if len(change) < 2:
                continue
            for word, way in (("fell", -1), ("rose", 1)):
                kinds = [("percentage points", change)] if m.unit == "percent" else [("amount", change), ("percent", percent)]
                if tops := [(k, max(c, key=lambda g: way * c[g])) for k, c in kinds if c and max(way * v for v in c.values()) > 0]:
                    said.append(f"{m.name}, {a} to {b}: {word} the most in " + ", and in ".join(f"{k} for {group_label(g)}" for k, g in tops) + ".")
    return said


def comparisons(measures: list[Measure], group_by: list[str], rows: list[tuple], small: set = frozenset()) -> list[str]:
    """Which side is higher, for a table split two ways where one side has two values, such as men and women. Worked out here, so the Writer
    never has to read it off a table. small: groups too small to rank, which take no part."""
    if len(group_by) != 2:
        return []
    if "year" in group_by:
        return _biggest_changes(measures, group_by.index("year"), rows, small)
    said = []
    for i, m in enumerate(measures):
        for side in (0, 1):
            two, other = {r[side] for r in rows}, {r[1 - side] for r in rows}
            if len(two) != 2 or group_by[side] in ("year", "month") or not 1 < len(other) <= 12:
                continue
            a, b = sorted(two, key=str)
            value = {(r[1 - side], r[side]): float(r[2 + i]) for r in rows
                     if r[2 + i] is not None and tuple(group_label(k) for k in r[:2]) not in small}
            both = [o for o in dict.fromkeys(r[1 - side] for r in rows) if (o, a) in value and (o, b) in value]
            if not both:
                continue
            name = lambda x: SAY.get(group_label(x), group_label(x))
            same = [o for o in both if show(value[o, a], m.unit) == show(value[o, b], m.unit)]
            for x, y in ((a, b), (b, a)):
                if up := [group_label(o) for o in both if o not in same and value[o, x] > value[o, y]]:
                    said.append(f"{m.name} was higher for {name(x)} than {name(y)} in {'every group' if len(up) == len(both) == len(other) else ', '.join(up)}.")
            if same:
                said.append(f"{m.name} was the same for {name(a)} and {name(b)} in {', '.join(map(group_label, same))}.")
            if len(both) > 1 and len(same) < len(both):
                said.append(f"The widest gap was in {group_label(max(both, key=lambda o: abs(value[o, a] - value[o, b])))}.")
            break
    return said


def gap_facts(measure: Measure, rows: list[tuple], n: int, rank: str, first: int) -> list[Fact]:
    """For a ranking, or when just two groups are compared: how far the first is from the second."""
    if (not rank and len(rows) != 2) or n != 1 or len(rows) < 2 or not rows[1][n]:
        return []
    (a, x), (b, y) = [(group_label(r[0]), float(r[n])) for r in rows[:2]]
    way, word = ((x > y) - (x < y), "higher" if x > y else "lower")
    shown = show(abs(x - y), measure.unit)
    shown = shown.rstrip("%") + " percentage points" if measure.unit == "percent" else shown
    found = [Fact(f"F{first}", f"{measure.name}: {a} is {word} than {b} by", shown, way, (a, b), measure=measure.name)]
    found[0].say = f"{a} was [{found[0].id}] {word} than {b}."
    if measure.unit != "percent":
        found.append(Fact(f"F{first + 1}", f"{measure.name}: {a} is {word} than {b} by, as a percent", f"{abs(100 * (x / y - 1)):.1f}%", way, (a, b), measure=measure.name))
    return found


def provider_facts(everyone: dict, shown: list[str], first: int, most: int = 5) -> list[Fact]:
    """Each provider against its own specialty, and who has the most claims."""
    found: list[Fact] = []

    def add(npi, meaning, text, measure=""):
        p = everyone[npi]
        found.append(Fact(f"F{first + len(found)}", f"Provider {npi} ({p.specialty}, {p.state}): {meaning}", text, 0, (npi,), measure=measure))

    for npi in [x for x in shown if x in everyone][:most]:
        p = everyone[npi]
        add(npi, "medical claims, pended left out", f"{p.claims:,}")
        add(npi, "cost per claim", show(p.cost_per_claim, "dollars"), "Cost per claim")
        cost = found[-1]
        if p.specialty_providers > 1:
            add(npi, f"average cost per claim of all {p.specialty} providers, in every state", show(p.specialty_cost_per_claim, "dollars"), "Cost per claim")
            found[-1].say = f"Provider {npi} averaged [{cost.id}] per claim, against [{found[-1].id}] for all {p.specialty} providers in every state."
    if shown:
        lead = [p for p in everyone.values() if p.claims_rank == 1]
        for p in lead[:2]:
            add(p.npi, "HAS THE MOST CLAIMS of the providers covered" + (", tied" if len(lead) > 1 else ""), f"{p.claims:,}")
            found[-1].say = f"Provider {p.npi} ({p.specialty}, {p.state}) had the most claims, with [{found[-1].id}]."
    return found


def why_facts(splits: list, name: str, base: int, year: int, first: int) -> list[Fact]:
    """The change, what contributed to it, and the groups that changed most. The largest contributor comes first."""
    found: list[Fact] = []

    def add(meaning, value, groups):
        way = (value > 0) - (value < 0)
        found.append(Fact(f"F{first + len(found)}", f"{meaning}: {year} was {'higher' if way > 0 else 'lower'} than {base} by",
                          show(abs(value), "dollars"), way, groups))

    total = sum(s.new - s.old for s in splits)
    every = [(s, k, v) for s in splits for k, v in s.amounts.items()]
    several = len(splits) > 1
    top = max((x for x in every if x[2] * total > 0), key=lambda x: abs(x[2]), default=None)
    if top:
        add(f"LARGEST CONTRIBUTOR to the change, {top[0].part} {top[1]} ({WHAT[top[0].part][top[1]]})", top[2],
            (top[1], *([top[0].part] if several else [])))
    add(f"{name}, whole change", total, ())
    if total:
        way = "higher" if total > 0 else "lower"
        found[-1].say = f"{name} was [{found[-1].id}] {way} in {year} than in {base}."
        if top:
            part = f"{top[0].part} {top[1]}"
            found[-1].say += f" The largest contributor was {part} ({WHAT[top[0].part][top[1]]}), which made it [{found[0].id}] {way}."
    for s in splits:
        if several:
            add(f"{s.part.capitalize()} paid, whole change", s.new - s.old, (s.part,))
        for k, v in s.amounts.items():
            if top is None or (s, k) != top[:2]:
                add(f"Contribution of {s.part} {k} ({WHAT[s.part][k]})", v, (k, *([s.part] if several else [])))
        for g, v in s.groups[:2]:
            add(f"{s.part.capitalize()} paid for {g}, whole change", v, (g,))
    return found


WHAT = {
    "medical": {"volume": "number of claims", "mix": "share of claims in costlier claim types", "average cost": "average cost per claim within each claim type"},
    "pharmacy": {"volume": "number of prescriptions", "mix": "share of prescriptions in costlier drug classes",
                 "average cost": "average cost per prescription within each drug class"},
}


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


def notes(catalog: Catalog, measures: list[Measure], group_by: list[str], sizes: dict[tuple, GroupSize],
          compared: dict[tuple, GroupSize] | None = None) -> list[str]:
    """Caveats worked out by code: small groups, chance, then the metric's own caveats.
    compared: every group in the comparison. A ranking may show only some of them, and the chance test needs all."""
    found, rules = [], catalog.config["rules"]
    small = rules["small_group"]
    tiny = [", ".join(k) or "this result" for k, s in sizes.items()
            if s.is_small(small)]
    if tiny:
        limit = f"under {small['min_claims']} claims or {small['min_members']} members"
        totals = all(m.unit in ("dollars", "claims") for m in measures)
        alone = tiny == ["this result"]
        found.append((f"Based on few cases, so treat it with care ({limit}): " if alone else
                      f"Small groups, so treat them with care ({limit}): " if totals else f"Too small to rank ({limit}): ")
                     + ("; ".join(sorted(tiny)) if len(tiny) <= 8 else f"{len(tiny)} groups") + ".")
    if any(m.key == "denial_rate" for m in measures) and len(compared or sizes) > 1:
        at = group_by.index("year") if "year" in group_by and len(group_by) > 1 else None
        sets = defaultdict(list)
        for k, s in (compared or sizes).items():
            if s.claims:
                sets[None if at is None else k[at]].append((s.denied, s.claims))
        chance = [y for y, groups in sets.items() if len(groups) > 1 and p_value(groups) >= 0.05]
        if chance:
            when = "" if at is None or len(chance) == len(sets) else f" ({', '.join(sorted(chance))})"
            found.append(rules["chance_note"]["text"].rstrip(".") + when + ".")
    for m in measures:
        found += [c for c in catalog.metrics.get(m.key, {}).get("caveats", []) if c not in found]
    return found


CAUSAL = re.compile(r"\b(caus\w+|because|due to|drove|driv(?:es|ing|en)|led to|result(ed|s)? (of|in|from)|thanks to)\b", re.I)
NUMBER_WORDS = re.compile(
    r"\b(two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|dozen|twenty|thirty|forty|fifty|hundred|thousand|"
    r"million|billion|half|halved|third|quarter|twice|double\w*|triple\w*)\b", re.I)
UP = re.compile(r"\b(up|add(ed|ing|s)?|more|rose|rise|risen|increas\w+|grew|grow\w*|higher|climb\w*)\b", re.I)
DOWN = re.compile(r"\b(down|offset\w*|partly|less|fewer|fell|fall\w*|decreas\w+|declin\w+|drop\w*|lower|shr[aiu]nk\w*|reduc\w+)\b", re.I)


# Words that can come right before a number at the end of a sentence.
BEFORE_A_NUMBER = set("was were is are be by to of at with had has from and or only just about than paid cost averaged "
                      "averaging have having see sees saw average averages pay pays costs reached reaching totaled totaling for exactly nearly versus vs between rose fell up down "
                      "increased decreased dropped contributed contributing contributes represented representing represents accounted hit stood equaled reads read showed shows got gets added adding offset saving".split())


def _belongs(before: str, ids: list[str], facts: list[Fact]) -> bool:
    """Whether the number after these words is the number of the group they end with, such as "compared to women"."""
    f = next((f for f in facts if f.id == ids[0]), None)
    tail = " ".join(before.split()[-3:])
    if len(ids) != 1 or not f or f.direction or before.split()[-1:] and before.split()[-1].lower() in BEFORE_A_NUMBER:
        return False
    year = re.search(r"\b(20\d\d)$", tail)
    return any(names_group(tail, g) for g in f.groups) or bool(year and year[1] in f.meaning)


def link(text: str, facts: list[Fact]) -> str:
    """Replace typed numbers that are exactly a fact's text with that fact's ID."""
    known = {f.id: f.text for f in facts}
    done = []
    # A small count written as a word, such as "Six members", when exactly one fact has that number.
    for word, n in zip("two three four five six seven eight nine ten eleven twelve".split(), range(2, 13)):
        same = [f for f in facts if f.text == str(n)]
        if len(same) == 1 and f"[{same[0].id}]" not in text:
            text = re.sub(rf"\b{word}\b(?! (?:days?|years?|weeks?|months?)\b)", f"[{same[0].id}]", text, count=1, flags=re.I)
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
        if end and sentence[:end.start(2)].rstrip()[-1:] != "(" and _belongs(sentence[:end.start(2)], re.findall(r"F\d+", end[2]), facts):
            sentence = f"{sentence[:end.start(2)].rstrip()} ({end[2].strip()}){end[3]}"  # "than women [F9]" is the number for women
        elif end and end[1].lower() not in BEFORE_A_NUMBER and "," not in sentence[max(0, end.start(2) - 2):end.start(2)]:
            sentence = sentence[:end.start(2)].rstrip() + end[3]
        if re.search(r"\w", sentence):
            done.append(sentence)
    return " ".join(done)


# Other ways to write a group's name.
ALSO_CALLED = {
    "CA": "California|Californians?", "FL": "Florida|Floridians?", "GA": "Georgia", "IL": "Illinois", "MI": "Michigan", "NC": "North Carolina",
    "NY": "New York|New Yorkers?", "OH": "Ohio", "PA": "Pennsylvania", "TX": "Texas|Texans?",
    "F": "female|females|women|woman", "M": "male|males|men|man",
    "In-Network": "in network", "Out-of-Network": "out of network",
    "Institutional-IP": "inpatient", "Institutional-OP": "outpatient",
    "volume": "number of claims|number of prescriptions|(?:more|fewer) (?:medical |pharmacy )?(?:claims|prescriptions)(?! (?:in|for) )",
    "mix": "costlier|cheaper|(?:more|less) expensive|expensive drug classes|shift(?:ed)?",
    "average cost": "average (?:medical |pharmacy )?costs?|cost per (?:claim|prescription)|averages?",
    "medical": "medical care", "pharmacy": "prescriptions?|drugs?",
}


def names_group(sentence: str, group: str) -> bool:
    ways = [re.escape(group), re.escape(group).replace("_", r"[ _-]"), ALSO_CALLED.get(group, "")]
    flags = 0 if len(group) <= 2 else re.I  # "OH" and "M" only in capitals
    return any(w and re.search(rf"(?<!\w)(?:{w})(?!\w)", sentence, flags if w != ways[2] else re.I) for w in ways)


# Values that are also ordinary words. They count as named only in this form, so "specialty drugs" is not read as specialty pharmacies.
ONLY_AS = {("pharmacy_type", "Specialty"): r"specialty pharmac\w+", ("pharmacy_type", "Retail"): r"retail pharmac\w+|at retail",
           ("pos_description", "Home"): r"at home|home visits?", ("pos_description", "Office"): r"office visits?|in (?:an |the )?offices?",
           ("cpt_category", "Medicine"): r"medicine (?:claims|procedures|category)", ("provider_type", "Specialist"): r"specialists?"}


def named_groups(catalog: Catalog, text: str) -> list[tuple[str, str]]:
    """The groups a text names, such as Texas or inpatient, as column and value."""
    # A state is returned once, as "state". Whether it means the member's or the provider's is decided in Catalog.wrong_state.
    return [(c, v) for c, values in catalog.values.items() if c != "provider_state" for v in values
            if isinstance(v, str) and not v.isdigit()
            and (re.search(rf"\b(?:{ONLY_AS[c, v]})\b", text, re.I) if (c, v) in ONLY_AS else names_group(text, v))]


MOST = re.compile(r"\b(?:(?P<high>highest|largest|biggest|(?:the|has|had|have) most(?! (?:expensive|costly|common)))|(?P<low>lowest|smallest|fewest|the least(?! (?:expensive|costly))))\b"
                  r"(?! (?:gap|difference|drop|fall|rise|change|increase|decrease|contributor))", re.I)
MOST_CHANGED = re.compile(
    r"\b(?:(?P<low>smallest)|largest|biggest|greatest|steepest|sharpest|highest) (?:(?:overall|total|percentage|percent|dollar|yearly|annual) )?"
    r"(?P<way>drop|fall|decrease|decline|reduction|rise|increase|growth|change)\b"
    r"|\b(?P<verb>fell|dropped|decreased|declined|rose|increased|grew|changed) (?:the |by the )?(?:most|(?P<little>least))\b", re.I)
PERIOD = re.compile(r", (\d{4} to \d{4})(, as a percent)?")
CHANGED_BY = re.compile(r"\b(?:rose|fell|dropped|declined|increased|decreased|grew|went (?:up|down)|higher|lower) by \[(F\d+)\]", re.I)


def _not_the_biggest_change(sentence: str, facts: list[Fact]) -> list[str]:
    """ "The largest drop was in professional claims" when another group fell further between the same years."""
    known, found = {f.id: f for f in facts}, []
    marks = list(re.finditer(r"\[(F\d+)\]", sentence))
    for word in MOST_CHANGED.finditer(sentence):
        said = (word["way"] or word["verb"]).lower()
        ways = {0, 1, -1} if said.startswith("change") else {-1} if DOWN.fullmatch(said) else {1}
        near = [known[m[1]] for m in marks if m.start() > word.end()] + [known[m[1]] for m in reversed(marks) if m.end() < word.start()]
        near = [f for f in near if f.measure and f.groups]
        f = next((f for f in near if f.direction in ways and PERIOD.search(f.meaning)), None)
        if not near:
            continue
        kind = lambda x: PERIOD.search(x.meaning).groups()
        changes = [x for x in facts if x.step == near[0].step and x.measure == near[0].measure and x.groups and x.direction in ways and PERIOD.search(x.meaning)]
        size = lambda x: float(re.sub(r"[^\d.]", "", x.text) or 0)
        end = min if word["low"] or word["little"] else max
        tops = {k: end(size(x) for x in changes if kind(x) == k) for k in {kind(x) for x in changes}}
        # Without a number for the change itself, the group has to be first between the two years given, or else in any period.
        ends = " to ".join(sorted(y for x in near if x.groups == near[0].groups for y in re.findall(r", (\d{4})(?= \(|$)", x.meaning)))
        changes = [x for x in changes if kind(x)[0] == ends] or changes
        right = size(f) == tops[kind(f)] if f else not tops or any(x.groups == near[0].groups and size(x) == tops[kind(x)] for x in changes)
        if not right:
            found.append(f"{' '.join((f or near[0]).groups)} does not have the {word[0].strip().lower()}. Another group does.")
    return found


def _not_the_most(sentence: str, facts: list[Fact]) -> list[str]:
    """ "Had the most denied claims, with 50" when another group has 79. The number meant is the first one after the word, or the last before it."""
    known, found = {f.id: f for f in facts}, []
    marks = list(re.finditer(r"\[(F\d+)\]", sentence))
    for word in MOST.finditer(sentence):
        place = re.search(r"\b(second|third|fourth|fifth|next)[- ]$", sentence[:word.start()], re.I)  # "the second-highest"
        if re.search(r"\b(?:fell|dropped|decreased|declined|rose|increased|grew|changed) (?:by )?$", sentence[:word.start()], re.I):
            continue  # "fell the most" is about a change
        near = next((m for m in marks if m.start() > word.end()), None) or next((m for m in reversed(marks) if m.end() < word.start()), None)
        f = known[near[1]] if near else None
        if not f or f.direction or not f.measure or not f.groups or not f.meaning.startswith((f.measure, "Number of")):
            continue
        same = [x for x in facts if x.step == f.step and x.measure == f.measure and not x.direction and not x.small and x.groups and x.meaning.startswith((x.measure, "Number of"))]
        if len({x.groups for x in same}) < len(same):
            continue  # split by year too, so there is a highest for each year
        if f.partial:
            found.append(f"The ranking is not by {f.measure.lower()}, so do not say who has the most or least of it.")
            continue
        value = lambda x: float(re.sub(r"[^\d.\-]", "", x.text) or 0)
        order = sorted(set(map(value, same)), reverse=bool(word["high"]))
        if place:
            at = {"second": 1, "third": 2, "fourth": 3, "fifth": 4}.get(place[1].lower())
            if at is not None and order[at:at + 1] != [value(f)]:
                found.append(f"{f.id} is not the {place[1].lower()} {word[0].split()[-1].lower()} {f.measure.lower()}.")
            continue
        if value(f) != order[0]:
            found.append(f"{f.id} is not the {word[0].split()[-1].lower()} {f.measure.lower()}. Another group is.")
    return found


CUT_OFF = re.compile(r"\b(?:have|has|had|and|the|of|at|to|than|with|from|by|versus|vs|was|were|is|are|represented|compared|minus|for|in)\s*[.!?]$", re.I)
COMPARED = re.compile(r"\[(F\d+)\][^\[\]]{0,40}?\b(higher|more|above|greater|lower|less|fewer|below)\b(?: than)?[^\[\]]{0,30}?\[(F\d+)\]", re.I)
VAGUE = re.compile(r"\b(?:others?|rest|remaining)\b.*\b(?:between|rang\w+|within|lower|higher|similar|close)\b", re.I)
RANKS = re.compile(r"\b(highest|lowest|top|leads?|led|most|least|best|worst|first|last|ranged?|ranging|above all|followed by)\b", re.I)


# Words in the name of a calculation that say nothing about what it measures.
ORDINARY = set("of per the a an number and between in by for with from to than most least top bottom highest lowest first second third next "
               "provider providers doctor doctors state states member members group groups amount total".split())


def _swapped(sentence: str, facts: list[Fact]) -> list[str]:
    """Numbers told as another measure, as in "416 decided claims" when 416 were denied. Each number is matched with the
    words right after it, or else the last measure named before it. Only words that belong to one measure count."""
    words = {n: set(re.findall(r"[a-z]+", n.lower())) - ORDINARY for n in {f.measure for f in facts if f.measure}}
    own = {n: w - set().union(*(v for k, v in words.items() if k != n)) for n, w in words.items()}
    known, found = {f.id: f for f in facts}, []
    marks = list(re.finditer(r"\[(F\d+)\]", sentence))
    for i, mark in enumerate(marks):
        name = known[mark[1]].measure
        if not own.get(name):
            continue
        after = sentence[mark.end():marks[i + 1].start() if i + 1 < len(marks) else None]
        after = re.findall(r"[a-z]+", re.split(r"[.,;:()]|\band\b|\bout of\b", after)[0].lower())[:3]
        before = re.findall(r"[a-z]+", sentence[marks[i - 1].end() if i else 0:mark.start()].lower())
        told = next((n for w in after for n in own if w in own[n]), None)
        if not told and after and after[0].rstrip("s") in {w.rstrip("s") for w in words[name]}:
            continue  # "from 84 claims" is right for a claim count
        told = told or next((n for w in reversed(before) for n in own if w in own[n]), None)
        if told and told != name:
            found.append(f"{mark[1]} is {name!r}, not {told!r}.")
    return found


def problems_with(text: str, facts: list[Fact], plan: Scope, labels: list[str], need_fact: bool = True) -> list[str]:
    """Every reason this text may not be shown, so that one rewrite can fix them all."""
    known = {f.id: f for f in facts}
    used = re.findall(r"\[(F\d+)\]", text)
    if missing := [u for u in used if u not in known]:
        return [f"There is no fact {u}." for u in dict.fromkeys(missing)]
    found = []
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
    if stray := re.search(r"\S*\d\S*", rest) or NUMBER_WORDS.search(rest):
        found.append(f"Do not type the number {stray.group(0)!r}. Use a fact like [F1], or leave it out.")
    if need_fact and not used:
        found.append("The answer field itself must give the main number, written like [F1].")
    if cause := CAUSAL.search(rest):
        found.append(f"Do not say or suggest a cause ({cause.group(0)!r}). Only say how the numbers changed, and use 'contributed' only where a fact does.")
    if re.search(r"\]\s*(?:minus|plus|times|divided)\b|\b(?:minus|plus|times)\s*\[", text, re.I):
        found.append("Do not do arithmetic with facts. Use the fact that gives the difference, or leave it out.")
    last_provider = ""
    for sentence in re.split(r"(?<=[.!?])\s+", text):
        # "This provider" is clear when the sentence itself names none and the one before it named exactly one.
        here = set(re.findall(r"\b\d{10}\b", sentence))
        meant = last_provider if not here and re.search(r"\bthis provider\b", sentence, re.I) else ""
        last_provider = here.pop() if len(here) == 1 else meant
        for u in re.findall(r"\[(F\d+)\]", sentence):
            for group in known[u].groups:
                if group != meant and not names_group(sentence, group):
                    found.append(f"{u} is the number for {group!r}. Name {group!r} in the same sentence, or use another fact.")
        if "[F" not in sentence and VAGUE.search(sentence):
            found.append("Do not describe the other groups without their numbers. Leave that sentence out.")
        if "[F" not in sentence and re.search(r"\bnot (?:available|provided|included|shown|given|in the (?:data|results?))\b|\bno data\b", sentence, re.I):
            found.append("Do not say that something is missing. Code tells the user what could not be answered.")
        if sentence.count("(") != sentence.count(")") or CUT_OFF.search(sentence):
            found.append(f"This sentence is not complete: {sentence!r}. Finish it or leave it out.")
        for a, way, b in COMPARED.findall(sentence):
            if (known[a].measure, known[a].direction, known[b].direction) == (known[b].measure, 0, 0) and known[a].step == known[b].step:
                x, y = (float(re.sub(r"[^\d.\-]", "", known[u].text) or 0) for u in (a, b))
                if (x <= y) if re.search("higher|more|above|greater", way, re.I) else (x >= y):
                    found.append(f"{a} is not {way.lower()} than {b}. Check which one is larger.")
        used_here = [known[u] for u in re.findall(r"\[(F\d+)\]", sentence)]
        if RANKS.search(sentence) and (small := next((f for f in used_here if f.small), None)):
            found.append(f"{' '.join(small.groups)} is too small to rank, so do not call it highest or lowest. Rank only the groups that are not marked as too small.")
        # A provider is compared with its specialty everywhere, so that number must not be told as the one for a state.
        if any("in every state" in f.meaning for f in used_here) and (m := re.search(rf"\bproviders (?:in|from) (?!every|all)({PLACE})\b", sentence, re.I)):
            found.append(f"The comparison covers providers in every state, not only {m.group(1)}.")
        found += [f"{u} is an amount, not a change, so nothing rose or fell by it." for u in CHANGED_BY.findall(sentence) if not known[u].direction]
        found += _swapped(sentence, facts) + _not_the_most(sentence, facts) + _not_the_biggest_change(sentence, facts)
        # A number for all claims must not be told as the number for inpatient claims.
        for column, value in plan.named:
            wide = [u for u in re.findall(r"\[(F\d+)\]", sentence) if known[u].covers is not None and not {column, value} & set(known[u].covers)]
            if wide and names_group(sentence, value):
                found.append(f"{wide[0]} covers every {column.replace('_', ' ')}, not only {value!r}. Do not name {value!r} in that sentence.")
        ways = {known[u].direction for u in re.findall(r"\[(F\d+)\]", sentence)} - {0}
        if ways == {1} and not UP.search(sentence):
            found.append("Say that the increase is an increase, for example 'rose by [F5]'.")
        if ways == {-1} and not DOWN.search(sentence):
            found.append("Say that the decrease is a decrease, for example 'fell by [F5]'.")
    return list(dict.fromkeys(found))


def problem_with(text: str, facts: list[Fact], plan: Scope, labels: list[str], need_fact: bool = True) -> str | None:
    """Why this text may not be shown, or None."""
    return next(iter(problems_with(text, facts, plan, labels, need_fact)), None)


def fill(text: str, facts: list[Fact]) -> str:
    known = {f.id: f.text for f in facts}
    return re.sub(r"\[(F\d+)\]", lambda m: known[m.group(1)], text)
