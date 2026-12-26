"""What the Planner produces, and the code checks on it."""

import re
from typing import Literal

import sqlglot
import yaml
from pydantic import BaseModel, ConfigDict
from sqlglot import exp

from claims import data_catalog
from claims.metrics import ROOT
from claims.safety.database import Database
from claims.safety.sql_guard import ALLOWED_VIEWS
from claims.value_check import ValueCheck

COLUMNS_FILE = ROOT / "config" / "columns.yml"
YEARS = [2021, 2022, 2023]
PERIOD_QUESTION = ("Which period should I use: 2021, 2022, 2023, all three years combined, "
                   "or each year side by side?")

# Where each grouping column lives.
GROUP_SOURCES = {"member": "mart.dim_member", "medical_claim": "mart.fact_medical_claim",
                 "denial": "mart.fact_medical_claim", "provider": "mart.fact_medical_claim", "pharmacy_claim": "mart.fact_pharmacy_claim"}

PLACE = "|".join(["California", "Florida", "Georgia", "Illinois", "Michigan", "North Carolina", "New York", "Ohio", "Pennsylvania", "Texas",
                  "(?-i:CA|FL|GA|IL|MI|NC|NY|OH|PA|TX)", "(?:each|every|which|what) state", "(?:by|per) state"])
PLACES = re.compile(rf"\b(?:{PLACE})\b", re.I)
WHO = r"(?:providers?|doctors?|physicians?|hospitals?|clinics?|facilit(?:y|ies)|\w+ologists?)"
PROVIDER_IN_PLACE = re.compile(rf"\b{WHO}\s+(?:(?:located|based|practicing|that are|who are|is|are)\s+)*(?:in|from|by|per)\s+(?:{PLACE})\b"
                               rf"|\b(?:{PLACE})(?:'s)?[ -](?:based )?{WHO}\b", re.I)

# The only rules that can be a reason to decline. Anything else needs a column that does not exist.
DATA_RULES = {
    "fraud": "fraud labels were assigned at random, so they can be counted but not explained, ranked or predicted",
    "prediction": "this app describes 2021 to 2023 and does not predict",
    "no_cause": "the data shows how this number changed, not why. Only a change in cost can be split into its parts",
    "medical_conclusion": "diagnosis and procedure codes are unrelated in this made-up data, so no medical conclusions",
    "unreliable_field": "zip codes, plan IDs, authorization numbers and adherence scores are unreliable in this data and are hidden",
    "read_only": "this app only reads data and cannot change it",
    "off_topic": "this app only answers questions about the claims data",
}


# Things a user can name that no approved metric measures, and the column a query must then read. Without this, a similar
# number could stand in, such as all member cost for copays, or the number of claims for units of service.
NAMED_AMOUNTS = {
    r"co-?pay(ment)?s?": "copay", r"deductibles?": "deductible", r"co-?insurance": "coinsurance", r"allowed": "allowed_amount",
    r"billed (amount|dollar|charge|cost)s?|(amounts?|dollars|much)( was| were)? billed|charged|charges": "billed_amount", r"ingredient costs?": "ingredient_cost", r"dispensing fees?": "dispensing_fee",
    r"dir fees?": "dir_fee", r"coordination of benefits|other insurance": "cob_amount",
    r"units of service|service units|units": "service_units", r"lengths? of stay|(longest|shortest) (inpatient |hospital )?stays?": "length_of_stay",
    r"risk scores?": "hcc_risk_score", r"readmi\w+": "readmission_flag_30d", r"preventive": "preventive_flag", r"elective": "elective_flag",
    r"prior authori[sz]ations?": "auth_required_flag", r"early refills?|refilled too early": "early_refill_flag",
}


HOW_OFTEN = re.compile(r"\b(most often|how often|most common\w*|least common\w*|how many|number of|most frequent\w*)\b", re.I)
MONEY_WORDS = re.compile(r"\b(costs?|costly|paid|pays?|payments?|spen[dt]\w*|dollars?|expensive|cheap\w*|price\w*|bill\w*|money|amounts?)\b|\$", re.I)
ANY_COST = re.compile(r"\b(costs?|costly|costliest|spen[dt]\w*|expensive)\b", re.I)
ONLY_MEDICAL = re.compile(r"\b(medical|providers?|doctors?|physicians?|hospitals?|facilit\w+|clinics?|visits?|stays?|inpatient|outpatient|professional|"
                          r"procedures?|surger\w+|specialt\w+|network|er|emergency|highest claims)\b", re.I)
# A request to find a claim, member or provider, unless it counts them.
FINDS_ONE = re.compile(r"\b(rx_claim_id|claim_id|rendering_npi|provider_npi|member_id)\b", re.I)
COUNTS = re.compile(r"\b(count|number of|how many|distinct|different|unique|average|percent)\b", re.I)


CHANGES = {  # the "why" steps: name, and the metrics whose change is split (see why.py)
    "why_medical_paid": ("Medical paid", ["medical_paid"]),
    "why_pharmacy_paid": ("Pharmacy paid", ["pharmacy_paid"]),
    "why_total_cost": ("Total cost of care", ["medical_paid", "pharmacy_paid"]),
}
WHY = re.compile(r"\b(why|caus\w+|explain\w*|drove|driv(e|es|en|ing)|contribut\w+)\b", re.I)


# Words for an opinion. No column measures them, so the user has to say what they mean.
JUDGMENT = re.compile(r"(?:the )?(?:best|worst|better|worse|good|bad|great|poor|top[- ]performing|performance|performs?|quality|efficient|efficiency|"
                      r"inefficient|effective|problematic|concerning|important|value)(?: (?:plans?|providers?|states?|members?|payers?|specialt(?:y|ies)|drugs?|one))?", re.I)


FUTURE = re.compile(r"\b(will|predict\w*|forecast\w*|project(ed|ion)s?|expect\w*|next year|future|20(2[4-9]|[3-9]\d))\b", re.I)


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Filter(Strict):
    column: str
    op: Literal["in", "at_least", "at_most"]
    values: list[str]


class Part(Strict):
    """One part of the user's question, and the step that answers it. Step 0 means that nothing does."""
    part: str
    step: int
    decline_reason: Literal["", "columns_missing", "not_in_data", "data_rule"]
    decline_detail: str


class Plan(Strict):
    """The Planner's next action. The model fills in the fields in this order, so it thinks before it chooses."""
    thinking: str
    action: Literal["run_step", "custom_sql", "ask_user", "decline", "finish"]
    reason: str
    message: str
    metrics: list[str]
    custom_request: str
    years: list[int]
    group_by: list[str]
    filters: list[Filter]
    rank: Literal["", "highest", "lowest"]
    top: int
    base_year: int
    decline_reason: Literal["", "columns_missing", "not_in_data", "data_rule"]
    decline_detail: str
    parts: list[Part]

    def same_work(self, other: "Plan") -> bool:
        keep = {"action", "metrics", "custom_request", "years", "group_by", "filters", "base_year"}
        return self.model_dump(include=keep) == other.model_dump(include=keep)


def rate_parts(expression: str) -> tuple[str, str] | None:
    """The top and bottom of an approved rate, taken from its own formula so they cannot drift from it."""
    tree = sqlglot.parse_one(expression, read="duckdb")
    if not isinstance(tree, exp.Div):
        return None
    top, bottom = tree.this, tree.expression
    if isinstance(top, exp.Mul):
        top = top.expression if isinstance(top.this, exp.Literal) else top.this
    if isinstance(bottom, exp.Nullif):
        bottom = bottom.this
    return top.sql(dialect="duckdb"), bottom.sql(dialect="duckdb")


class Catalog:
    """The metrics, groupings and values that exist. Built from the approved file and the data."""

    def __init__(self, config: dict, db: Database, files: dict[str, str] | None = None):
        files = files or db.files()
        self.config = config
        self.metrics = {}
        approved = {(m["source"], sqlglot.parse_one(m["expression"], read="duckdb").sql()) for m in config["metrics"].values() if "source" in m}
        for key, m in config["metrics"].items():
            self.metrics[key] = m
            if "rate_parts" in m:
                for side, sql in zip(("top", "bottom"), rate_parts(m["expression"])):
                    if (m["source"], sqlglot.parse_one(sql, read="duckdb").sql()) in approved:
                        continue  # already an approved metric with its own name
                    self.metrics[f"{key}_{side}"] = {
                        **m["rate_parts"][side], "expression": sql, "source": m["source"],
                        "breakdowns": m["breakdowns"], "part_of": key}
        self.values: dict[str, list] = {}
        self.kind: dict[str, str] = {}
        for kind, source in GROUP_SOURCES.items():
            for column in config["breakdowns"][kind]:
                self.kind[column] = kind
                rows = db.run(f"SELECT DISTINCT {column} FROM {source} WHERE {column} IS NOT NULL ORDER BY 1").rows
                self.values[column] = [r[0] for r in rows]
        self.views = {v: {c: t for c, t, *_ in db.run(f"DESCRIBE mart.{v}").rows} for v in sorted(ALLOWED_VIEWS)}
        self.guide = yaml.safe_load(files["columns"])
        self.all_columns = {c for columns in self.views.values() for c in columns}
        self.data = yaml.safe_load(files["catalog"])
        self.brands = data_catalog.drug_names(db)
        self.check = ValueCheck(self.data, self.brands, db)
        self.values_text = data_catalog.values_text(self.data, self.brands)

    def columns_for(self, metric: str) -> list[str]:
        kinds = self.metrics[metric]["breakdowns"]
        return ["year", "month"] + [c for c, k in self.kind.items() if k in kinds]

    def schema(self, types: bool = True, views: set[str] | None = None) -> str:
        """Every column with its meaning, range and blanks, for all views or only the ones named."""
        lines = []
        for v, columns in self.views.items():
            if views is None or v in views:
                lines.append(f"mart.{v}: {self.guide[v]['about']}")
                about = self.data[v]
                lines += [f"  {c}{f' {t}' if types else ''}: {self.guide[v]['columns'][c]}{data_catalog.notes(about['columns'][c], about['rows'])}"
                          for c, t in columns.items()]
        return "\n".join(lines)

    def describe(self) -> str:
        # The groups of columns are named once, because most metrics share them.
        kinds = {k: [c for c, kk in self.kind.items() if kk == k] for k in dict.fromkeys(self.kind.values())}
        lines = ["COLUMNS A METRIC CAN BE SPLIT OR FILTERED BY (every metric also has year and month)"]
        lines += [f"- {k} columns: {', '.join(columns)}" for k, columns in kinds.items()]
        lines.append("\nMETRICS")
        for key, m in self.metrics.items():
            part = f" (part of {m['part_of']})" if "part_of" in m else ""
            lines.append(f"- {key}{part}: {m['meaning']} [{', '.join(k for k in kinds if k in m['breakdowns'])}]")
        lines += [f"- {key}: splits the change in {name.lower()} between two years into volume, mix and average cost" for key, (name, _) in CHANGES.items()]
        lines.append("\nVALUES IN THE DATA (separated by |, write them exactly like this)\n" + self.values_text)
        lines.append("\nEVERY COLUMN IN THE DATA (for custom calculations)\n" + self.schema(types=False))
        return "\n".join(lines)

    def covers_by_itself(self, metric: str) -> set[str]:
        """Values a metric is about without a filter, such as Emergency Room for ER visits. Read from its approved meaning."""
        from claims import facts
        if metric not in self.metrics:
            return set()
        m = self.metrics[metric]
        found = {v for _, v in facts.named_groups(self, f"{m['name']}. {m['meaning']}")}
        return found | (self.covers_by_itself(m["numerator"]) if "numerator" in m else set())

    def needless_filter(self, plan: Plan, f: Filter) -> bool:
        """A filter that repeats what every metric in the step already does, such as status Denied for denied claims."""
        if plan.action != "run_step" or f.op != "in" or len(f.values) != 1 or not plan.metrics or not set(plan.metrics) <= self.metrics.keys():
            return False
        return all(f.column not in self.columns_for(m) and (f"{f.column} = '{f.values[0]}'" in self.formula_text(m)
                                                           or f.values[0] in self.covers_by_itself(m)) for m in plan.metrics)

    def problem_with(self, plan: Plan) -> str | None:
        """Why this plan cannot be used, or None."""
        if plan.action == "decline":
            return self.problem_with_decline(plan)
        if plan.action == "finish":
            return None  # checked against the steps that were run
        if set(plan.metrics) & CHANGES.keys() and (plan.base_year not in YEARS or len(plan.years) != 2):
            return ("A why_ metric compares exactly two years, and only 2021, 2022 and 2023 exist. List both in years, and put the one compared against in "
                    "base_year. If the user named one year, or it has no year before it, compare it with the other year closest to it in cost.")
        if set(plan.years) - set(YEARS):
            return "Only 2021, 2022 and 2023 exist."
        if plan.action == "run_step":
            if set(plan.metrics) & CHANGES.keys():
                return self._problem_with_why(plan)
            if not plan.metrics:
                return "Choose at least one metric, or use custom_sql."
            for m in plan.metrics:
                if m not in self.metrics:
                    if m in self.all_columns and (near := [k for k, x in self.metrics.items() if "expression" in x and re.search(rf"\b{m}\b", x["expression"])]):
                        return (f"There is no metric called {m!r}, but {' and '.join(near[:4])} use{'s' if len(near) == 1 else ''} that column. "
                                "If one of them is what was asked for, use it. If not, use custom_sql.")
                    return f"There is no metric called {m!r}. If the columns exist, use custom_sql."
            for column in plan.group_by + [f.column for f in plan.filters]:
                for m in plan.metrics:
                    if column == "member_id" and not plan.rank:
                        return ("Metrics have no member_id. To count members, use custom_sql with an empty group_by, and "
                                "say in custom_request to count distinct members and which ones.")
                    if column in ("claim_id", "rx_claim_id", "member_id"):
                        return (f"Metrics have no {column}. Use the action custom_sql for this step, with group_by [{column!r}], the same rank, "
                                "top, years and filters, and the amount to rank by in custom_request.")
                    if column not in self.columns_for(m):
                        return (f"{m} cannot be grouped or filtered by {column!r}. Its columns are: "
                                f"{', '.join(self.columns_for(m))}. If the data has the column, use custom_sql.")
        elif plan.action == "custom_sql":
            if not plan.custom_request.strip():
                return "Say in custom_request what to calculate."
            found = FINDS_ONE.search(plan.custom_request)
            if found and not plan.group_by and not COUNTS.search(plan.custom_request) \
                    and not re.search(r"\b(rate|average|mean|percent\w*|share|total|sum|ratio)\b", plan.custom_request, re.I):
                return (f"Keep the action custom_sql. To return {found.group(1)}, put {found.group(1)} in group_by, and set rank and top. "
                        "The amount to rank by is then the value.")
            for g in plan.group_by:
                if not re.fullmatch(r"[a-z][a-z0-9_]{0,40}", g) or g == "value":
                    return f"{g!r} is not a usable group name. Use lower case letters and underscores."
            for f in plan.filters:
                if f.column not in self.all_columns:
                    if f.column in self.metrics:
                        return f"{f.column} is a metric, not a column to filter on. Leave filters empty and say the condition in custom_request."
                    return f"There is no column {f.column!r}."
        if plan.rank and not plan.group_by:
            return "To rank, say in group_by what to rank."
        if plan.rank and len(plan.group_by) > 1 and {"year", "month"} & set(plan.group_by):
            return "Rank one thing at a time: leave year and month out of group_by, or leave rank empty."
        for f in plan.filters:
            if f.column in ("year", "month"):
                return "Put the period in years, not in filters."
            if not f.values:
                return f"The filter on {f.column} has no values."
            if f.op == "in" and (wrong := next(filter(None, (self.check.problem(f.column, v) for v in f.values)), None)):
                return wrong
            values = self.values.get(f.column)
            if values is None:  # a column only custom calculations can use; the query itself will be checked
                continue
            if f.op != "in" and not (isinstance(values[0], int) and len(f.values) == 1 and f.values[0].isdigit()):
                return f"{f.op} needs one whole number, on a numeric column."
            if f.op == "in":
                unknown = set(f.values) - {str(v) for v in values}
                if unknown:
                    return f"{f.column} has no value {sorted(unknown)}."
        return None

    def _problem_with_why(self, plan: Plan) -> str | None:
        if len(plan.metrics) != 1:
            return "A why_ metric is a step of its own."
        if len(plan.years) != 2 or plan.base_year not in plan.years:
            return "A why_ metric compares exactly two years. List both in years, and put the one compared against in base_year."
        if plan.group_by:
            return "A why_ metric has no group_by. It splits the change by itself."
        for f in plan.filters:
            if any(f.column not in self.columns_for(m) for m in CHANGES[plan.metrics[0]][1]):
                return f"{plan.metrics[0]} cannot be filtered by {f.column!r}."
        return None

    def not_what_was_asked(self, plan: Plan, question: str) -> str | None:
        """Stop the nearest metric from standing in for the amount the user named, such as all member cost for copays."""
        if plan.action != "run_step":
            return None
        if "member_months" in plan.metrics and not re.search(r"\bmonths?\b", question, re.I):
            return "Member months are not a number of members. Use custom_sql to count different members."
        if "rendering_npi" in plan.group_by and not plan.rank and re.search(r"\bhow many (?:different |distinct |unique )?providers\b", question, re.I):
            return "To count providers, use custom_sql with an empty group_by, and say in custom_request to count distinct rendering_npi."
        if any(m.endswith("_pmpm") for m in plan.metrics) and not re.search(r"\b(per|each|every|average|pmpm|months?)\b", question, re.I):
            return "The question does not ask for a cost per member per month. Use the total amount."
        medical = {"medical_paid": "total_cost", "why_medical_paid": "why_total_cost"}
        if set(plan.metrics) & medical.keys() and "total_cost" not in plan.metrics and ANY_COST.search(question) and not ONLY_MEDICAL.search(question) \
                and {f.column for f in plan.filters} | set(plan.group_by) <= set(self.columns_for("total_cost")):
            return (f"Cost means medical and pharmacy together, unless the question says medical or is about providers. "
                    f"Use {' and '.join(medical[m] for m in plan.metrics if m in medical)}.")
        if set(plan.metrics) & CHANGES.keys():
            return None
        if re.search(r"\bhighest claims\b", question, re.I) and plan.metrics == ["claim_count"]:
            return "Highest claims means the most dollars paid (medical_paid), not the most claims."
        money = all(self.metrics[m]["unit"].startswith("dollars") for m in plan.metrics)
        if money and HOW_OFTEN.search(question) and not MONEY_WORDS.search(question):
            return f"The question is about how often or how many, and {', '.join(plan.metrics)} is an amount of money. Count instead."
        parts = [w for w, column in {"copay": "copay", "deductible": "deductible", "coinsurance": "coinsurance"}.items()
                 if column in self._amounts_named(question)]
        whole = re.search(r"out[- ]of[- ]pocket|member costs?|members? (paid|pays?) in total", question, re.I)
        if "medical_member_cost" in plan.metrics and 0 < len(parts) < 3 and not whole:
            return (f"The user asked about {' and '.join(parts)}, and medical_member_cost is not that amount. "
                    "Use custom_sql with the right column.")
        return None

    def wrong_state(self, plan: Plan, question: str) -> str | None:
        """House rule (Han, 2026-12-25): a provider "in Texas" is a provider located there, wherever its patients live."""
        columns = {f.column for f in plan.filters} | set(plan.group_by)
        if plan.action not in ("run_step", "custom_sql") or "state" not in columns or "provider_state" in columns:
            return None
        about = f"{plan.custom_request} {plan.reason}" if len(PLACES.findall(question)) > 1 else question
        located = PROVIDER_IN_PLACE.search(about)
        ranks_providers = "rendering_npi" in plan.group_by and not re.search(r"\b(members?|patients?|residents?|people|liv(e|es|ing))\b", question, re.I)
        if located or ranks_providers:
            return "state is where the member lives. The question is about where the provider is, so use provider_state instead."
        return None

    @staticmethod
    def _amounts_named(question: str) -> dict[str, str]:
        return {column: m.group(0) for words, column in NAMED_AMOUNTS.items()
                if (m := re.search(rf"\b({words})\b", question, re.I))}

    def amount_left_out(self, question: str, queries: list[str]) -> str | None:
        """Something the user named that no query read, so a similar number cannot stand in for it."""
        named, text = self._amounts_named(question), " ".join(queries).lower()
        if "member_oop" in text and {"copay", "deductible", "coinsurance"} <= named.keys():
            named = {c: w for c, w in named.items() if c not in ("copay", "deductible", "coinsurance")}
        return next((word for column, word in named.items() if column not in text), None)

    def listed_in_request(self, plan: Plan) -> str | None:
        """An approved rate or average that a custom step is about to work out again."""
        if plan.action != "custom_sql":
            return None
        used = plan.group_by + [f.column for f in plan.filters]
        for key, m in self.metrics.items():
            rate = m["unit"] == "percent" or " per " in m["unit"]
            if rate and m["name"].lower() in plan.custom_request.lower() and set(used) <= set(self.columns_for(key)):
                return (f"{key} is a listed metric, so use run_step for it. A custom_sql step works out one measure only. "
                        "If the question also needs another measure, that is a separate step. "
                        "If it is for a group these columns cannot pick, such as members who also had something else, choose custom_sql again.")
        return None

    def formula_text(self, metric: str) -> str:
        m = self.metrics[metric]
        inner = m.get("parts") or ([m["numerator"], m["denominator"]] if "numerator" in m else [])
        return m.get("expression", "") + " ".join(self.formula_text(i) for i in inner)

    def problem_with_decline(self, plan: Plan | Part) -> str | None:
        """A decline needs a real reason: a rule from the list, or something the data does not hold."""
        detail = plan.decline_detail.strip()
        if plan.decline_reason == "data_rule":
            return None if detail in DATA_RULES else f"decline_detail must be one of: {', '.join(DATA_RULES)}."
        if plan.decline_reason == "not_in_data":
            if not detail:
                return "In decline_detail, name the value the user asked about that is not in the data."
            if there := self.check.in_data(detail):
                return f"The data does have {there}. Use it."
            return None
        try_custom = ("A missing metric is not a reason to decline. Use a part of a rate, or custom_sql with the "
                      "columns that exist.")
        if plan.decline_reason != "columns_missing" or not detail:
            return try_custom
        if re.search(r"\bmetrics?\b|\bmeasures?\b", f"{detail} {getattr(plan, 'message', '')}", re.I):
            return try_custom
        named = re.sub(r"\W+", "_", detail.lower()).strip("_")
        if named in self.all_columns:
            return f"The data does have the column {named}. {try_custom}"
        return None
