"""Checks that run on every result, whether our code or a model wrote the query."""

import re
from dataclasses import dataclass
from datetime import date

import sqlglot
from sqlglot import exp

from claims.build_sql import grouped, metric_sql
from claims.lineage import CannotTrace, claims_behind
from claims.plan import Catalog, Plan
from claims.safety.database import Database, QueryFailed, Result

ADDS_UP = {"dollars", "claims", "visits", "admissions", "member months"}
CLAIM_IDS = {"claim_id", "rx_claim_id"}


class CheckFailed(Exception):
    pass


@dataclass
class GroupSize:
    claims: int | None  # None when the result is about members only, so there are no claims to count
    members: int
    denied: int = 0
    one_claim: bool = False  # the row is a single claim that was looked up, not a group to generalize from

    def is_small(self, rule: dict) -> bool:
        return not self.one_claim and (self.members < rule["min_members"] or (self.claims is not None and self.claims < rule["min_claims"]))


def group_label(key) -> str:
    return key.isoformat()[:7] if isinstance(key, date) else str(key)


def rates_in_range(values: list, unit: str) -> str:
    if unit != "percent":
        return "not a rate"
    if bad := [v for v in values if v is not None and not 0 <= float(v) <= 100]:
        raise CheckFailed(f"A rate must be between 0 and 100%, but one is {float(bad[0]):.2f}.")
    return "ok"


def _same(a, b) -> bool:
    return abs(float(a) - float(b)) <= 1e-6 * max(1.0, abs(float(b)))


def metric_groups_add_up(catalog: Catalog, plan: Plan, db: Database, result: Result) -> str:
    additive = [m for m in plan.metrics if catalog.metrics[m]["unit"] in ADDS_UP]
    if not plan.group_by or not additive:
        return "not needed"
    total = db.run(metric_sql(catalog, plan.model_copy(update={"group_by": [], "metrics": additive}))).rows[0]
    for m, want in zip(additive, total):
        at = result.columns.index(m)
        if not _same(sum(r[at] or 0 for r in result.rows), want or 0):
            raise CheckFailed(f"The groups of {m} do not add up to the total.")
    return "ok"


def custom_groups_add_up(sql: str, db: Database, result: Result, groups: list[str], adds_up: bool) -> str:
    """Run the same query without its groups and compare the totals. Only possible for a plain grouped SELECT."""
    if not groups or not adds_up:
        return "not needed"
    tree = sqlglot.parse_one(sql, read="duckdb")
    if not isinstance(tree, exp.Select) or not tree.args.get("group") or tree.args.get("having") or tree.args.get("limit"):
        return "could not be checked for this kind of query"
    whole = tree.copy()
    whole.set("expressions", [e for e in whole.expressions if e.alias_or_name.lower() == "value"])
    for part in ("group", "order"):
        whole.set(part, None)
    try:
        total = db.run(whole.sql(dialect="duckdb")).rows[0][0]
    except QueryFailed:
        return "could not be checked for this kind of query"
    at = result.columns.index("value")
    if not _same(sum(r[at] or 0 for r in result.rows), total or 0):
        raise CheckFailed("The groups do not add up to the total. A claim is counted in two groups, or some are missing.")
    return "ok"


def _repeats_do_not_matter(select: exp.Select) -> bool:
    """A step that only counts different members or claims, or only lists different members, gives the same result
    however often a join repeats a row. This is what lets a query ask whether a member also has another claim."""
    ids = {"member_id"} | CLAIM_IDS
    outs = [e.unalias() for e in select.expressions]
    if select.args.get("distinct"):
        return all(isinstance(e, exp.Column) for e in outs)
    if any(isinstance(e, exp.Star) or (isinstance(e, exp.Column) and not select.args.get("group")) for e in outs):
        return False
    found = [f for e in outs for f in e.find_all(exp.AggFunc)]
    return bool(found) and all(isinstance(f, exp.Count) and isinstance(f.this, exp.Distinct)
                               and [c.name.lower() for c in f.this.expressions if isinstance(c, exp.Column)] in [[i] for i in ids] for f in found)


def joins_repeat_no_claims(sql: str, db: Database) -> str:
    """For every join that touches claims, count the claims with and without repeats."""
    tree = sqlglot.parse_one(sql, read="duckdb")
    steps = tree.args.get("with_") or tree.args.get("with")
    prefix = steps.sql(dialect="duckdb") + " " if steps else ""
    bodies = {c.alias.lower(): c.this for c in tree.find_all(exp.CTE)}
    checked = False
    for select in tree.find_all(exp.Select):
        if not select.args.get("joins") or _repeats_do_not_matter(select):
            continue
        origin = select.args.get("from_") or select.args.get("from")
        for source in [origin.this] + [j.this for j in select.args["joins"]]:
            if isinstance(source, exp.Subquery):
                raise CheckFailed("Put each subquery that is joined into its own named step (CTE).")
            name = source.sql(dialect="duckdb", comments=False).split(" AS ")[0]
            columns = {c.lower() for c in db.run(f"{prefix}SELECT * FROM {name} LIMIT 0").columns}
            ids = columns & CLAIM_IDS
            body = bodies.get(source.name.lower()) if not source.db else None
            if not ids:
                lists_claims = body is not None and isinstance(body, exp.Select) and not body.args.get("group") \
                    and not body.args.get("distinct") and not body.find(exp.AggFunc) and any(t.name.startswith("fact_") for t in body.find_all(exp.Table))
                if lists_claims:
                    raise CheckFailed("A step that lists claims and is then joined must keep claim_id (or rx_claim_id).")
                continue
            one = f"{source.alias_or_name}.{sorted(ids)[0]}"
            probe = select.copy()
            for part in ("with", "with_", "group", "having", "order", "limit", "distinct", "qualify", "windows"):
                probe.set(part, None)
            probe.set("expressions", [sqlglot.parse_one(f"count({one})"), sqlglot.parse_one(f"count(DISTINCT {one})")])
            try:
                rows, claims = db.run(prefix + probe.sql(dialect="duckdb")).rows[0]
            except QueryFailed:
                raise CheckFailed("The joins could not be checked for repeated claims. Use named steps (CTEs) "
                                  "instead of subqueries that refer to the outer query.") from None
            if rows != claims:
                raise CheckFailed("A join repeats claims, which inflates the result. Add up each table in its own step first.")
            checked = True
    return "ok" if checked else "no joins on claims"


def joins_are_linked(sql: str, db: Database) -> str:
    """Two lists joined with nothing to link them pair every row with every other row, which multiplies the totals.
    A single row, such as a grand total, may be joined that way."""
    tree = sqlglot.parse_one(sql, read="duckdb")
    steps = tree.args.get("with_") or tree.args.get("with")
    prefix = steps.sql(dialect="duckdb") + " " if steps else ""
    for select in tree.find_all(exp.Select):
        joins = select.args.get("joins")
        if not joins:
            continue
        origin = select.args.get("from_") or select.args.get("from")
        sources = [origin.this] + [j.this for j in joins]
        linked = {x.alias_or_name.lower() for j in joins if j.args.get("using") for x in (origin.this, j.this)}
        where = select.args.get("where")
        for on in [j.args.get("on") for j in joins] + [where and where.this]:
            for eq in on.find_all(exp.EQ, exp.GT, exp.GTE, exp.LT, exp.LTE, exp.NullSafeEQ) if on else []:
                tables = {c.table.lower() for c in eq.find_all(exp.Column)}
                if len(tables) > 1:
                    linked |= tables
        loose = [x for x in sources if x.alias_or_name.lower() not in linked]
        many = [x for x in loose if isinstance(x, exp.Table)
                and len(db.run(f"{prefix}SELECT 1 FROM {x.sql(dialect='duckdb', comments=False).split(' AS ')[0]} LIMIT 2").rows) > 1]
        if len(many) + bool(linked) > 1:
            raise CheckFailed(f"{' and '.join(x.name for x in many)} joined without anything that links the rows, so every row is repeated and totals are wrong. "
                              "Add up each list in its own step first, so that each gives one row.")
    return "ok"


def percent_is_out_of_100(sql: str, unit: str) -> str:
    """A share such as 0.22 must not be shown as 0.22%."""
    if unit == "percent" and not any(x.is_number and float(x.this) == 100 for x in sqlglot.parse_one(sql, read="duckdb").find_all(exp.Literal)):
        raise CheckFailed("The unit is percent, so multiply the share by 100.0.")
    return "ok" if unit == "percent" else "not a percent"


TOP_PERCENT = re.compile(r"\b(?:top|bottom|highest|lowest|costliest|cheapest|(?:most|least) \w+)[ -]+(\d{1,2})(?:%| percent\b)", re.I)


def top_percent_is_counted(sql: str, question: str) -> str:
    """The top 10% of 500 members is 50 members. A cut-off value can let in one more."""
    asked = TOP_PERCENT.search(question)
    if asked and re.search(r"\b(?:percentile_\w+|quantile\w*)\s*\(", sql, re.I):
        raise CheckFailed(f"For the top {asked.group(1)}%, number the members with ROW_NUMBER() from the highest and keep those where the number is at most "
                          f"{asked.group(1)}% of how many there are. Do not use a percentile as a cut-off.")
    return "ok" if asked else "not asked"


MEMBER_NUMBERS = {"age", "hcc_risk_score", "n_chronic_conditions"}
MEMBER_MONEY = {"member_deductible", "member_copay", "member_coinsurance", "member_oop"}
MONEY = {"billed_amount", "allowed_amount", "paid_amount", "cob_amount"} | MEMBER_MONEY
STATUS_WORDS = re.compile(r"\b(status\w*|paid|denied|denials?|adjusted|pend\w*|decided|decisions?|settled|approved)\b", re.I)


def members_counted_once(sql: str, db: Database) -> str:
    """An average of something about members, such as age, must count each member once, not once per claim."""
    tree = sqlglot.parse_one(sql, read="duckdb")
    steps = tree.args.get("with_") or tree.args.get("with")
    prefix = steps.sql(dialect="duckdb") + " " if steps else ""
    checked = False
    for select in tree.find_all(exp.Select):
        about = [c for e in select.expressions for f in e.find_all(exp.AggFunc) for c in f.find_all(exp.Column)
                 if c.name.lower() in MEMBER_NUMBERS and f.find_ancestor(exp.Select) is select]
        if not about:
            continue
        probe = select.copy()
        for part in ("with", "with_", "group", "having", "order", "limit", "distinct", "qualify", "windows"):
            probe.set(part, None)
        member = f"{about[0].table}.member_id" if about[0].table else "member_id"
        probe.set("expressions", [sqlglot.parse_one("count(*)"), sqlglot.parse_one(f"count(DISTINCT {member})")])
        fix = "First list each member once in its own step (SELECT DISTINCT member_id), then join only mart.dim_member to that. Keep member_id as a column in every step."
        try:
            rows, members = db.run(prefix + probe.sql(dialect="duckdb")).rows[0]
        except QueryFailed:  # this step has no member_id column, so trace its members instead
            try:
                if tree.find(exp.Group):
                    raise CannotTrace
                probe.set("expressions", [sqlglot.parse_one("count(*)")])
                rows, members = db.run(prefix + probe.sql(dialect="duckdb")).rows[0][0], claims_behind(sql, [], db)[()][1]
            except (QueryFailed, CannotTrace):
                raise CheckFailed(f"It could not be checked that each member counts once. {fix}") from None
        if rows != members:
            raise CheckFailed(f"Members with several claims are counted several times. {fix}")
        checked = True
    return "ok" if checked else "not needed"


def about_statuses(question: str, request: str) -> str:
    """The status words of the question that this step is about. Another part of the question may be about statuses."""
    roots = [w.lower()[:4] for w in STATUS_WORDS.findall(request)]
    return " ".join(w for w in STATUS_WORDS.findall(question) if w.lower()[:4] in roots)


def _statuses_kept(select: exp.Select) -> set[str]:
    """Which statuses pass the conditions in WHERE that are only about claim_status."""
    where = select.args.get("where")
    parts = [p for p in (where.this.flatten() if isinstance(where.this, exp.And) else [where.this])] if where else []
    parts = [p for p in parts if (c := list(p.find_all(exp.Column))) and {x.name.lower() for x in c} == {"claim_status"}]
    kept = {"Paid", "Denied", "Adjusted", "Pended"}
    for p in parts:
        p = p.unnest()
        text = {str(x.this).lower() for x in p.find_all(exp.Literal)}
        no = isinstance(p, (exp.Not, exp.NEQ))
        if isinstance(p.unnest() if not isinstance(p, exp.Not) else p.this.unnest(), (exp.In, exp.EQ, exp.NEQ)):
            kept = {s for s in kept if (s.lower() in text) != no}
    return kept


def right_statuses(sql: str, question: str, db: Database) -> str:
    """House rules. Money leaves out Pended claims, and member costs leave out Denied ones too (both approved in A3).
    Things that happened count every status."""
    tree = sqlglot.parse_one(sql, read="duckdb")
    if not any(t.name.lower() == "fact_medical_claim" for t in tree.find_all(exp.Table)):
        return "pharmacy claims have no status"
    steps = tree.args.get("with_") or tree.args.get("with")
    prefix = steps.sql(dialect="duckdb") + " " if steps else ""
    money_used, notes = False, []
    for select in tree.find_all(exp.Select):
        used = {c.name.lower() for c in select.find_all(exp.Column) if c.find_ancestor(exp.Select) is select} & MONEY
        origin = select.args.get("from_") or select.args.get("from")
        if not used or not origin:
            continue
        sources = [origin.this] + [x.this for x in select.args.get("joins") or []]
        claims = next((x for x in sources if x.name.lower() == "fact_medical_claim"), None)
        if claims is None:
            continue
        money_used = True
        if not question:  # nothing about statuses was asked, so only the house rules apply
            need = {"Paid", "Adjusted"} | (set() if used & MEMBER_MONEY else {"Denied"})
            if missing := need - _statuses_kept(select):
                raise CheckFailed(f"Count {' and '.join(sorted(missing))} claims too. For this amount, leave out only "
                                  f"{'Pended and Denied' if used & MEMBER_MONEY else 'Pended'} claims.")
        wrong = [] if re.search(r"\bpend", question, re.I) else ["Pended"]
        if used & MEMBER_MONEY and not re.search(r"\b(denied|denials?)\b", question, re.I):
            wrong.append("Denied")
        if not wrong:
            continue
        probe = select.copy()
        for part in ("with", "with_", "group", "having", "order", "limit", "distinct", "qualify", "windows"):
            probe.set(part, None)
        listed = ", ".join(f"'{w}'" for w in wrong)
        # Leaving claims out inside the sum, with FILTER, is as good as in WHERE. Each amount is checked with its own condition.
        conditions = set()
        for c in select.find_all(exp.Column):
            if c.find_ancestor(exp.Select) is select and c.name.lower() in used:
                inside = c.find_ancestor(exp.Filter)
                conditions.add(inside.expression.this.sql(dialect="duckdb") if inside else "TRUE")
        probe.set("expressions", [sqlglot.parse_one(f"count(*) FILTER (WHERE {claims.alias_or_name}.claim_status IN ({listed}) AND ("
                                                    + " OR ".join(f"({c})" for c in sorted(conditions)) + "))", read="duckdb")])
        try:
            found = db.run(prefix + probe.sql(dialect="duckdb")).rows[0][0]
        except QueryFailed:
            raise CheckFailed("The claim statuses could not be checked. Use named steps (CTEs).") from None
        if found:
            why = "member costs on denied and pended claims are not reliable" if "Denied" in wrong else "their amounts are not settled"
            raise CheckFailed(f"Leave out {' and '.join(wrong)} claims in WHERE, because {why}.")
        notes.append(f"{' and '.join(wrong).lower()} left out")
    if money_used:
        return "; ".join(dict.fromkeys(notes)) or "as the question asks"
    if STATUS_WORDS.search(question):
        return "as the question asks"
    if any(c.name.lower() == "claim_status" for c in tree.find_all(exp.Column)):
        raise CheckFailed("This counts things that happened, so count every claim status. Do not filter on claim_status.")
    return "every status counted"


OTHER_AMOUNTS = {"billed_amount", "allowed_amount", "gross_amount_due", "ingredient_cost"}
COST_WORDS = re.compile(r"\b(costs?|costly|costliest|expensive|cheap\w*|spend\w*|spent)\b", re.I)
AMOUNT_NAMED = re.compile(r"\b(bill\w*|charge\w*|allowed|gross|full price|list price|ingredient|dispensing|co-?pay\w*|deductibles?|co-?insurance"
                          r"|out[- ]of[- ]pocket|members? (paid|pays?|costs?))\b", re.I)


def cost_is_paid(sql: str, question: str) -> str:
    """Approved rule: cost means what the plan paid, unless the user names another amount."""
    if not COST_WORDS.search(question) or AMOUNT_NAMED.search(question):
        return "not needed"
    used = {c.name.lower() for c in sqlglot.parse_one(sql, read="duckdb").find_all(exp.Column)}
    if used & OTHER_AMOUNTS:
        raise CheckFailed("Cost means what the plan paid. Use paid_amount for medical claims and plan_paid for pharmacy claims, not "
                          f"{', '.join(sorted(used & OTHER_AMOUNTS))}.")
    return "what the plan paid" if used & {"paid_amount", "plan_paid"} else "not needed"


def is_dollars(sql: str) -> bool:
    """True when the value is plainly an amount of money: only money columns, and nothing divided by hand."""
    tree = sqlglot.parse_one(sql, read="duckdb")
    value = next((e for e in tree.expressions if e.alias_or_name.lower() == "value"), None) if isinstance(tree, exp.Select) else None
    if value is None or value.find(exp.Div, exp.Count, exp.Case, exp.Window):
        return False
    used = {c.name.lower() for c in value.find_all(exp.Column)}
    return bool(used) and used <= MONEY | {"plan_paid", "gross_amount_due", "copay_amount", "ingredient_cost", "dispensing_fee", "dir_fee_amount"}


def year_is_service_year(sql: str, question: str) -> str:
    """Approved rule: a year means the service year (medical) or fill year (pharmacy), unless the user says otherwise."""
    if re.search(r"\b(adjudicat\w+|decided|decision dates?|processed|(paid|payment) dates?)\b", question, re.I):
        return "as the question asks"
    tree = sqlglot.parse_one(sql, read="duckdb")
    tables = {t.name.lower() for t in tree.find_all(exp.Table)}
    columns = {c.name.lower() for c in tree.find_all(exp.Column)}
    if columns & {"adjudication_date", "paid_date"}:
        raise CheckFailed("Use the service year (service_year) or fill year (fill_year), not the date a claim was decided or paid.")
    for table, column in (("fact_medical_claim", "service_year"), ("fact_pharmacy_claim", "fill_year")):
        if table in tables and column not in columns:
            raise CheckFailed(f"Filter {table} on {column} to set the period.")
    return "service or fill year"


def days_run_forward(sql: str, question: str) -> str:
    """House rule: "within 7 days of" an event means from that day up to 7 days after it, unless the user says before."""
    if not re.search(r"\bwithin\b.*\b(days?|weeks?)\b", question, re.I) or re.search(r"\b(before|either side|prior)\b", question, re.I):
        return "not needed"
    tree = sqlglot.parse_one(sql, read="duckdb")
    if any({c.name.lower() for c in a.find_all(exp.Column)} & {"fill_date", "service_date_from", "service_date_to"} for a in tree.find_all(exp.Abs)):
        raise CheckFailed("Do not use abs() on the days between two dates. Within N days of an event means from the same day up to N days after it.")
    return "from the same day to the days after"


def age_limit(question: str, text: str) -> str | None:
    """"Over 40" leaves out members who are exactly 40, and an age band such as 40-49 does not. text: the query, or the columns filtered on."""
    limit = re.search(r"\b(?:over|above|older than) (\d{1,3})\b(?! (?:days?|claims?|dollars|%))", question, re.I)
    if not limit or "age_band" not in text or re.search(r"\bage bands?\b", question, re.I):
        return None
    return (f"Age bands include members who are exactly {limit.group(1)}. Use custom_sql with dim_member.age > {limit.group(1)} "
            "instead of age_band. If an approved metric is needed, use its formula there.")


def name_the_value(sql: str, columns: int) -> str:
    """The last column is the value. If the model forgot to name it, name it."""
    tree = sqlglot.parse_one(sql, read="duckdb")
    if isinstance(tree, exp.Select) and len(tree.expressions) == columns and not isinstance(tree.expressions[-1], (exp.Alias, exp.Star, exp.Column)):
        tree.expressions[-1].replace(exp.alias_(tree.expressions[-1].copy(), "value"))
    return tree.sql(dialect="duckdb")


def readable_groups(sql: str) -> str:
    """Weekdays and months must be names. Codes such as 0 to 6 get matched to the wrong day in the text."""
    tree = sqlglot.parse_one(sql, read="duckdb")
    coded = any(isinstance(n, (exp.DayOfWeek, exp.DayOfWeekIso)) for n in tree.find_all(exp.Func)) \
        or any(re.search(r"%[wu]", n.this) for n in tree.find_all(exp.Literal) if n.is_string) \
        or any(str(n.this).upper() in ("DOW", "ISODOW", "DAYOFWEEK", "WEEKDAY") for n in tree.find_all(exp.Extract))
    if coded:
        raise CheckFailed("Return weekdays as names, using dayname(date), not as numbers.")
    return "ok"


def fraud_only_counted(sql: str, groups: list[str]) -> str:
    """Data rule: fraud labels may be counted, never ranked, broken down or used to list claims."""
    tree = sqlglot.parse_one(sql, read="duckdb")
    if not any(c.name.lower().startswith("fraud_label") for c in tree.find_all(exp.Column)):
        return "not used"
    if groups or tree.find(exp.Group, exp.Window):
        raise CheckFailed("Fraud labels are random. They may be counted in total, but not split by group.")
    return "counted only"


def group_sizes(catalog: Catalog, plan: Plan, db: Database) -> dict[tuple, GroupSize]:
    """Claims and members behind each group of an approved metric. Pended claims count only if the metric counts every status."""
    pharmacy = all(set(catalog.metrics[m]["breakdowns"]) & {"pharmacy_claim"} or m == "pharmacy_pmpm" for m in plan.metrics)
    source = "mart.fact_pharmacy_claim" if pharmacy else "mart.fact_medical_claim"
    every_status = not any("claim_status" in catalog.formula_text(m) for m in plan.metrics)
    settled = "TRUE" if pharmacy or every_status else "claim_status <> 'Pended'"
    denied = "FALSE" if pharmacy else "claim_status = 'Denied'"
    sql = grouped(catalog, plan, source,
                  f"count(*) FILTER (WHERE {settled}), count(DISTINCT member_id) FILTER (WHERE {settled}), "
                  f"count(*) FILTER (WHERE {denied})")
    n = len(plan.group_by)
    return {tuple(group_label(k) for k in r[:n]): GroupSize(*r[n:]) for r in db.run(sql).rows}
