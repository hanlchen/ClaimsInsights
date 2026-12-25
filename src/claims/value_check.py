"""Check that every value in a filter exists in the data, before anything runs. If not, suggest the closest ones."""

import re
from difflib import SequenceMatcher

import sqlglot
from sqlglot import exp

from claims.safety.database import Database


class ValueCheck:
    def __init__(self, catalog: dict, brands: dict[str, str], db: Database):
        self.db, self.brands = db, brands
        self.columns: dict[str, dict] = {}   # name -> merged facts, over every view that has the column
        self.views: dict[str, str] = {}
        for view, v in catalog.items():
            for name, c in v["columns"].items():
                old = self.columns.get(name)
                self.views.setdefault(name, view)
                if old is None:
                    self.columns[name] = dict(c)
                    continue
                if "values" in old and "values" in c:
                    old["values"] = sorted({*old["values"], *c["values"]})
                if "min" in old:
                    old["min"], old["max"] = min(old["min"], c["min"]), max(old["max"], c["max"])

    # ---------- one value ----------

    def exists(self, column: str, value: str) -> bool:
        c = self.columns[column]
        if "values" in c:
            return str(value) in {str(v) for v in c["values"]}
        if c["type"] == "VARCHAR":
            quoted = str(value).replace("'", "''")
            return bool(self.db.run(f"SELECT 1 FROM mart.{self.views[column]} WHERE {column} = '{quoted}' LIMIT 1").rows)
        if c["type"] == "DATE":
            return str(c["min"]) <= str(value)[:10] <= str(c["max"])
        try:
            return float(c["min"]) <= float(value) <= float(c["max"])
        except ValueError:
            return False

    def closest(self, value: str, column: str = "") -> list[tuple[str, str, float]]:
        """The most similar values in the data: column, value and how close (1 is the same). The asked column comes first."""
        from claims.facts import ALSO_CALLED  # here, because facts.py needs plan.py, which needs this file

        want = str(value).lower().strip()
        found = []
        for name, c in self.columns.items():
            if c["type"] != "VARCHAR" or "values" not in c or name.endswith(("_code", "_cm", "ndc_11")) or name in ("dx2", "place_of_service", "denial_reason"):
                if name != column or "values" not in c:
                    continue
            for v in c["values"]:
                text = str(v).lower()
                same = SequenceMatcher(None, want, text).ratio()
                words = [w for w in re.split(r"[\s/,()-]+", text) if len(w) > 3]
                if (len(want) > 3 and want in text) or (len(text) > 3 and text in want):
                    same = max(same, 0.95)
                if str(v) in ALSO_CALLED and re.fullmatch(ALSO_CALLED[str(v)], str(value).strip(), re.I):
                    same = 1.0  # another way to write it, such as Texas for TX
                same = max([same, *(0.95 * SequenceMatcher(None, want, w).ratio() for w in words)])
                if same >= 0.6:
                    found.append((name, v, min(1.0, same + (0.04 if name == column else 0))))
        found.sort(key=lambda f: (-f[2], f[0] != column))
        return found[:4]

    def problem(self, column: str, value: str) -> str | None:
        """Why this value cannot be used, with the closest ones."""
        if column not in self.columns or self.exists(column, value):
            return None
        c = self.columns[column]
        if "min" in c and "values" not in c:
            return f"{column} has no value {value!r}. It goes from {c['min']} to {c['max']}."
        near = [f"{v!r}" + (f" in {name}" if name != column else "") + self._brand(name, v) for name, v, _ in self.closest(value, column)]
        if near:
            return f"{column} has no value {value!r}. Closest in the data: {'; '.join(near)}."
        listed = f" Its values are: {', '.join(map(str, c['values']))}." if len(c.get("values", [])) in range(1, 13) else ""
        return (f"{column} has no value {value!r}, and nothing in the data is close to it.{listed} "
                "If that is what the user asked about, it is not in the data. Never report it as 0.")

    def _brand(self, column: str, value: str) -> str:
        if column != "drug_name_brand":
            return ""
        return f" (drug_name_generic {next(g for g, b in self.brands.items() if b == value)!r})"

    def in_data(self, thing: str) -> str | None:
        """For "X is not in the data": the value that proves it wrong, if there is one."""
        near = self.closest(thing)
        return f"{near[0][1]!r} in {near[0][0]}{self._brand(*near[0][:2])}" if near and near[0][2] >= 0.85 else None

    # ---------- a whole query ----------

    def check_sql(self, sql: str) -> tuple[list[str], list[str]]:
        """Problems, and what each pattern (LIKE) matched."""
        tree = sqlglot.parse_one(sql, read="duckdb")
        renamed = {e.alias.lower(): e.this.name.lower() for s in tree.find_all(exp.Select) for e in s.expressions
                   if isinstance(e, exp.Alias) and isinstance(e.this, exp.Column)}

        def column(node) -> tuple[str, bool]:
            lowered = False
            while isinstance(node, (exp.Lower, exp.Upper, exp.Trim, exp.Paren, exp.Cast)):
                lowered |= isinstance(node, (exp.Lower, exp.Upper))
                node = node.this
            if not isinstance(node, exp.Column):
                return "", False
            name = node.name.lower()
            return (name if name in self.columns else renamed.get(name, "")), lowered

        problems, matched = [], []

        def one(name: str, node, lowered: bool):
            while isinstance(node, (exp.Cast, exp.Paren, exp.Lower, exp.Upper)):
                node = node.this
            sign = ""
            if isinstance(node, exp.Neg):
                node, sign = node.this, "-"
            if not name or not isinstance(node, exp.Literal):
                return
            value = sign + str(node.this)
            if lowered and "values" in self.columns[name]:
                value = next((str(v) for v in self.columns[name]["values"] if str(v).lower() == value.lower()), value)
            if p := self.problem(name, value):
                problems.append(p)

        for n in tree.find_all(exp.EQ, exp.NEQ, exp.In, exp.Like, exp.ILike):
            if isinstance(n, exp.In):
                name, lowered = column(n.this)
                for v in n.expressions:
                    one(name, v, lowered)
            elif isinstance(n, (exp.Like, exp.ILike)):
                name, lowered = column(n.this)
                pattern = n.expression
                while isinstance(pattern, (exp.Lower, exp.Upper, exp.Paren)):
                    pattern = pattern.this
                if not name or not isinstance(pattern, exp.Literal) or "values" not in self.columns[name]:
                    continue
                text = str(pattern.this)
                rule = "".join(".*" if ch == "%" else "." if ch == "_" else re.escape(ch) for ch in text)
                any_case = re.I if lowered or isinstance(n, exp.ILike) else 0
                hits = [str(v) for v in self.columns[name]["values"] if re.fullmatch(rule, str(v), any_case)]
                if hits:
                    matched.append(f"{name.replace('_', ' ')} like {text.strip('%')!r} is {', '.join(hits)}")
                else:
                    problems.append(self.problem(name, text.strip("%")) or f"{name} has no value like {text!r}. Mind capital letters.")
            else:
                for a, b in ((n.this, n.expression), (n.expression, n.this)):
                    name, lowered = column(a)
                    one(name, b, lowered)
        return list(dict.fromkeys(problems)), list(dict.fromkeys(matched))

    def each_filter_alone(self, sql: str) -> tuple[list[str], list[str]]:
        """For a query that found nothing: the conditions that match nothing by themselves, and how many rows each of the others matches."""
        tree = sqlglot.parse_one(sql, read="duckdb")
        steps = tree.args.get("with_") or tree.args.get("with")
        prefix = steps.sql(dialect="duckdb") + " " if steps else ""
        empty, fine = [], []
        for select in tree.find_all(exp.Select):
            where, origin = select.args.get("where"), select.args.get("from_") or select.args.get("from")
            if not where or not origin or select.find_ancestor(exp.Exists, exp.Subquery):
                continue
            parts = list(where.this.flatten()) if isinstance(where.this, exp.And) else [where.this]
            # Conditions on the same column are also tried together, so that "2021 and 2022 at once" is seen as a mistake.
            by_column: dict[tuple, list] = {}
            for p in parts:
                by_column.setdefault(tuple(sorted({c.sql() for c in p.find_all(exp.Column)})), []).append(p)
            parts += [exp.and_(*(p.copy() for p in same)) for same in by_column.values() if len(same) > 1]
            for part in parts:
                probe = select.copy()
                for a in ("with", "with_", "group", "having", "order", "limit", "distinct", "qualify", "windows"):
                    probe.set(a, None)
                probe.set("expressions", [sqlglot.parse_one("count(*)")])
                probe.set("where", exp.Where(this=part.copy()))
                n = self.db.run(prefix + probe.sql(dialect="duckdb")).rows[0][0]
                text = part.sql(dialect="duckdb")
                (fine if n else empty).append(f"{text}: {n:,} rows" if n else text)
        return empty, fine
