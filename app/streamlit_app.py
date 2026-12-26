"""The chat page: uv run streamlit run app/streamlit_app.py

It only shows what Assistant.ask() returns. Every rule and check is in src/claims."""

import logging
import os
import re
from collections import Counter
from datetime import datetime, timedelta

import altair as alt
import streamlit as st

from claims import health
from claims.access import Visitor, visitor
from claims.agents.graph import Answer, Asked, Assistant
from claims.chart import Chart, chart_for
from claims.plan import PERIOD_QUESTION
from claims.runs import Runs

BLUE, ORANGE, AQUA, RED, INK, GRAY, LINE = "#257de0", "#f47230", "#00b894", "#ec4647", "#191919", "#666666", "#e7e7e7"
EXAMPLES = ["How many members had an inpatient stay in 2022?", "Which state had the highest medical cost in 2023?",
            "Why did pharmacy cost change from 2021 to 2022?"]
PERIODS = ["2021", "2022", "2023", "All three years combined", "Each year side by side"]


def plain(text: str) -> str:
    """Text for st.markdown, shown exactly as written: "$5 and $6" is not a formula, and data cannot add links or formatting."""
    return re.sub(r"([\\`*_{}\[\]()<>#+\-.!|~$:&])", r"\\\1", text).replace("\n", "  \n")


# ---------- charts ----------

def draw(c: Chart):
    data, order = alt.Data(values=c.rows), list(dict.fromkeys(r["label"] for r in c.rows))
    series = sorted({r["series"] for r in c.rows})
    tip = [alt.Tooltip("label:N", title=" "), *([alt.Tooltip("series:N", title=" ")] if len(series) > 1 else []), alt.Tooltip("shown:N", title="Value")]
    color = alt.Color("series:N", scale=alt.Scale(domain=series, range=[BLUE, ORANGE, AQUA][:len(series)]), legend=alt.Legend(title=None, orient="top")) \
        if len(series) > 1 else alt.value(BLUE)
    base = alt.Chart(data, title=alt.Title(c.title, anchor="start", fontSize=14, fontWeight=600, color=INK))
    room = alt.Scale(domain=span(c))
    if c.kind in ("columns", "lines"):
        x = alt.X("label:N", sort=order, title=None, axis=alt.Axis(labelAngle=0, labelOverlap=True))
        if c.kind == "columns":
            marks = base.encode(x=x, y=alt.Y("value:Q", title=None, axis=None, scale=room), tooltip=tip)
            drawn = marks.mark_bar(size=24, cornerRadiusEnd=4, color=BLUE) + marks.mark_text(dy=-8, color=INK).encode(text="shown:N")
        else:
            drawn = base.mark_line(strokeWidth=2, point=alt.OverlayMarkDef(size=64, filled=True)).encode(
                x=x, y=alt.Y("value:Q", title=None, scale=room, axis=alt.Axis(tickCount=4, labelExpr=signs(c))), color=color, tooltip=tip)
        height = 240
    else:
        y = alt.Y("label:N", sort=order, title=None, axis=alt.Axis(labelLimit=260, domain=c.kind != "change"))
        x = alt.X("value:Q", title=None, axis=None, scale=room)
        marks = base.encode(x=x, y=y, tooltip=tip)
        if c.kind == "pairs":
            marks = marks.encode(yOffset=alt.YOffset("series:N", sort=series, scale=alt.Scale(paddingInner=0.12)))
            bars, height = marks.mark_bar(size=14, cornerRadiusEnd=4).encode(color=color), 40 * len(order) + 40
        elif c.kind == "change":
            bars = marks.mark_bar(size=20, cornerRadiusEnd=4).encode(color=alt.condition("datum.value < 0", alt.value(BLUE), alt.value(RED)))
            height = 32 * len(order)
        else:
            bars, height = marks.mark_bar(size=20, cornerRadiusEnd=4, color=BLUE), 32 * len(order)
        up, down = marks.transform_filter("datum.value >= 0"), marks.transform_filter("datum.value < 0")
        drawn = bars + up.mark_text(align="left", dx=5, color=INK).encode(text="shown:N") + down.mark_text(align="right", dx=-5, color=INK).encode(text="shown:N")
        if c.kind == "change":
            drawn += alt.Chart(alt.Data(values=[{"zero": 0}])).mark_rule(color="#c2c2c2").encode(x="zero:Q")
    drawn = drawn.properties(height=height + 30).configure(font="Source Sans, sans-serif").configure_view(stroke=None).configure_text(
        fontSize=12).configure_axis(gridColor=LINE, domainColor="#c2c2c2", ticks=False, labelColor=GRAY, labelFontSize=12, labelPadding=6)
    st.altair_chart(drawn, width="stretch", theme=None, alt=f"{c.title}: " + "; ".join(f"{r['label']} {r['series']} {r['shown']}" for r in c.rows))


def span(c: Chart) -> list[float]:
    """The axis always holds 0, with room at the ends for the numbers."""
    low, high = min(0.0, *(r["value"] for r in c.rows)), max(0.0, *(r["value"] for r in c.rows))
    extra = (high - low or 1) * 0.18
    return [low - extra if low < 0 else 0, high + extra if high > 0 else 0]


def signs(c: Chart) -> str:
    """Axis numbers in the same form as the values: $2,000,000, 12% or 2,000."""
    shown = c.rows[0]["shown"]
    return "'$' + datum.label" if "$" in shown else "datum.label + '%'" if "%" in shown else "datum.label"


# ---------- one answer ----------

def show_step(x: dict, title: str = ""):
    if title:
        st.markdown(f"**{plain(title)}**")
    if chart := chart_for(x):
        draw(chart)
    if len(x["rows"]) > 1 or len(x["columns"]) > 1:
        names = [c[0].upper() + c[1:] for c in x["columns"]]
        rows = [dict(zip(names, r)) | ({"Note": "Too small to rank" if s else ""} if any(x["small"]) else {})
                for r, s in zip(x["rows"], x["small"] or [False] * len(x["rows"]))]
        st.dataframe(rows, hide_index=True)


def show(a: Answer, number: int, last: bool):
    many = len(a.steps) > 1
    if a.read_as:
        st.caption(f"I read this as: {plain(a.read_as)}")
    custom = [x for x in a.steps if x["route"] == "custom calculation"]
    if custom:
        approved = all(x["checks"].get("claim statuses", "").startswith("as the approved") for x in custom)
        st.caption(f"**Custom calculation** ({'approved definition, for a group you chose' if approved else 'no approved definition'})")
    (st.warning if a.status in ("stopped", "unverified") else st.markdown)(plain(a.text))
    for text in a.unanswered:
        st.info(plain(text))
    if a.points:
        st.markdown("\n".join(f"- {plain(p)}" for p in a.points))
    for i, x in enumerate(a.steps, 1):
        show_step(x, f"Step {i}: {x['reason']}" + (f" ({x['about']})" if x["about"] else "") if many else "")
    assumed = [f"{f'Step {i}: ' if many else ''}{t}" for i, x in enumerate(a.steps, 1) for t in x["assumptions"]]
    for title, lines in (("Assumptions made", assumed), ("Keep in mind", a.caveats)):
        if lines:
            st.markdown(f"**{title}**\n" + "\n".join(f"- {plain(t)}" for t in lines))
    if a.steps or a.sql:
        with st.expander("How this was worked out"):
            for i, x in enumerate(a.steps or [{"route": a.route, "definitions": [], "claims_used": 0, "checks": {}, "sql": a.sql}], 1):
                st.markdown((f"**Step {i}**  \n" if many else "") + f"Route: {plain(x['route'] or 'last query tried')}")
                for d in x["definitions"]:
                    st.markdown(plain(d))
                if x["claims_used"]:
                    st.markdown(f"Claims used: {x['claims_used']:,}")
                if x["checks"]:
                    st.markdown("Checks\n" + "\n".join(f"- {plain(f'{k}: {v}')}" for k, v in x["checks"].items()))
                st.code(x["sql"], language="sql", wrap_lines=True)
            st.caption(plain(f"{a.calls} model calls, ${a.dollars:.4f}, {a.seconds} seconds"))
    if a.run_id and a.status != "clarify":
        report(a.run_id)
    buttons = st.empty()  # emptied at once when the next question starts
    if last and a.status == "clarify" and PERIOD_QUESTION in a.text:
        for column, period in zip(buttons.columns([1, 1, 1, 2.4, 2.4]), PERIODS):
            column.button(period, key=f"period-{number}-{period}", on_click=say, args=(period,), width="stretch")
    elif last and a.next_question:
        buttons.button(f"Ask next: {plain(a.next_question)}", key=f"next-{number}", on_click=say, args=(a.next_question,))


def report(run_id: str):
    """Let the user say that an answer looks wrong. It goes to the monitoring page."""
    s = st.session_state
    sent = s.setdefault("reported", set())
    if run_id in sent:
        st.caption("Reported. Thank you.")
        return
    with st.popover("Looks wrong", icon=":material/flag:"):
        note = st.text_input("What looks wrong?", key=f"note-{run_id}", max_chars=500)
        if st.button("Send", key=f"send-{run_id}"):
            s.assistant.runs.report(run_id, note, s.assistant.who)
            sent.add(run_id)
            st.rerun()


# ---------- the page ----------

@st.cache_resource
def answers_given() -> dict:
    """Answers to questions asked before, on the same data. Shared by everyone, because everyone sees the same data."""
    return {}


def say(text: str):
    st.session_state.said = text


def start_again():
    for key in ("turns", "before", "asked", "said"):
        st.session_state.pop(key, None)


def go_to_newest(number: int):
    """Bring the newest question to the top of the screen. The script is fixed text: nothing typed or read from data goes in it."""
    st.html(f"""<script>/* {int(number)} */ [200, 800].forEach(wait => setTimeout(() => [...document.querySelectorAll('[data-testid="stChatMessage"]')]
        .filter(m => m.querySelector('[data-testid="stChatMessageAvatarUser"]')).at(-1)?.scrollIntoView({{block: "start"}}), wait))</script>""",
            unsafe_allow_javascript=True)


def over_limit() -> str:
    """Why this question may not be asked, or nothing. "New conversation" does not start the count again."""
    s = st.session_state
    if s.visitor.who == "local":
        return ""
    limits, s.count = s.assistant.limits, s.get("count", 0) + 1
    if s.count > limits["questions_per_visit"]:
        return f"This demo answers {limits['questions_per_visit']} questions per visit, and you have used them. Thank you for trying it."
    try:
        if s.assistant.runs.today() >= limits["questions_per_day"]:
            return "This demo has answered its questions for today. Please come back tomorrow."
    except Exception:
        logging.exception("The day's questions cannot be counted")
        return "The app cannot answer right now. Please try again in a few minutes."
    return ""


def answer(said: str) -> Answer:
    """Ask, keeping what a reply or a follow-up needs."""
    s = st.session_state
    if not s.get("asked") and (why := over_limit()):  # a reply to the app's own question is free
        return Answer("stopped", why)
    with st.status("Working on it", expanded=False) as status:
        try:
            a = s.assistant.ask(said, s.get("asked"), lambda now: status.update(label=now), None if s.get("asked") else s.get("before"),
                                answers_given())
        except Exception:
            logging.exception("The question could not be answered")
            a = Answer("stopped", "Something went wrong, so I have no answer. Please try again or ask it another way.")
        status.update(label=f"Done in {a.seconds:.0f} seconds", state="error" if a.status == "stopped" else "complete")
    s.asked = Asked(a.question, a.text, a.calls, a.dollars) if a.status == "clarify" and a.question else None
    if a.status not in ("clarify", "stopped"):
        s.before = a.before()
    return a


def chat():
    s = st.session_state
    try:
        if "assistant" not in s:
            s.assistant = Assistant(who=s.visitor.who)
    except FileNotFoundError:
        st.error("The claims database has not been built yet. In the Terminal, run: uv run claims-build")
        st.stop()
    s.setdefault("turns", [])

    with st.sidebar:
        st.button("New conversation", on_click=start_again, width="stretch")
        st.markdown("**About the data**\n\nAll of it is synthetic: 500 made-up members, 2021 to 2023. It says nothing about real patients or costs.")
        st.markdown("Data: [HLT-008 sample](https://huggingface.co/datasets/xpertsystems/hlt008-sample) by XpertSystems.ai, "
                    "[CC-BY-NC-4.0](https://creativecommons.org/licenses/by-nc/4.0/), non-commercial use only.")
        st.caption("Answers are written by AI. Code checks every number against the query results, but the wording can still be wrong. "
                   "Compare it with the table.")

    st.title("Claims Insights")
    st.caption("Ask about healthcare claims in plain English. Synthetic data, 2021 to 2023.")
    typed = st.chat_input("Reply" if s.get("asked") else "Ask a question or a follow-up", max_chars=1000, submit_mode="disable")
    said = typed or s.pop("said", None)
    examples = st.empty()
    if not s.turns and not said:
        with examples.container():
            for q in EXAMPLES:
                st.button(q, on_click=say, args=(q,))
    for i, (q, a) in enumerate(s.turns):
        with st.chat_message("user"):
            st.markdown(plain(q))
        with st.chat_message("assistant"):
            show(a, i, last=i == len(s.turns) - 1 and not said)
    if s.turns and not said:
        go_to_newest(2 * len(s.turns) - 1)
    if said:
        with st.chat_message("user"):
            st.markdown(plain(said))
        go_to_newest(2 * len(s.turns))
        with st.chat_message("assistant"):
            s.turns.append((said, answer(said)))
        st.rerun()


# ---------- monitoring, for admins ----------

def monitoring():
    st.title("Monitoring")
    try:
        runs, reports = Runs().since(7)
    except Exception:
        logging.exception("The run log cannot be read")
        st.error("The run log cannot be read.")
        return
    found = health.checks()
    for c in found:
        if not c.ok:
            st.error(plain(f"{c.name}: {c.says}"))
    if all(c.ok for c in found):
        st.success("All checks pass.")
    today = datetime.now().astimezone().date()
    day = lambda r: datetime.fromisoformat(r["at"]).astimezone().date()
    times = sorted(r["seconds"] for r in runs if r["status"] == "answered" and r["model_calls"])
    failed = [r for r in runs if r["status"] in health.FAILED]
    st.markdown("**Last 7 days**")
    for column, (name, value) in zip(st.columns(4), (("Questions", f"{len(runs)}"), ("Failed", f"{len(failed)}"),
                                                    ("Middle answer time", f"{times[len(times) // 2]:.0f} s" if times else "none"),
                                                    ("Model cost", f"${sum(r['dollars'] for r in runs):.2f}"))):
        column.metric(name, value)
    if runs:
        count = Counter(map(day, runs))
        days = [today - timedelta(days=n) for n in range(6, -1, -1)]
        draw(Chart("columns", "Questions a day", [{"label": f"{d:%b} {d.day}", "series": "", "value": count[d], "shown": f"{count[d]}"} for d in days]))
    said = {}
    for r in reports:
        said.setdefault(r["run_id"], []).append(r["note"] or "no note")
    st.markdown("**Look at these**")
    look = [r for r in reversed(runs) if r["id"] in said or r in failed][:30]
    if not look:
        st.caption("No question failed and none was reported.")
    for r in look:
        with st.expander(plain(f"{datetime.fromisoformat(r['at']).astimezone():%b %d %H:%M} {'reported' if r['id'] in said else r['status']}: {r['question'][:90]}")):
            for note in said.get(r["id"], []):
                st.info(plain(f"Reported: {note}"))
            st.markdown(plain(r["text"]))
            for x in r["steps"]:
                st.code(x["sql"], language="sql", wrap_lines=True)
            st.caption(plain(f"{r['calls']} model calls, ${r['dollars']:.4f}, {r['seconds']} seconds, data version {r.get('data_version')}"))


# ---------- who may come in ----------

def let_in() -> Visitor:
    try:
        secrets = {k: st.secrets[k] for k in ("auth", "people") if k in st.secrets}
    except FileNotFoundError:
        secrets = {}
    v = visitor(secrets, st.user.to_dict() if secrets.get("auth") else {}, os.environ.get("CLAIMS_DATABASE_URL"))
    if not v.may_ask:
        st.title("Claims Insights")
        if v.problem == "sign_in":
            st.write("Sign in to ask questions.")
            st.button("Sign in", on_click=st.login, type="primary")
        elif v.problem == "not_allowed":
            st.error("This account has not been invited. Ask the owner of this page for access.")
            st.button("Sign in with another account", on_click=st.logout)
        else:
            st.error("Sign-in has not been set up, so this page is closed.")
        st.stop()
    if secrets.get("auth"):
        st.sidebar.button("Sign out", on_click=st.logout, width="stretch")
    return v


st.set_page_config(page_title="Claims Insights", page_icon=":material/query_stats:", layout="centered")
st.session_state.visitor = let_in()
pages = [st.Page(chat, title="Ask", icon=":material/chat:", default=True)]
if st.session_state.visitor.admin:
    pages.append(st.Page(monitoring, title="Monitoring", icon=":material/monitor_heart:"))
st.navigation(pages, position="sidebar" if len(pages) > 1 else "hidden").run()
