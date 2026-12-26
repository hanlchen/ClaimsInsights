"""Which chart fits a result, if any. Plain data only, so any interface can draw it."""

import re
from dataclasses import dataclass

MOST_BARS, MOST_PAIRS, MOST_LINES = 15, 10, 3


@dataclass
class Chart:
    kind: str         # bars, pairs (two bars for each group), columns, lines, change
    title: str
    rows: list[dict]  # label, series, value, shown


def number(shown: str) -> float | None:
    """The number behind a shown value, such as -$1,200.50 or 13.2%."""
    digits = re.sub(r"[^\d.\-]", "", str(shown))
    try:
        return float(digits)
    except ValueError:
        return None


def words(name: str) -> str:
    return str(name).replace("_", " ")


def chart_for(step: dict) -> Chart | None:
    """step: one entry of Answer.steps. None when a chart would add nothing or would be too crowded."""
    n, columns, rows = step["groups"], step["columns"], step["rows"]
    if n == 0 or len(rows) < 2:
        return None
    # Between the groups and the values there can be details, such as a provider's specialty or a denial reason.
    details = 2 if columns[0].startswith("Provider") else 1 if "Reason" in columns else 0
    at = n + details
    if len(columns) <= at:
        return None
    values = [(r, number(r[at])) for r in rows]
    if any(v is None for _, v in values):
        return None
    title = columns[at][0].upper() + columns[at][1:]
    if columns[:2] == ["Part", "Contributor"]:
        return Chart("change", title, [{"label": f"{r[0]} {r[1]}".capitalize(), "series": "", "value": v, "shown": r[at]} for r, v in values if r[0] != "all"])
    small = step.get("small") or [False] * len(rows)
    label = lambda r, i: words(r[0]) + (f" ({r[1]})" if details == 2 else "") + (" (small group)" if small[i] else "")
    time = [i for i in range(n) if columns[i] in ("Year", "Month")]
    if n == 1:
        kind = "columns" if columns[0] == "Year" else "lines" if time else "bars"
        if kind == "bars" and len(rows) > MOST_BARS:
            return None
        return Chart(kind, f"{title} by {columns[0].lower()}" if columns[0] not in title else title,
                     [{"label": label(r, i), "series": "", "value": v, "shown": r[at]} for i, (r, v) in enumerate(values)])
    if n != 2 or len(time) > 1:
        return None
    kinds = [list(dict.fromkeys(r[i] for r in rows)) for i in (0, 1)]
    if time:
        side = 1 - time[0]
        kind = "lines"
        if len(kinds[side]) > MOST_LINES:  # too many lines, but two years fit as two bars for each group
            if len(kinds[time[0]]) != 2 or len(kinds[side]) > MOST_PAIRS:
                return None
            kind, side = "pairs", time[0]
    else:
        side = 1 if len(kinds[1]) == 2 else 0 if len(kinds[0]) == 2 else None
        if side is None or len(kinds[1 - side]) > MOST_PAIRS:
            return None
        kind = "pairs"
    said = [{"label": words(r[1 - side]), "series": {"F": "Women", "M": "Men"}.get(r[side], words(r[side])), "value": v,
             "shown": r[at] + (" (small group)" if small[i] else "")} for i, (r, v) in enumerate(values)]
    return Chart(kind, f"{title} by {columns[1 - side].lower()} and {columns[side].lower()}", said)
