"""The agent graph and its single entry point, Assistant.ask()."""

import json
import os
import re
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Literal, TypedDict

os.environ["LANGSMITH_TRACING"] = os.environ["LANGCHAIN_TRACING_V2"] = "false"  # nothing leaves the machine

from langgraph.graph import END, START, StateGraph  # noqa: E402

from claims import facts as F  # noqa: E402
from claims import checks, metrics  # noqa: E402
from claims.agents import prompts  # noqa: E402
from claims.agents.model import BedrockModel, LimitReached, ModelFailed, Usage  # noqa: E402
from claims.build_sql import metric_sql  # noqa: E402
from claims.ledger import LedgerError, OverBudget  # noqa: E402
from claims.lineage import CannotTrace, claims_behind  # noqa: E402
from claims.plan import DATA_RULES, PERIOD_QUESTION, Catalog, Plan, Strict  # noqa: E402
from claims.safety.database import Database, QueryFailed, Result  # noqa: E402
from claims.safety.sql_guard import UnsafeSQL, check, views_used, without_order  # noqa: E402

RUN_LOG = metrics.ROOT / "logs" / "runs.jsonl"
MAX_RETRIES = 2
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


class State(TypedDict, total=False):
    question: str
    plan: Plan
    plan_problem: str
    plan_tries: int
    route: str            # approved metric, part of an approved rate, custom calculation, declined
    measures: list
    assumptions: list
    checks: dict
    sql: str
    result: object
    problem: str          # why the SQL has to be written again
    retries: int
    sizes: dict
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
    columns: list[str] = field(default_factory=list)
    rows: list[list[str]] = field(default_factory=list)
    caveats: list[str] = field(default_factory=list)
    next_question: str = ""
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

    # ---------- entry point ----------

    def ask(self, question: str, earlier: Asked | None = None, progress: Callable[[str], None] = lambda s: None) -> Answer:
        started = time.monotonic()
        usage = Usage(calls=earlier.calls, dollars=earlier.dollars) if earlier else Usage()
        trace: list[dict] = []
        question = question.strip()[:MAX_QUESTION]
        state: State = {"question": question, "retries": 0, "rewrites": 0, "plan_tries": 0}
        if earlier:
            state["question"] = (f"{earlier.question}\n(You asked: {earlier.clarification}\nThe user replied: {question})")
        try:
            if not question:
                answer = Answer("clarify", "What would you like to know?")
            else:
                answer = self._finish(self._graph(usage, trace, progress).invoke(state))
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
                trace.append({"step": name, **{k: v.model_dump() if isinstance(v, Strict) else
                                               asdict(v) if hasattr(v, "columns") else v
                                               for k, v in update.items() if k not in ("facts", "sizes")},
                              **({"facts": [asdict(f) for f in update["facts"]]} if "facts" in update else {})})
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
        g.add_conditional_edges("planner", self.after_planner, ["planner", "calculate", "analyst", "give_up", END])
        g.add_conditional_edges("calculate", lambda s: "give_up" if s.get("problem") else "writer", ["writer", "give_up"])
        g.add_conditional_edges("analyst", self.after_sql_step("checker"), ["analyst", "checker", "give_up"])
        g.add_conditional_edges("checker", self.after_sql_step("writer"), ["analyst", "writer", "give_up"])
        g.add_edge("writer", "number_check")
        g.add_conditional_edges("number_check", self.after_numbers, ["writer", "give_up", END])
        g.add_edge("give_up", END)
        return g.compile()

    @staticmethod
    def after_planner(state: State) -> str:
        if state.get("plan_problem"):
            return "planner" if state["plan_tries"] < 2 else "give_up"
        if state.get("status"):
            return END
        return "calculate" if state["plan"].status == "metric" else "analyst"

    @staticmethod
    def after_sql_step(next_step: str):
        def route(state: State) -> str:
            if not state.get("problem"):
                return next_step
            return "analyst" if state["retries"] <= MAX_RETRIES else "give_up"
        return route

    @staticmethod
    def after_numbers(state: State) -> str:
        if not state.get("draft_problem"):
            return END
        return "writer" if state["rewrites"] < 2 else "give_up"

    # ---------- steps ----------

    def plan(self, state: State, usage: Usage) -> dict:
        message = f"QUESTION\n{as_data(state['question'])}"
        if state.get("plan_problem"):
            message += (f"\n\nYour last plan cannot be used.\nPlan: {state['plan'].model_dump_json()}\n"
                        f"Problem: {state['plan_problem']}\nPlan again.")
        rules = "\n".join(f"       {k}: {v}" for k, v in DATA_RULES.items())
        system = prompts.PLANNER.format(catalog=self.catalog.describe(), rules=rules)
        plan = self.model.ask("planner", system, message, Plan, usage)
        plan.years = sorted(set(plan.years))
        plan.metrics, plan.group_by = list(dict.fromkeys(plan.metrics)), list(dict.fromkeys(plan.group_by))
        # A split with only one possible value adds nothing. A cut-off such as "at least 5" asks about everyone above
        # it together. Split into 5, 6 and so on, one part could be described as the whole.
        single = {f.column for f in plan.filters if f.op != "in" or len(f.values) == 1}
        single |= {"year"} if len(plan.years) == 1 else set()
        plan.group_by = [c for c in plan.group_by if c not in single]
        update = {"plan": plan, "plan_problem": "", "plan_tries": state["plan_tries"] + 1}
        if problem := self.catalog.problem_with(plan) or self.catalog.not_what_was_asked(plan, state["question"]):
            return {**update, "plan_problem": problem}
        if plan.status == "decline" and plan.decline_reason == "columns_missing" and state["plan_tries"] == 0:
            return {**update, "plan_problem": (  # look twice before telling a user that the data does not have it
                f"Check again that {plan.decline_detail!r} cannot be worked out from any column listed, for example from a date, "
                "a flag or a count. If it can, use status custom. If it truly cannot, decline again in the same way.")}
        if plan.status == "decline":
            why = (f"a data rule: {DATA_RULES[plan.decline_detail.strip()]}" if plan.decline_reason == "data_rule"
                   else f"the data has no column for {plan.decline_detail.strip().rstrip('.').replace('_', ' ')}")
            return {**update, "route": "declined", "status": "declined",
                    "message": f"{plan.message.strip()}\n\nReason: {why}.".strip()}
        if plan.status == "clarify":
            question = plan.message or "Could you say more exactly what you want to know?"
            if not plan.years and "2021" not in question:
                question += " " + PERIOD_QUESTION
            return {**update, "status": "clarify", "message": question}
        if not plan.years:  # decided by code: the app never picks a period
            return {**update, "status": "clarify", "message": PERIOD_QUESTION}
        if plan.status == "custom":
            return {**update, "route": "custom calculation"}
        part = all("part_of" in self.catalog.metrics[m] for m in plan.metrics)
        return {**update, "route": "part of an approved rate" if part else "approved metric"}

    def calculate(self, state: State, usage: Usage) -> dict:
        """Approved metrics: our code writes the SQL. No model is asked."""
        plan, m = state["plan"], self.catalog.metrics
        sql = metric_sql(self.catalog, plan)
        try:
            result = self.db.run(check(sql))
            if not result.rows:
                return {"sql": sql, "problem": "No claims match those filters."}
            at = len(plan.group_by)
            rates = [checks.rates_in_range([r[at + i] for r in result.rows], m[k]["unit"]) for i, k in enumerate(plan.metrics)]
            done = {"rates are 0 to 100%": "ok" if "ok" in rates else "not a rate",
                    "groups add up to the total": checks.metric_groups_add_up(self.catalog, plan, self.db, result),
                    "joins repeat no claims": checks.joins_repeat_no_claims(sql, self.db)}
        except (UnsafeSQL, QueryFailed, checks.CheckFailed) as e:
            return {"sql": sql, "problem": str(e)}
        sizes = checks.group_sizes(self.catalog, plan, self.db)
        done["small groups"] = self._small(sizes)
        return {"sql": sql, "result": result, "sizes": sizes, "checks": done, "problem": "",
                "measures": [F.Measure(k, m[k]["name"], m[k]["unit"]) for k in plan.metrics]}

    def _small(self, sizes: dict) -> str:
        rule = self.catalog.config["rules"]["small_group"]
        n = sum(s.is_small(rule) for s in sizes.values())
        return f"{n} flagged" if n else "none"

    def analyze(self, state: State, usage: Usage) -> dict:
        """Custom calculations: a model writes the SQL, and code checks it before a second model reviews it."""
        plan = state["plan"]
        message = (f"QUESTION\n{as_data(state['question'])}\n\nPLAN\n"
                   f"{plan.model_dump_json(include={'custom_request', 'years', 'group_by', 'filters'})}\n\n"
                   f"COLUMNS TO RETURN\n{', '.join(plan.group_by + ['value'])}")
        if state.get("problem"):
            message += (f"\n\nYour last query was refused.\nQuery: {as_data(state.get('sql', ''))}\n"
                        f"Reason: {as_data(state['problem'])}\nFix that and write the whole query again.")
        reply = self.model.ask("analyst", prompts.ANALYST.format(schema=self.catalog.schema()), message, SQLReply, usage)
        try:
            found = self._run_custom(plan, reply, state["question"])
        except (UnsafeSQL, QueryFailed, checks.CheckFailed, CannotTrace) as e:
            return {"sql": reply.sql, "problem": str(e), "retries": state["retries"] + 1}
        return {"sql": reply.sql, "problem": "", **found}

    def _run_custom(self, plan: Plan, reply: SQLReply, question: str) -> dict:
        sql = check(reply.sql)
        done = {"fraud labels": checks.fraud_only_counted(sql, plan.group_by), "joins repeat no claims": checks.joins_repeat_no_claims(sql, self.db),
                "claim statuses": checks.right_statuses(sql, question, self.db), "group names": checks.readable_groups(sql),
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
        if not reply.name.strip() or set(re.findall(r"\d+", reply.name)) - set(re.findall(r"\d+", question)):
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
            rows.sort(key=lambda r: -(r[-1] or 0))
        return {"result": Result(plan.group_by + ["value"], rows), "sizes": sizes, "checks": done,
                "measures": [F.Measure("custom", reply.name.strip(), reply.unit)], "assumptions": self._assumptions(done["claim statuses"], reply.assumptions)}

    @staticmethod
    def _assumptions(statuses: str, written: list[str]) -> list[str]:
        """What was assumed about claim statuses is stated by code, from what the query did. The model may misdescribe it."""
        about_status = re.compile(r"\b(status\w*|paid|denied|adjusted|pended|settled)\b", re.I)
        return [f"Claim statuses: {statuses}."] + [a for a in written if not about_status.search(a)][:3]

    def review(self, state: State, usage: Usage) -> dict:
        result, m = state["result"], state["measures"][0]
        message = (f"QUESTION\n{as_data(state['question'])}\n\nQUERY\n{without_order(state['sql'])}\n\n"
                   f"NAME: {as_data(m.name)}  UNIT: {m.unit}\nASSUMPTIONS: {as_data(state['assumptions'])}\n\n"
                   f"RESULT COLUMNS\n{', '.join(result.columns)}\nRESULT ROWS ({len(result.rows)}, first 30 shown)\n"
                   + "\n".join(as_data(list(r)) for r in result.rows[:30]))
        reply = self.model.ask("checker", prompts.CHECKER.format(schema=self.catalog.schema(views=views_used(state["sql"]))), message, CheckReply, usage)
        if reply.passes:
            return {"problem": "", "checks": {**state["checks"], "reviewed by the Checker": reply.reason}}
        return {"problem": f"A reviewer said: {reply.reason}", "retries": state["retries"] + 1}

    def write(self, state: State, usage: Usage) -> dict:
        plan, update = state["plan"], {}
        if "facts" not in state:
            update = {"facts": F.build(state["measures"], plan.group_by, state["result"].rows, state["sizes"])}
        facts = update.get("facts") or state["facts"]
        split_by = self.catalog.columns_for(plan.metrics[0]) if plan.metrics else ["year", "payer_type", "state", "age_band"]
        can_ask = f"{', '.join(m.name for m in state['measures'])} by {', '.join(split_by)}"
        system = prompts.WRITER.format(years=", ".join(map(str, plan.years)), can_ask=can_ask)
        message = (f"QUESTION\n{as_data(state['question'])}\n\nFACTS\n"
                   + "\n".join(f"[{f.id}] {f.meaning} = {f.text}" for f in facts))
        if state.get("draft_problem"):
            message += (f"\n\nYour last reply was refused.\nReply: {state['draft'].model_dump_json()}\n"
                        f"Reason: {state['draft_problem']}\nWrite it again.")
        d = self.model.ask("writer", system, message, WriterReply, usage)
        d.answer = F.link(d.answer, facts)
        # Points are optional, so one that fails the check is dropped. The answer itself has to pass.
        points = [F.link(p, facts) for p in d.points]
        d.points = [p for p in points if not F.problem_with(p, facts, plan, self._labels(state))][:3]
        dropped = [p for p in points if p not in d.points]
        if "[F" not in d.answer and d.points and not F.problem_with(d.answer, facts, plan, self._labels(state), need_fact=False):
            d.answer = f"{d.answer.strip()} {d.points.pop(0)}"  # the number was left to the first point, so join them
        # "Which claim is it?" can be answered with a name alone. Code adds the amount, so the answer still shows its number.
        rows = state["result"].rows
        if "[F" not in d.answer and len(rows) == 1 and plan.group_by:
            named = checks.group_label(rows[0][0])
            if F.names_group(d.answer, named):
                d.answer = f"{d.answer.strip()} The number for {named} is [F1]."
        return {**update, "draft": d, "dropped_points": dropped}

    @staticmethod
    def _labels(state: State) -> list[str]:
        """Group names that appear in the result, such as an age band."""
        n = len(state["plan"].group_by)
        labels = {checks.group_label(v) for r in state["result"].rows for v in r[:n]}
        # A short number is only a name together with its column, as in "tier 4".
        for i, column in enumerate(state["plan"].group_by):
            word = column.split("_")[-1]
            labels |= {f"{w} {r[i]}" for r in state["result"].rows if isinstance(r[i], int) for w in (word, word.capitalize())}
        # A number that is part of what was asked for, as in "within 30 days", may be repeated with its next word.
        for m in state["measures"]:
            for number, word in re.findall(r"(\d+)[ -]([a-z]+)", m.name.lower()):
                labels |= {f"{number} {word}", f"{number}-{word}", f"{number}-{word.rstrip('s')}"}
        return sorted(labels)

    def check_numbers(self, state: State, usage: Usage) -> dict:
        d, common = state["draft"], (state["facts"], state["plan"], self._labels(state))
        problem = next(filter(None, (F.problem_with(t, *common) for t in [d.answer, *d.points])), None)
        if problem:
            return {"draft_problem": problem, "rewrites": state["rewrites"] + 1}
        return {"draft_problem": "", "status": "answered"}

    def give_up(self, state: State, usage: Usage) -> dict:
        if state.get("plan_problem"):
            why = "I could not turn that into a plan the data supports. Try naming one measure, one grouping and a year."
        elif state.get("problem"):
            why = f"I could not get a result that passed the checks, so I have no verified answer. Last problem: {state['problem']}"
        else:
            why = "The numbers in my written answer did not pass the final check, so I am not showing it."
        return {"status": "unverified", "message": why}

    # ---------- result ----------

    def _finish(self, s: State) -> Answer:
        if s["status"] != "answered":
            return Answer(s["status"], s["message"], sql=s.get("sql", ""), route=s.get("route", ""))
        plan, facts, d, measures = s["plan"], s["facts"], s["draft"], s["measures"]
        n = len(plan.group_by)
        rows = [[checks.group_label(v) for v in r[:n]] +
                [F.show(None if v is None else float(v), m.unit) for v, m in zip(r[n:], measures)] for r in s["result"].rows]
        # The next question holds no facts, so one with a stray number is dropped rather than shown.
        follow_up = d.next_question if not F.problem_with(d.next_question, facts, plan, self._labels(s), need_fact=False) else ""
        return Answer(
            "answered", F.fill(d.answer, facts), [F.fill(p, facts) for p in d.points],
            [c.replace("_", " ").capitalize() for c in plan.group_by] + [m.name for m in measures],
            rows, (["Fraud labels in this data were assigned at random."] if s["checks"].get("fraud labels") == "counted only" else [])
            + F.notes(self.catalog, measures, plan.group_by, s["sizes"]), F.fill(follow_up, facts),
            [f"{m.name}: {self.catalog.metrics[m.key]['meaning']}" for m in measures if m.key in self.catalog.metrics],
            s["route"], s.get("assumptions", []), s["checks"], s["sql"], sum(x.claims or 0 for x in s["sizes"].values()))

    def _save(self, question: str, answer: Answer, usage: Usage):
        self.log.parent.mkdir(parents=True, exist_ok=True)
        row = {"id": uuid.uuid4().hex, "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
               "question": question, **asdict(answer), "model_calls": usage.log,
               "input_tokens": usage.input_tokens, "output_tokens": usage.output_tokens}
        with open(self.log, "a") as f:
            f.write(json.dumps(row, default=str) + "\n")
