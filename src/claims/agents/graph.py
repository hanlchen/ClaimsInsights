"""The agent graph and its single entry point, Assistant.ask()."""

import json
import os
import re
import time
import uuid
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Literal, TypedDict

os.environ["LANGSMITH_TRACING"] = os.environ["LANGCHAIN_TRACING_V2"] = "false"  # nothing leaves the machine

from langgraph.graph import END, START, StateGraph  # noqa: E402

from claims import facts as F  # noqa: E402
from claims import checks, metrics  # noqa: E402
from claims.agents import prompts  # noqa: E402
from claims.agents.model import BedrockModel, LimitReached, ModelFailed, Usage, load_config  # noqa: E402
from claims.build_sql import metric_sql  # noqa: E402
from claims.ledger import LedgerError, OverBudget  # noqa: E402
from claims.lineage import CannotTrace, claims_behind  # noqa: E402
from claims.plan import DATA_RULES, PERIOD_QUESTION, Catalog, Part, Plan, Strict  # noqa: E402
from claims.safety.database import Database, QueryFailed, Result  # noqa: E402
from claims.safety.sql_guard import UnsafeSQL, check, views_used, without_order  # noqa: E402

RUN_LOG = metrics.ROOT / "logs" / "runs.jsonl"
MAX_RETRIES = 2
KEEP_FOR_WRITER = 2  # model calls held back, so a long question can still be answered with what it has
MAX_QUESTION = 1000


class SQLReply(Strict):
    sql: str
    name: str
    unit: Literal["percent", "dollars", "days", "claims", "members", "number"]
    kind: Literal["total", "average", "rate"]
    assumptions: list[str]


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

    @property
    def about(self) -> str:
        """The filters and period, in words."""
        words = [f"{f.column.replace('_', ' ')} {' or '.join(f.values)}" if f.op == "in" else
                 f"{f.column.replace('_', ' ')} {f.op.replace('_', ' ')} {f.values[0]}" for f in self.plan.filters]
        if "year" not in self.plan.group_by:
            words.append(" and ".join(map(str, self.plan.years)))
        return ", ".join(words)


class State(TypedDict, total=False):
    question: str
    plan: Plan
    plan_problem: str
    plan_tries: int       # tries at the current decision
    looked_twice: bool    # a missing column has been looked for a second time
    steps: list           # every Step so far, with or without a result
    used: list            # numbers of the steps the answer is based on
    unanswered: list      # parts of the question that nothing answers, with the reason
    current: Step         # the custom step being worked on
    problem: str          # why its SQL has to be written again
    retries: int
    facts: list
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
    def __init__(self, model=None, db: Database | None = None, log: Path = RUN_LOG):
        self.db = db or Database()
        self.model = model or BedrockModel()
        self.catalog = Catalog(metrics.load(), self.db)
        self.log = log
        self.limits = load_config()["limits"]

    # ---------- entry point ----------

    def ask(self, question: str, earlier: Asked | None = None, progress: Callable[[str], None] = lambda s: None) -> Answer:
        started = time.monotonic()
        usage = Usage(calls=earlier.calls, dollars=earlier.dollars) if earlier else Usage()
        trace: list[dict] = []
        question = question.strip()[:MAX_QUESTION]
        state: State = {"question": question, "retries": 0, "rewrites": 0, "plan_tries": 0, "steps": []}
        if earlier:
            state["question"] = (f"{earlier.question}\n(You asked: {earlier.clarification}\nThe user replied: {question})")
        try:
            if not question:
                answer = Answer("clarify", "What would you like to know?")
            else:
                answer = self._finish(self._graph(usage, trace, progress).invoke(state, {"recursion_limit": 80}))
        except LimitReached as e:
            answer = Answer("stopped", f"{e} I stopped without a checked answer.")
        except (OverBudget, LedgerError, ModelFailed) as e:
            answer = Answer("stopped", str(e))
        answer.calls, answer.dollars = usage.calls, usage.dollars
        answer.seconds, answer.trace = round(time.monotonic() - started, 1), trace
        self._save(state["question"], answer, usage)
        return answer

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

    def plan(self, state: State, usage: Usage) -> dict:
        """Choose the next action. Code decides whether it may be done."""
        steps, question = state["steps"], state["question"]
        with_result = [x.number for x in steps if not x.problem]
        out_of_room = len(steps) >= self.limits["steps_per_question"] or not self._room(usage, 1)
        if out_of_room and not self._room(usage, 0):  # no call to spare for planning: use what there is
            return self._end_with(with_result, state)

        message = f"QUESTION\n{as_data(question)}"
        if steps:
            message += "\n\nSTEPS DONE\n" + "\n\n".join(self._for_planner(x) for x in steps)
            message += ("\n\nNo more steps can be run. Use the action finish now." if out_of_room else
                        "\n\nChoose the next action. If every part of the question has a result, use finish.")
        if state.get("plan_problem"):
            message += (f"\n\nYour last action cannot be done.\nAction: {state['plan'].model_dump_json()}\n"
                        f"Problem: {state['plan_problem']}\nChoose again.")
        rules = "\n".join(f"  {k}: {v}" for k, v in DATA_RULES.items())
        plan = self.model.ask("planner", prompts.PLANNER.format(catalog=self.catalog.describe(), rules=rules), message, Plan, usage)
        self._tidy(plan, steps)
        tries = state["plan_tries"] + 1
        update = {"plan": plan, "plan_problem": "", "plan_tries": tries}

        def refuse(problem: str) -> dict:
            if tries < 2:
                return {**update, "plan_problem": problem}
            return {**update, **self._end_with(with_result, state, plan)}

        if out_of_room and plan.action != "finish":
            return {**update, **self._end_with(with_result, state, plan)}
        if problem := self.catalog.problem_with(plan) or self.catalog.not_what_was_asked(plan, question):
            return refuse(problem)
        if tries == 1 and (problem := self.catalog.listed_in_request(plan)):  # advice, so it is given only once
            return refuse(problem)

        if plan.action == "finish":
            if problem := self._problem_with_finish(plan, steps, question, out_of_room):
                if tries >= 2 and "reads the column for it" in problem:
                    return {**update, "status": "unverified"}
                return refuse(problem)
            used = sorted({p.step for p in plan.parts if p.step})
            unanswered = [self._why_not(p) for p in plan.parts if not p.step]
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
            return {**update, "status": "declined", "message": f"{plan.message.strip()}\n\nReason: {self._reason(plan)}.".strip()}

        if plan.action == "ask_user":
            ask = plan.message or "Could you say more exactly what you want to know?"
            if not plan.years and "2021" not in ask:
                ask += " " + PERIOD_QUESTION
            return {**update, "status": "clarify", "message": ask}
        if not plan.years:  # decided by code: the app never picks a period
            return {**update, "status": "clarify", "message": PERIOD_QUESTION}
        if any(plan.same_work(x.plan) for x in steps):
            return refuse("That step has already been run. Use its result, run a different step, or finish.")
        update["plan_tries"] = 0
        if plan.action == "custom_sql":
            return {**update, "current": Step(len(steps) + 1, plan, "custom calculation"), "problem": "", "retries": 0}
        return update

    def _room(self, usage: Usage, calls: int) -> bool:
        """Whether this many more calls still leave enough for writing the answer."""
        return usage.calls + calls + KEEP_FOR_WRITER <= self.limits["calls_per_question"] - 1

    def _tidy(self, plan: Plan, steps: list[Step]):
        plan.years = sorted(set(plan.years))
        if not plan.years and steps and plan.action in ("run_step", "custom_sql"):
            plan.years = steps[-1].plan.years  # the user gave the period once
        plan.metrics, plan.group_by = list(dict.fromkeys(plan.metrics)), list(dict.fromkeys(plan.group_by))
        # A split with only one possible value adds nothing. A cut-off such as "at least 5" asks about everyone above
        # it together. Split into 5, 6 and so on, one part could be described as the whole.
        single = {f.column for f in plan.filters if f.op != "in" or len(f.values) == 1}
        single |= {"year"} if len(plan.years) == 1 else set()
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
        return (f"{head}\n{', '.join(p.group_by + [m.name for m in x.measures])}\n"
                + "\n".join(as_data(row) for row in rows[:30]) + more)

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
        used = [done[p.step].sql for p in plan.parts if p.step]
        if used and len(used) == len(plan.parts) and (word := self.catalog.amount_left_out(question, used)):
            return f"The user asked about {word!r}, and no step you listed reads the column for it. Run a custom_sql step that does."
        return None

    @staticmethod
    def _reason(p: Plan | Part) -> str:
        detail = p.decline_detail.strip()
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
        part = all("part_of" in m[k] for k in plan.metrics)
        done = Step(len(state["steps"]) + 1, plan, "part of an approved rate" if part else "approved metric")
        done.sql = metric_sql(self.catalog, plan)
        try:
            self._run_metric(done)
        except (UnsafeSQL, QueryFailed, checks.CheckFailed) as e:
            done.problem = str(e)
        return {"steps": state["steps"] + [done]}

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
        done.sizes = checks.group_sizes(self.catalog, plan, self.db)
        done.measures = [F.Measure(k, m[k]["name"], m[k]["unit"]) for k in plan.metrics]
        if plan.rank:
            result = Result(result.columns, self._ranked(done, result.rows))
        done.checks["small groups"] = self._small(done.sizes)
        done.result = result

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
                        f"Reason: {as_data(state['problem'])}\nFix that and write the whole query again.")
        reply = self.model.ask("analyst", prompts.ANALYST.format(schema=self.catalog.schema()), message, SQLReply, usage)
        try:
            found = self._run_custom(plan, reply, state["question"])
        except (UnsafeSQL, QueryFailed, checks.CheckFailed, CannotTrace) as e:
            return self._try_again(state, replace(now, sql=reply.sql), str(e))
        return {"current": replace(now, sql=reply.sql, **found), "problem": ""}

    def _try_again(self, state: State, now: Step, problem: str) -> dict:
        retries = state["retries"] + 1
        if retries > MAX_RETRIES:
            return self._record(state, now, problem)
        return {"current": now, "problem": problem, "retries": retries}

    @staticmethod
    def _record(state: State, now: Step, problem: str = "") -> dict:
        return {"steps": state["steps"] + [replace(now, problem=problem)], "current": None, "problem": problem}

    def _run_custom(self, plan: Plan, reply: SQLReply, question: str) -> dict:
        sql = check(reply.sql)
        done = {"fraud labels": checks.fraud_only_counted(sql, plan.group_by), "joins repeat no claims": checks.joins_repeat_no_claims(sql, self.db),
                "claim statuses": checks.right_statuses(sql, checks.about_statuses(question, plan.custom_request), self.db), "group names": checks.readable_groups(sql),
                "cost": checks.cost_is_paid(sql, question), "year": checks.year_is_service_year(sql, question), "each member counted once": checks.members_counted_once(sql, self.db)}
        result = self.db.run(sql)
        want = plan.group_by + ["value"]
        if [c.lower() for c in result.columns] != want:
            raise checks.CheckFailed(f"The columns must be exactly {', '.join(want)}, in that order. Got {', '.join(result.columns)}.")
        if not result.rows or all(r[-1] is None for r in result.rows):
            raise checks.CheckFailed("The query found nothing. Check the filters.")
        try:
            values = [None if r[-1] is None else float(r[-1]) for r in result.rows]
        except (TypeError, ValueError):
            raise checks.CheckFailed("value must be a number.") from None
        known = " ".join([question, *(v for f in plan.filters for v in f.values), *map(str, plan.years)])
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
        return {"result": Result(plan.group_by + ["value"], rows), "sizes": sizes, "checks": done,
                "measures": [F.Measure("custom", reply.name.strip(), reply.unit)], "assumptions": self._assumptions(done["claim statuses"], reply.assumptions)}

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
                   f"NAME: {as_data(m.name)}  UNIT: {m.unit}\nASSUMPTIONS: {as_data(now.assumptions)}\n\n"
                   f"RESULT COLUMNS\n{', '.join(result.columns)}\nRESULT ROWS ({len(result.rows)}, first 30 shown)\n"
                   + "\n".join(as_data(list(r)) for r in result.rows[:30]))
        system = prompts.CHECKER.format(schema=self.catalog.schema(views=views_used(now.sql)))
        reply = self.model.ask("checker", system, message, CheckReply, usage)
        if reply.passes:
            return self._record(state, replace(now, checks={**now.checks, "reviewed by the Checker": reply.reason}))
        return self._try_again(state, now, f"A reviewer said: {reply.reason}")

    # ---------- writing ----------

    @staticmethod
    def _used(state: State) -> list[Step]:
        return [x for x in state["steps"] if x.number in state["used"]]

    def _facts(self, used: list[Step]) -> list[F.Fact]:
        """One numbered list over all steps. If two steps hold the same measure for different members or years,
        a sentence has to name which one it means."""
        facts: list[F.Fact] = []
        for x in used:
            same = [y for y in used if y is not x and {m.name for m in y.measures} & {m.name for m in x.measures}]
            must = [f.values[0] for f in x.plan.filters if len(f.values) == 1 and f.op == "in"
                    and any(f not in y.plan.filters for y in same)]
            if len(x.plan.years) == 1 and any(y.plan.years != x.plan.years for y in same):
                must.append(str(x.plan.years[0]))
            facts += F.build(x.measures, x.plan.group_by, x.result.rows, x.sizes, len(facts) + 1,
                             x.about if len(used) > 1 else "", tuple(must), F.MAX_FACTS // len(used))
        return facts

    def write(self, state: State, usage: Usage) -> dict:
        used, update = self._used(state), {}
        if "facts" not in state:
            update = {"facts": self._facts(used)}
        facts = update.get("facts") or state["facts"]
        scope, labels = self._scope(used, state["question"]), self._labels(used)
        first = used[0].plan
        split_by = self.catalog.columns_for(first.metrics[0]) if first.metrics else ["year", "payer_type", "state", "age_band"]
        names = ", ".join(dict.fromkeys(m.name for x in used for m in x.measures))
        system = prompts.WRITER.format(years=", ".join(map(str, scope.years)), can_ask=f"{names} by {', '.join(split_by)}")
        message = (f"QUESTION\n{as_data(state['question'])}\n\nSTEPS\n"
                   + "\n".join(f"{x.number}. {as_data(x.plan.reason)} {as_data(self._definitions(x))}" for x in used)
                   + "\n\nFACTS\n" + "\n".join(f"[{f.id}] {f.meaning} = {f.text}" for f in facts))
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
        d.points = [p for p in points if not F.problem_with(p, facts, scope, labels)][:3]
        dropped = [p for p in points if p not in d.points]
        if "[F" not in d.answer and d.points and not F.problem_with(d.answer, facts, scope, labels, need_fact=False):
            d.answer = f"{d.answer.strip()} {d.points.pop(0)}"  # the number was left to the first point, so join them
        # "Which claim is it?" can be answered with a name alone. Code adds the amount, so the answer still shows its number.
        if "[F" not in d.answer and len(used) == 1 and len(used[0].result.rows) == 1 and first.group_by:
            named = checks.group_label(used[0].result.rows[0][0])
            if F.names_group(d.answer, named):
                d.answer = f"{d.answer.strip()} The number for {named} is [F1]."
        return {**update, "draft": d, "dropped_points": dropped}

    @staticmethod
    def _scope(used: list[Step], question: str) -> F.Scope:
        # The user's own "top 3" may be repeated, in those words.
        phrases = [f"{w} {n}" for w, n in re.findall(r"\b(top|bottom|first|highest|lowest) (\d{1,2})\b", question, re.I)]
        phrases += [x.lower() for x in phrases]
        return F.Scope(sorted({y for x in used for y in x.plan.years}), [f for x in used for f in x.plan.filters], tuple(phrases))

    @staticmethod
    def _labels(used: list[Step]) -> list[str]:
        """Names that may be written although they contain digits, such as an age band."""
        labels = set()
        for x in used:
            named = [(c, r[i]) for i, c in enumerate(x.plan.group_by) for r in x.result.rows]
            named += [(f.column, int(v) if v.isdigit() else v) for f in x.plan.filters if f.op == "in" for v in f.values]
            for column, v in named:
                labels.add(checks.group_label(v))
                if isinstance(v, int):  # a short number is only a name together with its column, as in "tier 4"
                    word = column.split("_")[-1]
                    labels |= {f"{w} {v}" for w in (word, word.capitalize())}
            # A number that is part of what was asked for, as in "within 30 days", may be repeated with its next word.
            for m in x.measures:
                for number, word in re.findall(r"(\d+)[ -]([a-z]+)", m.name.lower()):
                    labels |= {f"{number} {word}", f"{number}-{word}", f"{number}-{word.rstrip('s')}"}
        return sorted(labels)

    def _definitions(self, x: Step) -> list[str]:
        return [f"{m.name}: {self.catalog.metrics[m.key]['meaning']}" for m in x.measures if m.key in self.catalog.metrics]

    def _caveats(self, used: list[Step]) -> list[str]:
        found = ["Fraud labels in this data were assigned at random."] if any(
            x.checks.get("fraud labels") == "counted only" for x in used) else []
        for x in used:
            if left := x.checks.get("left out of the ranking"):
                rule = self.catalog.config["rules"]["small_group"]
                found.append(f"Left out of the ranking, because a group needs at least {rule['min_claims']} claims and "
                             f"{rule['min_members']} members: {left}.")
            if tied := x.checks.get("tied"):
                found.append(f"Tied: {tied} have the same number, so more groups are shown than you asked for.")
            for note in F.notes(self.catalog, x.measures, x.plan.group_by, x.sizes):
                general = any(note in self.catalog.metrics.get(m.key, {}).get("caveats", []) for m in x.measures)
                found.append(note if general or len(used) == 1 else f"Step {used.index(x) + 1}: {note}")
        return list(dict.fromkeys(found))

    def check_numbers(self, state: State, usage: Usage) -> dict:
        d, used = state["draft"], self._used(state)
        common = (state["facts"], self._scope(used, state["question"]), self._labels(used))
        problem = next(filter(None, (F.problem_with(t, *common) for t in [d.answer, *d.points])), None)
        if problem:
            return {"draft_problem": problem, "rewrites": state["rewrites"] + 1}
        return {"draft_problem": "", "status": "answered"}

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
        n = len(x.plan.group_by)
        return [[checks.group_label(v) for v in r[:n]] +
                [F.show(None if v is None else float(v), m.unit) for v, m in zip(r[n:], x.measures)] for r in x.result.rows]

    def _details(self, x: Step) -> dict:
        return {"columns": [c.replace("_", " ").capitalize() for c in x.plan.group_by] + [m.name for m in x.measures],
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
                      [{"reason": x.plan.reason, "about": x.about, **y} for x, y in zip(used, details)], **details[-1])

    def _save(self, question: str, answer: Answer, usage: Usage):
        self.log.parent.mkdir(parents=True, exist_ok=True)
        row = {"id": uuid.uuid4().hex, "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
               "question": question, **asdict(answer), "model_calls": usage.log,
               "input_tokens": usage.input_tokens, "output_tokens": usage.output_tokens}
        with open(self.log, "a") as f:
            f.write(json.dumps(row, default=str) + "\n")
