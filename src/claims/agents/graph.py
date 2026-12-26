"""The agent graph and its single entry point, Assistant.ask()."""

import json
import logging
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Callable, Literal, TypedDict

os.environ["LANGSMITH_TRACING"] = os.environ["LANGCHAIN_TRACING_V2"] = "false"  # nothing leaves the machine

import yaml  # noqa: E402
from langgraph.graph import END, START, StateGraph  # noqa: E402

from claims import facts as F, follow_up  # noqa: E402
from claims import approved, checks, metrics, providers, why  # noqa: E402
from claims.agents import prompts  # noqa: E402
from claims.agents.model import BedrockModel, LimitReached, ModelFailed, Usage, load_config  # noqa: E402
from claims.build_sql import grouped, metric_sql  # noqa: E402
from claims.ledger import LedgerError, OverBudget  # noqa: E402
from claims.lineage import CannotTrace, claims_behind  # noqa: E402
from claims.runs import RUN_LOG, Runs  # noqa: E402
from claims.follow_up import Before, Restated  # noqa: E402
from claims.plan import CHANGES, DATA_RULES, FUTURE, JUDGMENT, MONEY_WORDS, PERIOD_QUESTION, WHY, YEARS, Catalog, Part, Plan, Strict  # noqa: E402
from claims.safety.database import Database, QueryFailed, Result  # noqa: E402
from claims.safety.sql_guard import UnsafeSQL, check, without_spare_bracket, views_used, without_order  # noqa: E402

MAX_RETRIES = 2
NOTHING = "Nothing in the data matches all of these conditions together, although each one matches something by itself."
WITHIN_DAYS = re.compile(r"\bwithin (\d+|a|one|two|three|seven|ten|thirty) (days?|weeks?)\b", re.I)
ASKS_CAUSE = re.compile(r"\b(why|caus\w+|drove|driv(es|ing|en|ers?))\b", re.I)
COUNT_WORDS = "two|three|four|five|six|seven|eight|nine|ten"
KEEP_FOR_WRITER = 2  # model calls held back, so a long question can still be answered with what it has
MAX_QUESTION = 1000
SEVERAL = re.compile(r"\b(?:which|what)(?: are the| were the)?\s+(?:[\w-]+\s+){0,2}?(?:specialties|states|providers|drugs|medications|classes|types|codes|reasons|"
                     r"members|claims|plans|groups|bands|categories|months)\b(?!\s+(?:has|is|was|had)\b)", re.I)
KEPT = {"action", "metrics", "custom_request", "years", "group_by", "filters", "rank", "top", "base_year"}  # what a follow-up starts from


CHANGED = re.compile(r"\b(?:chang(?:e|ed|es|ing)|trend\w*|rose|risen|rise|fell|fallen|fall|dropp?(?:ed)?|gr[eo]wn?|increas(?:e|ed)|decreas(?:e|ed)|declined?|year over year|over time)\b", re.I)
TOGETHER = re.compile(r"\b(?:combined|together|in total|altogether)\b", re.I)


AHEAD = ThreadPoolExecutor(max_workers=50, thread_name_prefix="writer")
KEEP_ANSWERS = 200
NO_MONEY = "The budget for the AI model has been used up, so I cannot answer new questions for now."
BUSY = "The AI model cannot be reached right now, so I have no answer. Please try again in a minute."


class SQLReply(Strict):
    sql: str
    name: str
    unit: Literal["percent", "dollars", "days", "claims", "members", "number"]
    kind: Literal["total", "average", "rate"]
    assumptions: list[str]
    approved_metric: str


class NothingFound(Exception):
    """The query is sound and there is nothing to find."""


class CheckReply(Strict):
    reason: str
    passes: bool


class WriterReply(Strict):
    answer: str
    points: list[str]
    next_question: str


@dataclass
class Step:
    """One data step that has been run. problem says why it has no result."""
    number: int
    plan: Plan
    route: str            # approved metric, part of an approved rate, custom calculation
    sql: str = ""
    problem: str = ""
    result: Result | None = None
    measures: list = field(default_factory=list)
    sizes: dict = field(default_factory=dict)
    checks: dict = field(default_factory=dict)
    assumptions: list = field(default_factory=list)
    splits: list = field(default_factory=list)     # for a "why" step
    providers: dict = field(default_factory=dict)  # for a step grouped by provider
    meanings: dict = field(default_factory=dict)   # for a step grouped by denial code: what each code means
    compared: dict = field(default_factory=dict)   # the size of every group compared, also those a ranking does not show
    approved: str = ""                             # the approved metric a custom query works out, with its own formula
    shown: Result | None = None                    # what the last refused query returned, for the retry

    @property
    def is_why(self) -> bool:
        return self.plan.metrics[:1] != [] and self.plan.metrics[0] in CHANGES

    @property
    def groups(self) -> list[str]:
        """The columns before the values."""
        return ["part", "contributor"] if self.is_why else self.plan.group_by

    @property
    def about(self) -> str:
        """The filters and period, in words."""
        words = [f"{f.column.replace('_', ' ')} {' or '.join(f.values)}" if f.op == "in" else
                 f"{f.column.replace('_', ' ')} {f.op.replace('_', ' ')} {f.values[0]}" for f in self.plan.filters]
        if "year" not in self.plan.group_by:
            words.append(" and ".join(map(str, self.plan.years)))
        if self.is_why:
            words[-1] = f"{next(y for y in self.plan.years if y != self.plan.base_year)} against {self.plan.base_year}"
        return ", ".join(words)


class State(TypedDict, total=False):
    question: str
    plan: Plan
    plan_problem: str
    plan_tries: int       # tries at the current decision
    looked_twice: bool    # a missing column has been looked for a second time
    repeated: bool        # the Planner has already asked for the same step twice
    steps: list           # every Step so far, with or without a result
    used: list            # numbers of the steps the answer is based on
    unanswered: list      # parts of the question that nothing answers, with the reason
    current: Step         # the custom step being worked on
    problem: str          # why its SQL has to be written again
    retries: int
    facts: list
    follow: tuple         # what the user typed as a follow-up, and the question before it
    draft: WriterReply
    dropped_points: list
    draft_problem: str
    rewrites: int
    status: str           # answered, clarify, declined, unverified
    message: str


@dataclass
class Answer:
    status: str                 # answered, clarify, declined, unverified, stopped
    text: str
    points: list[str] = field(default_factory=list)
    unanswered: list[str] = field(default_factory=list)
    caveats: list[str] = field(default_factory=list)
    next_question: str = ""
    steps: list[dict] = field(default_factory=list)  # each step the answer uses: reason, table, route, checks, SQL
    # The last step's own details, for an answer that needed only one.
    columns: list[str] = field(default_factory=list)
    rows: list[list[str]] = field(default_factory=list)
    definitions: list[str] = field(default_factory=list)
    route: str = ""
    assumptions: list[str] = field(default_factory=list)
    checks: dict[str, str] = field(default_factory=dict)
    sql: str = ""
    claims_used: int = 0
    calls: int = 0
    dollars: float = 0.0
    seconds: float = 0.0
    trace: list[dict] = field(default_factory=list)
    question: str = ""          # the full question that was worked on
    read_as: str = ""           # for a follow-up: the full question it was read as
    requests: list[dict] = field(default_factory=list)  # the settings of each step used, for the next follow-up

    run_id: str = ""            # its row in the run log
    stopped_by: str = ""        # for "stopped": limit, budget, or busy (worth another try later)

    def before(self) -> Before:
        """What a follow-up to this answer needs."""
        return Before(self.question, " ".join([self.text, *self.points]), self.rows[:10], self.requests)


@dataclass
class Asked:
    """An earlier question that got a clarifying question back. The reply is asked together with it."""
    question: str
    clarification: str
    calls: int = 0
    dollars: float = 0.0


def as_data(value) -> str:
    """User text and data values go to the model as quoted JSON, so they cannot pass for instructions."""
    return json.dumps(value, ensure_ascii=False, default=str)


class Assistant:
    def __init__(self, model=None, db: Database | None = None, log: Path = RUN_LOG, who: str = ""):
        self.db = db or Database()
        self.model = model or BedrockModel()
        self.version = None
        self._use_newest_data()
        self.runs, self.who = Runs(log), who  # who: a code for the person asking. Empty for a test
        self.limits = load_config()["limits"]

    def _use_newest_data(self) -> None:
        """When new data has been published, read its catalog, column meanings and formulas before the next question."""
        if (version := self.db.version()) != self.version:
            files = self.db.files()
            self.catalog, self.version = Catalog(yaml.safe_load(files["metrics"]), self.db, files), version

    # ---------- entry point ----------

    def ask(self, question: str, earlier: Asked | None = None, progress: Callable[[str], None] = lambda s: None,
            before: Before | None = None, known: dict | None = None) -> Answer:
        """earlier: this is the reply to a question the app asked. before: this may be a follow-up to the last answer.
        known: answers given before, to the same question on the same data. A follow-up is always worked out again."""
        started = time.monotonic()
        usage = Usage(calls=earlier.calls, dollars=earlier.dollars) if earlier else Usage()
        trace: list[dict] = []
        question = question.strip()[:MAX_QUESTION]
        state: State = {"question": question, "retries": 0, "rewrites": 0, "plan_tries": 0, "steps": []}
        if earlier:
            state["question"] = (f"{earlier.question}\n(You asked: {earlier.clarification}\nThe user replied: {question})")
        read_as = ""
        try:
            self._use_newest_data()
        except QueryFailed as e:
            answer = Answer("stopped", f"The data cannot be read right now, so I have no answer. {e}", question=state["question"], stopped_by="busy")
            self._save(state["question"], answer, usage)
            return answer
        key = f"{self.version} " + " ".join(state["question"].lower().split())
        if known is not None and not before and key in known:
            answer = replace(known[key], calls=0, dollars=0.0, seconds=round(time.monotonic() - started, 1), trace=[{"step": "answered_before"}])
            self._save(state["question"], answer, usage)
            return answer
        try:
            if question and before and not earlier:
                progress("Reading the follow-up")
                read_as, problem = self._read_follow_up(question, before, usage, trace)
                if read_as:
                    state |= {"question": read_as, "follow": (question, before)}
            if not question:
                answer = Answer("clarify", "What would you like to know?")
            elif before and not earlier and problem:
                answer = Answer("clarify", "I am not sure what to change from your last question. Could you write it as a full question?")
            else:
                answer = self._finish(self._graph(usage, trace, progress).invoke(state, {"recursion_limit": 80}))
        except LimitReached as e:
            answer = Answer("stopped", f"{e} I stopped without a checked answer.", stopped_by="limit")
        except (OverBudget, LedgerError, ModelFailed) as e:
            # A visitor gets a plain message. The reason is for whoever runs the app.
            logging.warning("Stopped: %s", e)
            hosted = self.who not in ("", "local")
            answer = Answer("stopped", (NO_MONEY if isinstance(e, OverBudget) else BUSY) if hosted else str(e),
                            stopped_by="busy" if isinstance(e, ModelFailed) else "budget")
        answer.calls, answer.dollars = usage.calls, usage.dollars
        answer.question, answer.read_as = state["question"], read_as
        answer.seconds, answer.trace = round(time.monotonic() - started, 1), trace
        self._save(state["question"], answer, usage)
        if known is not None and not before and answer.status == "answered":
            while len(known) >= KEEP_ANSWERS:
                known.pop(next(iter(known)), None)
            known[key] = answer
        return answer

    def _read_follow_up(self, said: str, before: Before, usage: Usage, trace: list) -> tuple[str, str]:
        """The follow-up as a full question, or "" when it is a new question. The second value says why it could not be read."""
        message = (f"EARLIER QUESTION\n{as_data(before.question)}\n\nHOW IT WAS WORKED OUT\n{as_data(before.requests)}\n\n"
                   f"ANSWER\n{as_data(before.answer)}\n{as_data(before.rows)}\n\nNEW MESSAGE\n{as_data(said)}")
        problem = ""
        for _ in range(2):
            more = f"\n\nYour last reply was refused.\nReply: {reply.model_dump_json()}\nReason: {problem}\nWrite it again." if problem else ""
            reply = self.model.ask("planner", prompts.RESTATE, message + more, Restated, usage)
            problem = follow_up.problem(self.catalog, said, reply, before) or ""
            trace.append({"step": "follow_up", "said": said, "kind": reply.kind, "read_as": reply.question, "problem": problem})
            if not problem:
                return (reply.question.strip()[:MAX_QUESTION] if reply.kind == "follow_up" else ""), ""
        return "", problem

    # ---------- graph ----------

    def _graph(self, usage: Usage, trace: list, progress):
        def step(name, message, run):
            def node(state: State) -> dict:
                progress(message)
                update = run(state, usage)
                trace.append({"step": name, **{k: self._shown(k, v) for k, v in update.items()}})
                return update
            return node

        g = StateGraph(State)
        g.add_node("planner", step("planner", "Planning", self.plan))
        g.add_node("calculate", step("calculate", "Calculating", self.calculate))
        g.add_node("analyst", step("analyst", "Writing a custom query", self.analyze))
        g.add_node("checker", step("checker", "Checking the result", self.review))
        g.add_node("writer", step("writer", "Writing the answer", self.write))
        g.add_node("number_check", step("number_check", "Checking every number", self.check_numbers))
        g.add_node("give_up", step("give_up", "Stopping", self.give_up))
        g.add_edge(START, "planner")
        g.add_conditional_edges("planner", self.after_planner, ["planner", "calculate", "analyst", "writer", "give_up", END])
        g.add_edge("calculate", "planner")
        g.add_conditional_edges("analyst", self.after_sql_step("checker"), ["analyst", "checker", "planner"])
        g.add_conditional_edges("checker", self.after_sql_step("planner"), ["analyst", "planner"])
        g.add_edge("writer", "number_check")
        g.add_conditional_edges("number_check", self.after_numbers, ["writer", "give_up", END])
        g.add_edge("give_up", END)
        return g.compile()

    @staticmethod
    def _shown(key: str, value):
        """Trace entries as plain data. Of the steps, only the newest is new."""
        def plain(v):
            if isinstance(v, Strict):
                return v.model_dump()
            if isinstance(v, Step):
                d = {k: getattr(v, k) for k in ("number", "route", "sql", "problem", "checks", "assumptions")}
                return {**d, "plan": v.plan.model_dump(), "result": asdict(v.result) if v.result else None}
            return asdict(v) if hasattr(v, "__dataclass_fields__") else [plain(x) for x in v] if isinstance(v, list) else v
        return plain(value[-1:]) if key == "steps" else plain(value)

    @staticmethod
    def after_planner(state: State) -> str:
        if state.get("plan_problem"):
            return "planner"
        if state.get("status") == "unverified":
            return "give_up"
        if state.get("status"):
            return END
        return {"finish": "writer", "run_step": "calculate", "custom_sql": "analyst"}[state["plan"].action]

    @staticmethod
    def after_sql_step(next_step: str):
        def route(state: State) -> str:
            if "current" not in state or state["current"] is None:
                return "planner"  # the step was recorded, with or without a result
            return "analyst" if state.get("problem") else next_step
        return route

    @staticmethod
    def after_numbers(state: State) -> str:
        if not state.get("draft_problem"):
            return END
        return "writer" if state["rewrites"] < 2 else "give_up"

    # ---------- steps ----------

    def _start_writing(self, state: State, usage: Usage) -> None:
        """While the Planner decides whether the steps done are enough, write the answer as if they are. It saves the wait, and
        the draft is only used if the Planner then finishes with exactly these steps. It goes through every check all the same."""
        steps = state["steps"]
        if not getattr(self.model, "works_ahead", False) or not steps or any(x.problem for x in steps) or state.get("plan_problem") \
                or ASKS_CAUSE.search(state["question"]) and not any(x.is_why for x in steps) or not self._room(usage, 2):
            return
        used = self._with_ranking([x.number for x in steps], steps)
        own = Usage(calls=usage.calls + 1, dollars=usage.dollars)
        before = (own.calls, own.dollars)
        work = AHEAD.submit(self.write, {"question": state["question"], "steps": list(steps), "used": used}, own)
        usage.ahead = (used, work, own, before)

    @staticmethod
    def _written_ahead(state: State, usage: Usage) -> dict | None:
        """The draft written in advance, if it is for the steps the Planner chose. Its cost counts either way."""
        if not usage.ahead:
            return None
        (used, work, own, before), usage.ahead = usage.ahead, None
        if used != state["used"] or state.get("unanswered"):
            work.add_done_callback(lambda w: w.exception())  # not needed. The ledger has its cost
            return None
        try:
            found = work.result()
        except (LimitReached, OverBudget, LedgerError, ModelFailed):
            return None  # write it in the normal way
        usage.calls, usage.dollars = usage.calls + own.calls - before[0], usage.dollars + own.dollars - before[1]
        usage.input_tokens, usage.output_tokens = usage.input_tokens + own.input_tokens, usage.output_tokens + own.output_tokens
        usage.log += own.log
        return found

    def plan(self, state: State, usage: Usage) -> dict:
        """Choose the next action. Code decides whether it may be done."""
        self._start_writing(state, usage)
        steps, question = state["steps"], state["question"]
        with_result = [x.number for x in steps if not x.problem]
        out_of_room = len(steps) >= self.limits["steps_per_question"] or not self._room(usage, 1)
        if out_of_room and not self._room(usage, 0):  # no call to spare for planning: use what there is
            return self._end_with(with_result, state)

        if steps and steps[-1].problem == NOTHING and not with_result:
            return {"plan_problem": "", "status": "declined", "message": f"{NOTHING} So the answer is none."}
        message = f"QUESTION\n{as_data(question)}"
        if limit := checks.age_limit(question, "age_band"):
            message += f"\n\nNOTE\n{limit}"
        if "follow" in state and state["follow"][1].requests:
            said, before = state["follow"]
            message += (f"\n\nTHE QUESTION BEFORE IT WAS WORKED OUT LIKE THIS\n{as_data(before.requests)}\nThe user then said {as_data(said)}. "
                        "Keep these settings, except for what that changes.")
        if steps:
            message += "\n\nSTEPS DONE\n" + "\n\n".join(self._for_planner(x) for x in steps)
            message += ("\n\nNo more steps can be run. Use the action finish now." if out_of_room else
                        "\n\nChoose the next action. If every part of the question has a result, use finish.")
        if state.get("plan_problem"):
            message += (f"\n\nYour last action cannot be done.\nAction: {state['plan'].model_dump_json()}\n"
                        f"Problem: {state['plan_problem']}\nChoose again.")
        rules = "\n".join(f"  {k}: {v}" for k, v in DATA_RULES.items())
        plan = self.model.ask("planner", prompts.PLANNER.format(catalog=self.catalog.describe(), rules=rules), message, Plan, usage)
        self._tidy(plan, steps, question)
        tries = state["plan_tries"] + 1
        update = {"plan": plan, "plan_problem": "", "plan_tries": tries}

        def refuse(problem: str) -> dict:
            if tries < 2 or (tries == 2 and problem != state.get("plan_problem")):  # a third try only if the second got somewhere
                return {**update, "plan_problem": problem}
            return {**update, **self._end_with(with_result, state, plan)}

        if out_of_room and plan.action != "finish":
            return {**update, **self._end_with(with_result, state, plan)}
        show_change_first = tries == 1 and plan.action == "decline" and not steps and WHY.search(question) and not FUTURE.search(question) \
            and (plan.decline_detail in ("no_cause", "prediction") or plan.decline_reason != "data_rule")
        named_value = plan.decline_reason == "not_in_data" and plan.decline_detail and plan.decline_detail.lower() in question.lower()
        if plan.action == "decline" and not steps and "(You asked:" not in question and JUDGMENT.fullmatch(plan.decline_detail.strip()):
            return {**update, "status": "clarify", "message": f"What do you mean by {plan.decline_detail.strip()!r}? For example, the lowest cost, "
                                                              f"the lowest denial rate or the most claims? {PERIOD_QUESTION}"}
        if show_change_first and not named_value:
            return refuse("Show how the number changed first: run a step for the measure the user named, by year. Then finish, with step 0, data_rule and no_cause "
                          "for the part that asks why.")
        for p in [plan, *plan.parts]:  # "not in the data" is about something the user named, such as a drug
            if (p.step or ASKS_CAUSE.search(p.part)) if isinstance(p, Part) else (with_result and ASKS_CAUSE.search(question)):
                continue  # answered, or asks why, which has its own reason
            words = re.findall(r"\w+", p.decline_detail.lower())
            if p.decline_reason == "not_in_data" and not (words and all(w in question.lower() for w in words)):
                return refuse("not_in_data is only for a value the user named. Write it in decline_detail in the user's own words.")
        if problem := self.catalog.problem_with(plan) or self.catalog.not_what_was_asked(plan, question) or self.catalog.wrong_state(plan, question) \
                or checks.age_limit(question, " ".join(f.column for f in plan.filters)):
            return refuse(problem)
        if "follow" in state and not steps and (problem := follow_up.changed_more(self.catalog, *state["follow"], plan)):
            return refuse(problem)
        if tries == 1 and not steps and (problem := self.catalog.listed_in_request(plan)) and not self._needs_other_columns(plan) \
                and not checks.age_limit(question, "age_band"):  # advice, so it is given only once
            return refuse(problem)
        if tries <= 2 and plan.action == "finish" and steps and WHY.search(question) and MONEY_WORDS.search(question) \
                and not any(x.is_why for x in steps):
            return refuse("The question asks why a cost changed. Run a why_ metric as a step for that part. If no second year is named, "
                          "compare with the other year in the data that is closest in cost.")

        no_cause = f"I could not answer the part that asks why. Reason: {DATA_RULES['no_cause']}."
        named = {p.step for p in plan.parts if p.step}
        if plan.action in ("decline", "finish") and not named and with_result and ASKS_CAUSE.search(question) \
                and ("no_cause" in (details := {plan.decline_detail, *(p.decline_detail for p in plan.parts)})
                     or (not MONEY_WORDS.search(question) and "fraud" not in details)) \
                and not self.catalog.amount_left_out(question, [x.sql for x in steps if x.number in with_result]):
            # The change has been measured, and only the reason for it cannot be known. So show the change.
            return {**update, "plan": plan.model_copy(update={"action": "finish"}), "used": with_result, "unanswered": [no_cause]}

        if plan.action == "finish":
            if problem := self._problem_with_finish(plan, steps, question, out_of_room):
                if tries >= 2 and "reads the column for it" in problem:
                    return {**update, "status": "unverified"}
                return refuse(problem)
            used = self._with_ranking(sorted({p.step for p in plan.parts if p.step}), steps)
            asks_why = [p for p in plan.parts if not p.step and ASKS_CAUSE.search(p.part) and p.decline_detail != "fraud"]
            unanswered = [self._why_not(p) for p in plan.parts if not p.step and p not in asks_why]
            if ASKS_CAUSE.search(question) and not any(x.is_why for x in steps if x.number in {p.step for p in plan.parts}) \
                    and any(p.step for p in plan.parts) and not any(p.decline_reason == "data_rule" for p in plan.parts if p not in asks_why):
                unanswered.append(no_cause)
            if not used:
                return {**update, "status": "declined" if not steps else "unverified", "message": " ".join(unanswered)}
            return {**update, "used": used, "unanswered": unanswered}

        if plan.action == "decline":
            if with_result:
                return refuse("If a step has answered part of the question, use finish and give step 0 to the part that cannot be answered. "
                              "If no step has, run the right one: use custom_sql with the columns that exist.")
            if plan.decline_reason == "columns_missing" and not state.get("looked_twice"):
                return {**update, "plan_tries": 0, "looked_twice": True, "plan_problem": (
                    f"Check again that {plan.decline_detail!r} cannot be worked out from any column listed, for example from a date, "
                    "a flag or a count. If it can, use custom_sql. If another part of the question can be answered, run a step for that part. "
                    "If nothing can, decline again in the same way.")}
            if plan.decline_reason == "not_in_data":  # written by code, so it can never come out as $0
                return {**update, "status": "declined", "message": self._not_in_data(plan.decline_detail)}
            return {**update, "status": "declined", "message": f"{plan.message.strip()}\n\nReason: {self._reason(plan)}.".strip()}

        if plan.action == "ask_user":
            ask = plan.message or "Could you say more exactly what you want to know?"
            if not plan.years and "2021" not in ask:
                ask += " " + PERIOD_QUESTION
            return {**update, "status": "clarify", "message": ask}
        nobody_said = not steps and "(You asked:" not in question and not follow_up.PERIOD.search(question)
        if not plan.years or nobody_said:  # decided by code: the app never picks a period
            return {**update, "status": "clarify", "message": PERIOD_QUESTION}
        if any(plan.same_work(x.plan) for x in steps):
            again = "That step has already been run. Use its result, run a different step, or finish."
            if with_result and not state.get("repeated"):  # a slip that costs nothing, so it is forgiven once
                return {**update, "plan_tries": 0, "repeated": True, "plan_problem": again}
            return refuse(again)
        update["plan_tries"] = 0
        if plan.action == "custom_sql":
            return {**update, "current": Step(len(steps) + 1, plan, "custom calculation"), "problem": "", "retries": 0}
        return update

    @staticmethod
    def _with_ranking(used: list[int], steps: list[Step]) -> list[int]:
        """A step about the groups that an earlier ranking found needs that ranking too: it says why they were chosen, and by how much."""
        for x in steps:
            if x.number in used or x.problem or not x.plan.rank or len(x.plan.group_by) != 1:
                continue
            found = {str(r[0]) for r in x.result.rows}
            if any(y.number in used and y.number > x.number and f.column == x.plan.group_by[0] and set(f.values) <= found for y in steps for f in y.plan.filters):
                used = sorted([*used, x.number])
        return used

    def _needs_other_columns(self, plan: Plan) -> bool:
        """Whether a request picks members or claims by something the approved metric has no column for, such as a drug."""
        text = plan.custom_request
        named = {c for c, _ in F.named_groups(self.catalog, text)} | {c for c in self.catalog.all_columns if "_" in c and c in text}
        named |= {"drug_name_generic"} if re.search(r"\b(prescri\w+|drugs?|medications?|pharmacy)\b", text, re.I) else set()
        rates = [k for k, m in self.catalog.metrics.items() if m["name"].lower() in text.lower()]
        return any(c in self.catalog.kind and c not in self.catalog.columns_for(k) for c in named for k in rates)

    def _room(self, usage: Usage, calls: int) -> bool:
        """Whether this many more calls still leave enough for writing the answer."""
        return usage.calls + calls + KEEP_FOR_WRITER <= self.limits["calls_per_question"] - 1

    @staticmethod
    def _year_asked_about(steps: list[Step], question: str) -> int | None:
        """For "which year was highest, and why": that year, from the step that found it. None if the user named a year."""
        way = re.search(r"\b(highest|most|peak\w*|biggest|largest|costliest)\b|\b(lowest|least|cheapest|smallest)\b", question, re.I)
        by_year = next((x for x in steps if x.result and x.plan.group_by == ["year"]), None)
        if not way or not by_year or not re.search(r"\byear\b", question, re.I) or re.search(r"\b20\d\d\b", question.split("(You asked:")[0]):
            return None
        return (max if way.group(1) else min)(by_year.result.rows, key=lambda r: r[1])[0]

    def _tidy(self, plan: Plan, steps: list[Step], question: str = ""):
        if plan.action == "run_step":  # a reason is the same thing as its code, one for one
            plan.group_by = ["denial_code" if c == "denial_reason" else c for c in plan.group_by]
            plan.filters = [f for f in plan.filters if not self.catalog.needless_filter(plan, f)]
            # "The most expensive year" is about the total. A cost per member is only used when it is asked for.
            if plan.group_by == ["year"] and not re.search(r"\b(per|each member|every member|average|pmpm|member|monthly)\b", question.split("(You asked:")[0], re.I):
                whole = {"total_pmpm": "total_cost", "medical_pmpm": "medical_paid", "pharmacy_pmpm": "pharmacy_paid"}
                plan.metrics = [whole.get(m, m) for m in plan.metrics]
        if set(plan.metrics) & CHANGES.keys():
            if len(set(plan.years)) == 1 and plan.base_year in YEARS:
                plan.years = sorted({*plan.years, plan.base_year})  # both years were named, one of them only as the base
            if len(set(plan.years)) == 2 and plan.base_year not in plan.years:
                plan.base_year = min(plan.years)
        if set(plan.metrics) & CHANGES.keys() and len(plan.years) == 2 and (found := self._year_asked_about(steps, question)) in plan.years:
            plan.base_year = next(y for y in plan.years if y != found)  # explain the year asked about, against the other one
        # "How did it change from 2022 to 2023" needs the years side by side. Added together, they show no change.
        if plan.action == "run_step" and not set(plan.metrics) & CHANGES.keys() and len(set(plan.years)) > 1 and not {"year", "month"} & set(plan.group_by) \
                and CHANGED.search(question) and not TOGETHER.search(question) and all(len(self.catalog.values.get(c, [])) in range(1, 16) for c in plan.group_by):
            plan.group_by, plan.rank = [*plan.group_by, "year"], ""
        if plan.group_by == ["year"]:
            plan.rank = ""  # there are only three years, so all of them are shown
        if plan.rank and plan.top <= 1 and not steps and re.search(r"^\W*(?:please )?(?:rank|sort|order|list)\b", question, re.I) \
                and not re.search(r"\b(?:top|one|\d{1,2})\b", question.split("(You asked:")[0], re.I):
            plan.top = 10
        if plan.rank and plan.top <= 1 and SEVERAL.search(question) and not steps:
            plan.top = 5  # "which states" asks for more than one
        plan.years = sorted(set(plan.years))
        if not plan.years and steps and plan.action in ("run_step", "custom_sql"):
            plan.years = steps[-1].plan.years  # the user gave the period once
        plan.metrics, plan.group_by = list(dict.fromkeys(plan.metrics)), list(dict.fromkeys(plan.group_by))
        # A split with only one possible value adds nothing. A cut-off such as "at least 5" asks about everyone above
        # it together. Split into 5, 6 and so on, one part could be described as the whole.
        single = {f.column for f in plan.filters if f.op != "in" or len(f.values) == 1}
        single |= {"year"} if len(plan.years) == 1 else set()
        if providers.COLUMN in plan.group_by and plan.action == "run_step":
            single |= {"provider_specialty", providers.STATE}  # a provider has one, and it is shown anyway
        plan.group_by = [c for c in plan.group_by if c not in single]
        if not plan.group_by:
            plan.rank = ""
        plan.top = max(plan.top, 1) if plan.rank else 0

    def _for_planner(self, x: Step) -> str:
        p = x.plan
        what = ", ".join(p.metrics) or p.custom_request
        head = f"Step {x.number}: {as_data(what)}; {as_data(x.about)}; reason: {as_data(p.reason)}"
        if x.problem:
            return f"{head}\nIt has no result. {as_data(x.problem)}"
        rows = self._table(x)
        more = f"\n({len(rows)} rows, first 30 shown)" if len(rows) > 30 else ""
        if x.providers and any(f.column == "state" for f in p.filters):
            more += "\nThe filter on state worked. It is where the members live, and the provider can be in another state."
        if any(f.column == providers.STATE for f in p.filters):
            more += "\nThe filter on provider_state worked. It is where the providers are."
        return (f"{head}\n{', '.join(self._columns(x))}\n"
                + "\n".join(as_data(row) for row in rows[:30]) + more)

    @staticmethod
    def _covers(x: Step, column: str) -> bool:
        """Whether a step was split or filtered by a column. A state can be the member's or the provider's."""
        if column == "state" and (Assistant._covers(x, providers.STATE) or "dim_provider" in x.sql):
            return True
        return column in x.plan.group_by or any(f.column == column for f in x.plan.filters) or (
            x.plan.action == "custom_sql" and re.search(rf"\b{column}\b", x.sql) is not None)

    def _problem_with_finish(self, plan: Plan, steps: list[Step], question: str, out_of_room: bool) -> str | None:
        done = {x.number: x for x in steps}
        if not plan.parts:
            return "In parts, list every part of the question with the step that answers it."
        for p in plan.parts:
            if p.step and (p.step not in done or done[p.step].problem):
                return f"Step {p.step} has no result, so it cannot answer {p.part!r}."
            if not p.step and not out_of_room and not any(x.problem for x in steps):
                if problem := self.catalog.problem_with_decline(p):
                    return f"{p.part!r} has no step. Run a step for it. {problem}"
        for p in plan.parts:
            for column, value in F.named_groups(self.catalog, p.part) if p.step else []:
                if not self._covers(done[p.step], column) and not (
                        done[p.step].plan.metrics and all(value in self.catalog.covers_by_itself(m) for m in done[p.step].plan.metrics)):
                    return (f"{p.part!r} is about {value!r}, but step {p.step} covers every {column.replace('_', ' ')}. "
                            f"Run it again with a filter on {column}.")
        used = [done[p.step].sql for p in plan.parts if p.step]
        if used and len(used) == len(plan.parts) and (word := self.catalog.amount_left_out(question, used)):
            return f"The user asked about {word!r}, and no step you listed reads the column for it. Run a custom_sql step that does."
        return None

    def _not_in_data(self, detail: str) -> str:
        near = [v for _, v, how_close in self.catalog.check.closest(detail) if how_close >= 0.7][:2]
        return (f"{detail.strip()} is not in this data, so I cannot give a number for it. That is different from $0 or none."
                + (f" The closest names in the data are {' and '.join(near)}." if near else ""))

    @staticmethod
    def _reason(p: Plan | Part) -> str:
        detail = p.decline_detail.strip()
        if p.decline_reason == "not_in_data":
            return f"{detail} is not in this data. That is different from $0 or none"
        return (f"a data rule: {DATA_RULES[detail]}" if p.decline_reason == "data_rule" and detail in DATA_RULES
                else f"the data has no column for {detail.rstrip('.').replace('_', ' ')}")

    def _why_not(self, p: Part) -> str:
        valid = p.decline_reason and not self.catalog.problem_with_decline(p)
        return f"I could not answer this part: {p.part.strip().rstrip('.')}. " + (
            f"Reason: {self._reason(p)}." if valid else "I could not get a checked result for it.")

    @staticmethod
    def _end_with(with_result: list[int], state: State, plan: Plan | None = None) -> dict:
        """Stop planning. Answer from the results there are, and say that something may be missing."""
        if plan and plan.action == "finish":  # only the steps it named, never one it did not choose
            with_result = [n for n in with_result if n in {p.step for p in plan.parts}]
        if not with_result or (plan and plan.action == "decline"):  # it says that what was run does not answer the question
            return {"plan_problem": "", "status": "unverified"}
        plan = (plan or state["plan"]).model_copy(update={"action": "finish"})
        return {"plan": plan, "plan_problem": "", "used": with_result,
                "unanswered": ["I had to stop early, so part of your question may not be answered."]}

    def calculate(self, state: State, usage: Usage) -> dict:
        """Approved metrics: our code writes the SQL. No model is asked."""
        plan, m = state["plan"], self.catalog.metrics
        part = all("part_of" in m.get(k, {}) for k in plan.metrics)
        done = Step(len(state["steps"]) + 1, plan, "part of an approved rate" if part else "approved metric")
        try:
            if done.is_why:
                self._run_why(done)
            else:
                done.sql = metric_sql(self.catalog, plan)
                self._run_metric(done)
        except (UnsafeSQL, QueryFailed, checks.CheckFailed, ValueError) as e:
            done.problem = str(e)
        return {"steps": state["steps"] + [done]}

    def _run_why(self, done: Step):
        """Why a cost changed: a tested function splits the change. No model is asked."""
        plan = done.plan
        name, _ = CHANGES[plan.metrics[0]]
        year = next(y for y in plan.years if y != plan.base_year)
        done.route = "change split into volume, mix and average cost"
        done.splits = why.explain(self.db, self.catalog, plan.metrics[0], plan.filters, plan.base_year, year)
        done.sql = "; ".join(x.sql for x in done.splits)
        done.measures = [F.Measure("why", f"Contribution to the change in {name.lower()}", "dollars")]
        rows = [(x.part, k, v) for x in done.splits for k, v in x.amounts.items()]
        rows.append(("all", "whole change", sum(x.new - x.old for x in done.splits)))
        done.result = Result(["part", "contributor", "value"], rows)
        done.sizes = {(): checks.GroupSize(sum(x.claims for x in done.splits), 500 if not plan.filters else 10)}
        done.checks = {"parts add up to the change": "ok"}

    def _most_claims(self, plan: Plan) -> str:
        """The most dollars and the most claims are often different groups, so the answer gives both. Pended left out."""
        column = plan.group_by[0]
        rows = self.db.run(grouped(self.catalog, plan, "mart.fact_medical_claim",
                                   "count(*) FILTER (WHERE claim_status <> 'Pended') AS claims") + " ORDER BY claims DESC, 1").rows
        first = [r for r in rows if r[1] == rows[0][1]]
        who = {**providers.profiles(self.db, self.catalog, plan)} if column == providers.COLUMN else {}
        names = [checks.group_label(r[0]) + (f" ({who[r[0]].specialty}, {who[r[0]].state})" if r[0] in who else "") for r in first]
        return f"{' and '.join(names)}, with {first[0][1]:,}" + (" each" if len(first) > 1 else "")

    def _run_metric(self, done: Step):
        plan, m = done.plan, self.catalog.metrics
        result = self.db.run(check(done.sql))
        if not result.rows:
            raise checks.CheckFailed("No claims match those filters.")
        n = len(plan.group_by)
        rates = [checks.rates_in_range([r[n + i] for r in result.rows], m[k]["unit"]) for i, k in enumerate(plan.metrics)]
        done.checks = {"rates are 0 to 100%": "ok" if "ok" in rates else "not a rate",
                       "groups add up to the total": checks.metric_groups_add_up(self.catalog, plan, self.db, result),
                       "joins repeat no claims": checks.joins_repeat_no_claims(done.sql, self.db)}
        done.sizes = done.compared = checks.group_sizes(self.catalog, plan, self.db)
        if "denial_code" in plan.group_by:
            done.meanings = dict(self.db.run("SELECT denial_code, denial_reason FROM mart.dim_denial_code").rows)
        done.measures = [F.Measure(k, m[k]["name"], m[k]["unit"]) for k in plan.metrics]
        if plan.rank:
            result = Result(result.columns, self._ranked(done, result.rows))
        done.checks["small groups"] = self._small(done.sizes)
        done.result = result
        if providers.COLUMN in plan.group_by:
            done.providers = providers.profiles(self.db, self.catalog, plan)
        if plan.rank == "highest" and plan.metrics == ["medical_paid"] and len(plan.group_by) == 1:
            done.checks["most claims by number"] = self._most_claims(plan)

    def _ranked(self, done: Step, rows: list[tuple]) -> list[tuple]:
        """The highest or lowest groups. Small groups are left out of rankings of rates and averages, not of totals."""
        plan, n, rule = done.plan, len(done.plan.group_by), self.catalog.config["rules"]["small_group"]
        rows = [r for r in rows if r[n] is not None]
        size = {r: done.sizes.get(tuple(checks.group_label(k) for k in r[:n])) for r in rows}
        if done.measures[0].unit not in ("dollars", "claims"):
            big = [r for r in rows if size[r] and not size[r].is_small(rule)]
            if len(big) < len(rows):
                out = sorted(", ".join(checks.group_label(k) for k in r[:n]) + (f" ({size[r].claims} claims)" if size[r] else "")
                             for r in rows if r not in big)
                done.checks["left out of the ranking"] = "; ".join(out) if len(out) <= 8 else f"{len(out)} small groups"
            if not big:
                raise checks.CheckFailed("Every group is too small to rank.")
            rows = big
        rows = sorted(rows, key=lambda r: (-r[n] if plan.rank == "highest" else r[n], *map(str, r[:n])))
        cut = rows[plan.top - 1][n] if len(rows) >= plan.top else None
        shown = [r for i, r in enumerate(rows) if i < plan.top or r[n] == cut]  # keep ties with the last one
        if len(shown) > plan.top:
            done.checks["tied"] = " and ".join(", ".join(checks.group_label(k) for k in r[:n]) for r in shown if r[n] == cut)
        keys = {tuple(checks.group_label(k) for k in r[:n]) for r in shown}
        done.sizes = {k: v for k, v in done.sizes.items() if k in keys}
        return shown

    def _small(self, sizes: dict) -> str:
        rule = self.catalog.config["rules"]["small_group"]
        n = sum(s.is_small(rule) for s in sizes.values())
        return f"{n} flagged" if n else "none"

    def analyze(self, state: State, usage: Usage) -> dict:
        """Custom calculations: a model writes the SQL, and code checks it before a second model reviews it."""
        now, plan = state["current"], state["current"].plan
        if not self._room(usage, 2):
            return self._record(state, now, "There were not enough model calls left for this step.")
        message = (f"QUESTION\n{as_data(state['question'])}\n\nPLAN FOR THIS STEP\n"
                   f"{plan.model_dump_json(include={'reason', 'custom_request', 'years', 'group_by', 'filters', 'rank', 'top'})}\n\n"
                   f"COLUMNS TO RETURN\n{', '.join(plan.group_by + ['value'])}")
        if state.get("problem"):
            message += (f"\n\nYour last query was refused.\nQuery: {as_data(now.sql)}\n"
                        f"Reason: {as_data(state['problem'])}\n")
            if now.shown:
                message += (f"It returned ({len(now.shown.rows)} rows, first 30 shown)\n{', '.join(now.shown.columns)}\n"
                            + "\n".join(as_data(list(r)) for r in now.shown.rows[:30]) + "\n")
            message += "Fix that and write the whole query again."
        system = prompts.ANALYST.format(schema=self.catalog.schema(), values=self.catalog.values_text, metrics=approved.formulas_text(self.catalog))
        reply = self.model.ask("analyst", system, message, SQLReply, usage)
        seen: dict = {}
        try:
            found = self._run_custom(plan, reply, state["question"], state["retries"], seen)
        except NothingFound as e:
            return self._record(state, replace(now, sql=reply.sql), str(e))
        except (UnsafeSQL, QueryFailed, checks.CheckFailed, CannotTrace) as e:
            return self._try_again(state, replace(now, sql=reply.sql, shown=seen.get("result")), str(e))
        return {"current": replace(now, sql=reply.sql, **found), "problem": ""}

    def _try_again(self, state: State, now: Step, problem: str) -> dict:
        retries = state["retries"] + 1
        if retries > MAX_RETRIES:
            return self._record(state, now, problem)
        return {"current": now, "problem": problem, "retries": retries}

    @staticmethod
    def _record(state: State, now: Step, problem: str = "") -> dict:
        return {"steps": state["steps"] + [replace(now, problem=problem)], "current": None, "problem": problem}

    def _run_custom(self, plan: Plan, reply: SQLReply, question: str, retries: int = 0, seen: dict | None = None) -> dict:
        reply.sql = without_spare_bracket(reply.sql)
        sql = checks.name_the_value(check(reply.sql), len(plan.group_by) + 1)
        # Every problem is reported at once, so that one retry can fix them all.
        wrong, matched = self.catalog.check.check_sql(sql)
        metric = approved.metric_used(self.catalog, sql, plan.custom_request, reply.approved_metric)
        if metric:
            if drift := approved.problem(self.catalog, sql, metric):
                wrong.append(drift)
            reply.name, reply.unit = self.catalog.metrics[metric]["name"], approved.unit(self.catalog, metric)
        percent = reply.unit
        if metric and approved.is_difference(self.catalog, sql, metric):
            reply.name = f"Change in {reply.name[0].lower()}{reply.name[1:]}"
            reply.unit = "percentage points" if reply.unit == "percent" else reply.unit
        look = {
            "fraud labels": lambda: checks.fraud_only_counted(sql, plan.group_by),
            "joins repeat no claims": lambda: checks.joins_repeat_no_claims(sql, self.db),
            "joins are linked": lambda: checks.joins_are_linked(sql, self.db),
            "percent": lambda: checks.percent_is_out_of_100(sql, percent),
            "top percent": lambda: checks.top_percent_is_counted(sql, question),
            "claim statuses": lambda: f"as the approved definition of {self.catalog.metrics[metric]['name']} says" if metric
            else checks.right_statuses(sql, checks.about_statuses(question, plan.custom_request), self.db),
            "group names": lambda: checks.readable_groups(sql),
            "cost": lambda: checks.cost_is_paid(sql, question),
            "year": lambda: checks.year_is_service_year(sql, question),
            "days after": lambda: checks.days_run_forward(sql, question),
            "each member counted once": lambda: checks.members_counted_once(sql, self.db),
        }
        done = {}
        for name, run in look.items():
            try:
                done[name] = run()
            except checks.CheckFailed as e:
                wrong.append(str(e))
        if bands := checks.age_limit(question, sql):
            wrong.append(bands)
        asked = {f.column for f in plan.filters} | set(plan.group_by)
        if providers.STATE in asked and providers.STATE not in sql and "dim_provider" not in sql:
            wrong.append("The step is about where the provider is, so use fact_medical_claim.provider_state, not dim_member.state.")
        if wrong:
            raise checks.CheckFailed(" ".join(dict.fromkeys(wrong)))
        result = self.db.run(sql)
        if seen is not None:
            seen["result"] = result
        want = plan.group_by + ["value"]
        if [c.lower() for c in result.columns] != want:
            raise checks.CheckFailed(f"The columns must be exactly {', '.join(want)}, in that order. Got {', '.join(result.columns)}.")
        if all(r[-1] is None or r[-1] == 0 for r in result.rows):  # nothing at all, or a count or total of 0
            empty, fine = self.catalog.check.each_filter_alone(sql)
            if empty:
                raise checks.CheckFailed(f"The query found nothing. This matches nothing even by itself: {'; '.join(empty)}.")
            if all(r[-1] is None for r in result.rows):
                if retries:
                    raise NothingFound(NOTHING)
                raise checks.CheckFailed(f"The query found nothing, although each condition matches something by itself ({'; '.join(fine)}). "
                                         "Check that they belong together and are what the step asks for.")
            done["nothing found"] = "each condition matches something by itself, but none do together"
        try:
            values = [None if r[-1] is None else float(r[-1]) for r in result.rows]
        except (TypeError, ValueError):
            raise checks.CheckFailed("value must be a number.") from None
        known = " ".join([question, *(v for f in plan.filters for v in f.values), *map(str, plan.years), str(plan.top)])
        known += "".join(f" {n}" for n, word in enumerate(COUNT_WORDS.split("|"), 2) if re.search(rf"\b{word}\b", question, re.I))
        if not reply.name.strip() or set(re.findall(r"\d+", reply.name)) - set(re.findall(r"\d+", known)):
            raise checks.CheckFailed("name must be a few plain words, with no number that is not in the question.")
        if reply.unit == "number" and checks.is_dollars(sql):
            reply.unit = "dollars"
        n = len(plan.group_by)
        keys = [tuple(checks.group_label(k) for k in r[:n]) for r in result.rows]
        if len(set(keys)) != len(keys):
            raise checks.CheckFailed("Some groups appear more than once.")
        done["rates are 0 to 100%"] = checks.rates_in_range(values, reply.unit)
        done["groups add up to the total"] = checks.custom_groups_add_up(
            sql, self.db, result, plan.group_by, reply.kind == "total" and reply.unit in ("dollars", "claims"))
        one_claim = bool({"claim_id", "rx_claim_id"} & set(plan.group_by))
        behind = claims_behind(sql, plan.group_by, self.db)
        if missing := [k for k, r in zip(keys, result.rows) if r[:n] not in behind]:
            raise checks.CheckFailed(f"The query gives different groups each time it runs, such as {', '.join(missing[0])}. Do not use LIMIT.")
        sizes = {k: checks.GroupSize(*behind[r[:n]], one_claim=one_claim) for k, r in zip(keys, result.rows)}
        done["small groups"] = self._small(sizes)
        rows = [(*r[:n], v) for r, v in zip(result.rows, values)]
        if n and not {"year", "month"} & set(plan.group_by):  # highest first, unless it is a time series
            rows.sort(key=lambda r: (r[-1] or 0) * (1 if plan.rank == "lowest" else -1))
        assumed = self._assumptions(done["claim statuses"], reply.assumptions)
        if metric:
            assumed = [f"Uses the approved definition of {reply.name}: {self.catalog.metrics[metric]['meaning']}"] + assumed[1:]
        assumed += [f"{m[0].upper()}{m[1:]}." for m in matched]
        if "nothing found" in done:
            assumed.append(NOTHING)
        if WITHIN_DAYS.search(question) and {"fact_medical_claim", "fact_pharmacy_claim"} <= views_used(sql):
            assumed.append("The same day counts. The data has no times, so on that day the order of the two is not known.")
        return {"approved": metric, "result": Result(plan.group_by + ["value"], rows), "sizes": sizes, "checks": done,
                "measures": [F.Measure("custom", reply.name.strip(), reply.unit)], "assumptions": assumed}

    @staticmethod
    def _assumptions(statuses: str, written: list[str]) -> list[str]:
        """What was assumed about claim statuses is stated by code, from what the query did. The model may misdescribe it."""
        about_status = re.compile(r"\b(status\w*|paid|denied|adjusted|pended|settled)\b", re.I)
        return [f"Claim statuses: {statuses}."] + [a for a in written if not about_status.search(a)][:3]

    def review(self, state: State, usage: Usage) -> dict:
        now = state["current"]
        result, m, plan = now.result, now.measures[0], now.plan
        message = (f"QUESTION\n{as_data(state['question'])}\n\nTHIS STEP\n"
                   f"{plan.model_dump_json(include={'reason', 'custom_request', 'years', 'group_by', 'filters', 'rank', 'top'})}\n\n"
                   f"QUERY\n{without_order(now.sql)}\n\n"
                   + (f"APPROVED DEFINITION, already checked: {self.catalog.metrics[now.approved]['meaning']} Check only who and what it covers.\n\n"
                      if now.approved else "") +
                   f"NAME: {as_data(m.name)}  UNIT: {m.unit}\nASSUMPTIONS: {as_data(now.assumptions)}\n\n"
                   f"RESULT COLUMNS\n{', '.join(result.columns)}\nRESULT ROWS ({len(result.rows)}, first 30 shown)\n"
                   + "\n".join(as_data(list(r)) for r in result.rows[:30]))
        system = prompts.CHECKER.format(schema=self.catalog.schema(views=views_used(now.sql)))
        reply = self.model.ask("checker", system, message, CheckReply, usage)
        if reply.passes:
            return self._record(state, replace(now, checks={**now.checks, "reviewed by the Checker": reply.reason}))
        return self._try_again(state, replace(now, shown=result), f"A reviewer said: {reply.reason}")

    # ---------- writing ----------

    @staticmethod
    def _used(state: State) -> list[Step]:
        return [x for x in state["steps"] if x.number in state["used"]]

    def _plain(self, facts: list[F.Fact], used: list[Step], cause: bool = False, always: bool = False) -> str:
        """An answer written by code. The Writer gets it for "why" and provider steps, whose wording follows a fixed pattern.
        cause: the user asked why. always: the Writer failed twice, so show it for any question (approved by Han, 2026-12-25)."""
        if not always and not cause and not any(x.is_why or x.providers for x in used):
            return ""
        steps, start = [], 0
        for i in range(len(used)):
            end = len(self._facts(used[: i + 1], among=used))
            steps.append((facts[start:end], used[i].measures[0].name, used[i].plan.rank, used[i].providers))
            start = end
        return " ".join([F.plain_answer(steps), *self._compared_in_words(used)]).strip()

    def _compared_in_words(self, used: list[Step]) -> list[str]:
        """Which side is higher, worked out by code (chosen by Han, 2026-12-26)."""
        said = []
        for x in used:
            if x.is_why or not x.result:
                continue
            rule = self.catalog.config["rules"]["small_group"]
            small = {k for k, v in x.sizes.items() if v.is_small(rule)} if x.measures[0].unit not in ("dollars", "claims") else set()
            found = F.comparisons(x.measures[:2], x.plan.group_by, x.result.rows, small)
            said += [f"Step {x.number}, {x.about}: {f}" for f in found] if len(used) > 1 else found
        return said

    def _facts(self, used: list[Step], among: list[Step] | None = None) -> list[F.Fact]:
        """One numbered list over all steps. If two steps hold the same measure for different members or years,
        a sentence has to name which one it means."""
        facts: list[F.Fact] = []
        every = among or used
        for x in used:
            start = len(facts)
            facts += self._facts_of(x, every, len(facts) + 1)
            for f in facts[start:]:
                f.step = x.number
                f.partial = bool(x.plan.rank and x.measures and f.measure != x.measures[0].name)
            if x.plan.action != "custom_sql":
                for f in facts[start:]:
                    f.covers = (*x.plan.group_by, *(f.column for f in x.plan.filters), *(["claim_type", "therapeutic_class"] if x.is_why else []),
                                *(["provider_specialty", "state"] if x.providers else []),
                                *set.intersection(*(self.catalog.covers_by_itself(m) for m in x.plan.metrics)))
                    if providers.STATE in f.covers:
                        f.covers += ("state",)
        return facts

    def _facts_of(self, x: Step, every: list[Step], first: int) -> list[F.Fact]:
        facts: list[F.Fact] = []
        same = [y for y in every if y is not x and {m.name for m in y.measures} & {m.name for m in x.measures}]
        must = [f.values[0] for f in x.plan.filters if len(f.values) == 1 and f.op == "in"
                and any(f not in y.plan.filters for y in same)]
        if len(x.plan.years) == 1 and any(y.plan.years != x.plan.years for y in same):
            must.append(str(x.plan.years[0]))
        if x.is_why:
            name = CHANGES[x.plan.metrics[0]][0] + "".join(f" for {', '.join(map(str, f.values))}" for f in x.plan.filters)
            year = next(y for y in x.plan.years if y != x.plan.base_year)
            facts += F.why_facts(x.splits, name, x.plan.base_year, year, first + len(facts))
            return facts
        facts += F.build(x.measures, x.plan.group_by, x.result.rows, x.sizes, first + len(facts),
                         x.about if len(every) > 1 else "", tuple(must), F.MAX_FACTS // len(every),
                         self.catalog.config["rules"]["small_group"])
        for f in facts:  # a code says nothing to most people, so its reason goes with it
            if code := next((g for g in f.groups if g in x.meanings), None):
                f.meaning += f" (reason: {x.meanings[code]})"
        facts += F.gap_facts(x.measures[0], x.result.rows, len(x.groups), x.plan.rank, first + len(facts))
        facts += F.provider_facts(x.providers, [str(r[0]) for r in x.result.rows] if x.groups[:1] == [providers.COLUMN] else [],
                                  first + len(facts))
        return facts

    def write(self, state: State, usage: Usage) -> dict:
        if "draft" not in state and (ready := self._written_ahead(state, usage)):
            return ready
        used, update = self._used(state), {}
        if "facts" not in state:
            update = {"facts": self._facts(used)}
        facts = update.get("facts") or state["facts"]
        scope, labels = self._scope(used, state["question"]), self._labels(used)
        first = used[0].plan
        split_by = self.catalog.columns_for(first.metrics[0]) if first.metrics and first.metrics[0] in self.catalog.metrics else ["year", "payer_type", "state", "age_band"]
        names = ", ".join(dict.fromkeys(m.name for x in used for m in x.measures))
        system = prompts.WRITER.format(years=", ".join(map(str, scope.years)), can_ask=f"{names} by {', '.join(split_by)}")
        message = (f"QUESTION\n{as_data(state['question'])}\n\nSTEPS\n"
                   + "\n".join(f"{x.number}. {as_data(x.plan.reason)} {as_data(self._definitions(x))}" for x in used)
                   + "\n\nFACTS\n" + "\n".join(f"[{f.id}] {f.meaning} = {f.text}" for f in facts))
        if plain := self._plain(facts, used, bool(ASKS_CAUSE.search(state["question"]))):
            message += "\n\nPLAIN ANSWER (checked. Keep what it says and its fact IDs. You may only make it read better)\n" + plain
        if compared := self._compared_in_words(used):
            message += "\n\nCOMPARISONS (worked out by code and correct. Use these for any statement about which side is higher, and give the numbers from the facts)\n" + "\n".join(compared)
        if caveats := self._caveats(used):
            message += "\n\nWARNINGS (shown to the user separately)\n" + "\n".join(caveats)
        if state.get("unanswered"):
            message += "\n\nNOT ANSWERED (told to the user separately, so leave it out)\n" + "\n".join(map(as_data, state["unanswered"]))
        if state.get("draft_problem"):
            message += (f"\n\nYour last reply was refused.\nReply: {state['draft'].model_dump_json()}\n"
                        f"Reason: {state['draft_problem']}\nWrite it again.")
        d = self.model.ask("writer", system, message, WriterReply, usage)
        d.answer = F.link(d.answer, facts)
        # Points are optional, so one that fails the check is dropped. The answer itself has to pass.
        points = [F.link(p, facts) for p in d.points]
        guess = [p for p in points if re.search(r"\bcontribut", p, re.I) and not any(x.is_why for x in used)]
        d.points = [p for p in points if not F.problem_with(p, facts, scope, labels) and p not in guess][:3]
        dropped = [p for p in points if p not in d.points]
        if "[F" not in d.answer and d.points and not F.problem_with(d.answer, facts, scope, labels, need_fact=False):
            d.answer = f"{d.answer.strip()} {d.points.pop(0)}"  # the number was left to the first point, so join them
        # "Which claim is it?" can be answered with a name alone. Code adds the amount, so the answer still shows its number.
        if "[F" not in d.answer and len(used) == 1 and len(used[0].result.rows) == 1 and first.group_by:
            named, unit = checks.group_label(used[0].result.rows[0][0]), used[0].measures[0].unit
            if F.names_group(re.split(r"(?<=[.!?])\s+", d.answer.strip())[-1], named):
                d.answer = d.answer.strip().rstrip(".!") + (f", with [F1] {unit}." if unit in ("claims", "members", "days") else ", at [F1].")
        return {**update, "draft": d, "dropped_points": dropped}

    def _scope(self, used: list[Step], question: str) -> F.Scope:
        # The user's own "top 3" may be repeated, in those words.
        phrases = [f"{w} {n}" for w, n in re.findall(r"\b(top|bottom|first|highest|lowest) (\d{1,2})\b", question, re.I)]
        # So may the user's own "two providers" or "3 states".
        phrases += re.findall(rf"\b(?:{COUNT_WORDS}|\d{{1,2}}) [a-z]+\b", question, re.I)
        # And the user's own cut-off as a percent, with the words that make it one. A bare "12%" could be a wrong answer.
        phrases += re.findall(r"\b(?:top|bottom|highest|lowest|costliest|cheapest|(?:most|least) \w+) \d{1,3}(?:%| percent\b)", question, re.I)
        # And the user's own age limit, such as "over 40".
        phrases += re.findall(r"\b(?:(?:over|under|above|below|aged?|(?:older|younger) than|at least|at most) \d{1,3}|\d{1,3} (?:or|and) (?:older|over|younger|under))\b",
                              question, re.I)
        phrases += [x.lower() for x in phrases]
        return F.Scope(sorted({y for x in used for y in x.plan.years}), [f for x in used for f in x.plan.filters],
                       tuple(F.named_groups(self.catalog, question)), tuple(phrases))

    @staticmethod
    def _labels(used: list[Step]) -> list[str]:
        """Names that may be written although they contain digits, such as an age band."""
        labels = set()
        for x in used:
            named = [(c, r[i]) for i, c in enumerate(x.groups) for r in x.result.rows]
            named += [("part", g) for z in x.splits for g, _ in z.groups] + [(providers.COLUMN, k) for k in x.providers]
            named += [(f.column, int(v) if v.isdigit() else v) for f in x.plan.filters if f.op == "in" for v in f.values]
            for column, v in named:
                labels.add(checks.group_label(v))
                if isinstance(v, int):  # a short number is only a name together with its column, as in "tier 4"
                    word = column.split("_")[-1]
                    labels |= {f"{w} {v}" for w in (word, word.capitalize())}
            # A number that is part of what was asked for, as in "within 30 days", may be repeated with its next word.
            for m in x.measures:
                labels.add(m.name)  # its numbers were checked against the question when it was made
                for number, word in re.findall(r"(\d+)[ -]([a-z]+)", m.name.lower()):
                    labels |= {f"{number} {word}", f"{number}-{word}", f"{number}-{word.rstrip('s')}"}
        return sorted(labels)

    def _definitions(self, x: Step) -> list[str]:
        return [f"{m.name}: {self.catalog.metrics[m.key]['meaning']}" for m in x.measures if m.key in self.catalog.metrics]

    def _caveats(self, used: list[Step]) -> list[str]:
        found: list[str] = []
        found += ["Fraud labels in this data were assigned at random."] if any(
            x.checks.get("fraud labels") == "counted only" for x in used) else []
        if len(used) == 1 and used[0].plan.filters and used[0].plan.action != "custom_sql":  # with several steps, each one's title already says it
            found.append("Covers only " + ", ".join(
                f"{f.column.replace('_', ' ')} {'at least ' if f.op == 'at_least' else 'at most ' if f.op == 'at_most' else ''}"
                + " or ".join(map(str, f.values)) for f in used[0].plan.filters) + ".")
        for x in used:
            if left := x.checks.get("left out of the ranking"):
                rule = self.catalog.config["rules"]["small_group"]
                found.append(f"Left out of the ranking, because a group needs at least {rule['min_claims']} claims and "
                             f"{rule['min_members']} members: {left}.")
            if most := x.checks.get("most claims by number"):
                found.append(f"Ranked by dollars paid. The most claims by number: {most}.")
            where = [v for f in x.plan.filters if f.column == "state" for v in f.values]
            if where and x.providers:
                found.append(f"{', '.join(where)} is where the members live. The provider can be in another state.")
            if where := [v for f in x.plan.filters if f.column == providers.STATE for v in f.values]:
                found.append(f"{', '.join(where)} is where the provider is. The members can live in another state.")
            if tied := x.checks.get("tied"):
                found.append(f"Tied: {tied} have the same number, so more groups are shown than you asked for.")
            if x.is_why:
                found += ["Volume, mix and average cost show what contributed to the change. They do not prove what caused it.",
                          "Mix is measured between " + " and ".join(
                              {"medical": "claim types for medical", "pharmacy": "drug classes for pharmacy"}[z.part] for z in x.splits)
                          + ". Other groupings would split the change differently."]
                found += [c for m in CHANGES[x.plan.metrics[0]][1] for c in self.catalog.metrics[m]["caveats"]]
                continue
            shown = [x.providers[str(r[0])] for r in x.result.rows if x.providers and str(r[0]) in x.providers]
            if len({p.specialty for p in shown}) > 1:
                found.append("These providers have different specialties, so each one is also compared with its own specialty.")
            for note in F.notes(self.catalog, x.measures, x.plan.group_by, x.sizes, x.compared):
                general = any(note in self.catalog.metrics.get(m.key, {}).get("caveats", []) for m in x.measures)
                found.append(note if general or len(used) == 1 else f"Step {used.index(x) + 1}: {note}")
        return list(dict.fromkeys(found))

    def check_numbers(self, state: State, usage: Usage) -> dict:
        d, used = state["draft"], self._used(state)
        common = (state["facts"], self._scope(used, state["question"]), self._labels(used))
        found = [p for t in [d.answer, *d.points] for p in F.problems_with(t, *common)]
        found += filter(None, [self._left_unsaid(d.answer, state["facts"], used)])
        if problem := " ".join(dict.fromkeys(found)):
            plain = self._plain(state["facts"], used, always=True)
            if state["rewrites"] and plain and not F.problems_with(plain, *common) and not self._left_unsaid(plain, state["facts"], used):
                # The results are right and only the wording failed twice, so show code's own wording.
                return {"draft": d.model_copy(update={"answer": plain, "points": []}), "draft_problem": "", "status": "answered"}
            return {"draft_problem": problem, "rewrites": state["rewrites"] + 1}
        return {"draft_problem": "", "status": "answered"}

    @staticmethod
    def _left_unsaid(answer: str, facts: list, used: list[Step]) -> str | None:
        """What an answer has to say: the largest contributor to a change, and who a provider is."""
        if re.search(r"\bcontribut", answer, re.I) and not any(x.is_why for x in used):
            return "Nothing here measures what contributed to a change. Only say how the numbers changed."
        for f in facts:
            if f.meaning.startswith("LARGEST CONTRIBUTOR") and f"[{f.id}]" not in answer:
                return f"The answer field must name the largest contributor, with [{f.id}]."
        for x in used:
            for npi, p in x.providers.items():
                if npi in answer and not (F.names_group(answer, p.specialty) and F.names_group(answer, p.state)):
                    return f"Say who provider {npi} is the first time you name it: {p.specialty}, {p.state}."
        return None

    def give_up(self, state: State, usage: Usage) -> dict:
        failed = [x for x in state["steps"] if x.problem]
        if state.get("draft_problem"):
            why = "The numbers in my written answer did not pass the final check, so I am not showing it."
        elif failed:
            why = f"I could not get a result that passed the checks, so I have no verified answer. Last problem: {failed[-1].problem}"
        else:
            why = "I could not turn that into a plan the data supports. Try naming one measure, one grouping and a year."
        return {"status": "unverified", "message": why}

    # ---------- result ----------

    @staticmethod
    def _table(x: Step) -> list[list[str]]:
        n, rows = len(x.groups), []
        for r in x.result.rows:
            who = x.providers.get(str(r[x.groups.index(providers.COLUMN)])) if x.providers else None
            rows.append([checks.group_label(v) for v in r[:n]] + ([who.specialty, who.state] if who else ["", ""] if x.providers else [])
                        + ([x.meanings.get(str(r[x.groups.index("denial_code")]), "")] if x.meanings else [])
                        + [F.show(None if v is None else float(v), m.unit) for v, m in zip(r[n:], x.measures)])
        return rows

    @staticmethod
    def _columns(x: Step) -> list[str]:
        named = ["Provider (NPI)" if c == providers.COLUMN else c.replace("_", " ").capitalize() for c in x.groups]
        return named + (["Specialty", "State"] if x.providers else []) + (["Reason"] if x.meanings else []) + [m.name for m in x.measures]

    def _details(self, x: Step) -> dict:
        rule = self.catalog.config["rules"]["small_group"]
        rate = bool(x.measures) and x.measures[0].unit not in ("dollars", "claims") and not x.is_why
        small = [rate and bool(z) and z.is_small(rule) for z in (x.sizes.get(tuple(checks.group_label(v) for v in r[:len(x.groups)])) for r in x.result.rows)]
        return {"columns": self._columns(x), "groups": len(x.groups), "small": small if x.groups else [],
                "rows": self._table(x), "definitions": self._definitions(x), "route": x.route, "assumptions": x.assumptions,
                "checks": x.checks, "sql": x.sql, "claims_used": sum(z.claims or 0 for z in x.sizes.values())}

    def _finish(self, s: State) -> Answer:
        if s["status"] != "answered":
            last = s["steps"][-1] if s["steps"] else None
            route = last.route if last else "declined" if s["status"] == "declined" else ""
            return Answer(s["status"], s["message"], sql=last.sql if last else "", route=route)
        used, facts, d = self._used(s), s["facts"], s["draft"]
        # The next question holds no facts, so one with a stray number is dropped rather than shown.
        bad = F.problem_with(d.next_question, facts, self._scope(used, s["question"]), self._labels(used), need_fact=False)
        details = [self._details(x) for x in used]
        return Answer("answered", F.fill(d.answer, facts), [F.fill(p, facts) for p in d.points], s.get("unanswered", []),
                      self._caveats(used), "" if bad else F.fill(d.next_question, facts),
                      [{"reason": x.plan.reason, "about": x.about, **y} for x, y in zip(used, details)],
                      **{k: v for k, v in details[-1].items() if k not in ("groups", "small")},
                      requests=[x.plan.model_dump(include=KEPT) for x in used])

    def _save(self, question: str, answer: Answer, usage: Usage):
        answer.run_id = self.runs.add({**asdict(answer), "question": question, "data_version": self.version, "model_calls": usage.log,
                                       "input_tokens": usage.input_tokens, "output_tokens": usage.output_tokens}, self.who)
