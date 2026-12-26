"""Check new data files against the ones in use, and take them into use when nothing needs a decision.

uv run claims-update --from FOLDER             shows what changed. Changes nothing
uv run claims-update --from FOLDER --approve   builds, checks and takes it into use, if nothing is marked STOP
uv run claims-publish                          then sends it to PostgreSQL, together with its catalog

STOP: the app would break or could give wrong answers. CHECK: works, but a person should look."""

import argparse
import re
import shutil
import sys
from dataclasses import dataclass, replace
from pathlib import Path

import duckdb
import yaml

from claims import data_catalog, metrics
from claims.build_sql import metric_sql
from claims.ingest import build as B
from claims.ingest.schema import ALLOWED_VALUES, PINS, SOURCES, Source
from claims.plan import YEARS, Catalog, Plan
from claims.safety.database import DATABASE, Database

ROOT = metrics.ROOT
RAW = ROOT / "data" / "raw"
FEW = 60  # a column with this many different values or fewer is compared value by value
SAME = 0.9  # a new column holding this share of a missing column's values is probably that column, renamed


@dataclass
class Finding:
    level: str  # STOP or CHECK
    file: str
    text: str


def _q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _load(con, name: str, path: Path) -> list[str]:
    con.execute(f"CREATE TABLE {name} AS SELECT * FROM read_csv(?, header=true, all_varchar=true, nullstr='', delim=',', quote='\"')", [str(path)])
    return [r[0] for r in con.execute(f"DESCRIBE {name}").fetchall()]


def used_by(column: str) -> list[str]:
    """What reads a column: the tables agents see, and the approved metrics."""
    word = re.compile(rf"\b{re.escape(column)}\b")
    found = []
    for file in ("clean.sql", "mart.sql"):
        if word.search((B.HERE / file).read_text()):
            found.append(file)
    for key, m in metrics.load()["metrics"].items():
        if word.search(str(m.get("expression", ""))):
            found.append(f"metric {m['name']}")
    return found


def compare(old: Path, new: Path, sources: tuple[Source, ...] = SOURCES) -> list[Finding]:
    found: list[Finding] = []
    for s in sources:
        file = f"{s.name}.csv"
        say = lambda level, text: found.append(Finding(level, file, text))
        if not (new / file).exists():
            say("STOP", "The file is missing.")
            continue
        with duckdb.connect() as con:
            before, now = _load(con, "o", old / file), _load(con, "n", new / file)
            rows = [con.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in "on"]
            if rows[1] < 0.8 * rows[0]:
                say("CHECK", f"It has {rows[1]:,} rows, down from {rows[0]:,}. Is it complete?")
            gone, added = [c for c in before if c not in now], [c for c in now if c not in before]
            for c in gone:
                likely = [a for a in added if (share := con.execute(
                    f"SELECT avg((x IN (SELECT {_q(a)} FROM n))::INT) FROM (SELECT DISTINCT {_q(c)} AS x FROM o WHERE {_q(c)} IS NOT NULL)").fetchone()[0]) and share >= SAME]
                uses = used_by(c)
                say("STOP" if uses or likely else "CHECK", f"Column {c} is gone."
                    + (f" It looks renamed to {' or '.join(likely)}. Confirm that they mean the same." if likely else "")
                    + (f" Used by: {', '.join(uses)}." if uses else " Nothing uses it."))
            for c in added:
                say("CHECK", f"New column {c}. The AI cannot see it. To use it, add it to mart.sql and describe it in config/columns.yml.")
            for c in [c for c in before if c in now]:
                kind = {"FLAG": "INTEGER"}.get(s.types.get(c, ""), s.types.get(c, ""))
                if kind:
                    bad = con.execute(f"SELECT count(*), min({_q(c)}) FROM n WHERE {_q(c)} IS NOT NULL AND try_cast({_q(c)} AS {kind}) IS NULL").fetchone()
                    if bad[0]:
                        say("STOP", f"Column {c}: {bad[0]:,} values are not a valid {kind}, such as {bad[1]!r}.")
                        continue
                if kind == "DATE" and c in ("service_date_from", "fill_date"):
                    other = [r[0] for r in con.execute(f"SELECT DISTINCT year({_q(c)}::DATE) FROM n WHERE {_q(c)} IS NOT NULL ORDER BY 1").fetchall() if r[0] not in YEARS]
                    if other:
                        say("STOP", f"Column {c} has dates in {', '.join(map(str, other))}. The app only knows {YEARS[0]} to {YEARS[-1]}.")
                blank = [con.execute(f"SELECT avg(({_q(c)} IS NULL)::INT) FROM {t}").fetchone()[0] or 0 for t in "on"]
                if blank[1] > blank[0] + 0.05:
                    say("CHECK", f"Column {c} is blank on {100 * blank[1]:.0f}% of rows, up from {100 * blank[0]:.0f}%.")
                if not kind and con.execute(f"SELECT count(DISTINCT {_q(c)}) FROM o").fetchone()[0] <= FEW:
                    fresh = [r[0] for r in con.execute(f"SELECT DISTINCT {_q(c)} FROM n WHERE {_q(c)} IS NOT NULL EXCEPT SELECT {_q(c)} FROM o ORDER BY 1 LIMIT 6").fetchall()]
                    if fresh:
                        say("STOP" if (s.name, c) in ALLOWED_VALUES else "CHECK", f"Column {c} has new values: {', '.join(fresh)}."
                            + (" The formulas depend on this column, so decide how to treat them." if (s.name, c) in ALLOWED_VALUES else ""))
    return found


def problems_in(path: Path, catalog: dict) -> list[str]:
    """Whether every column still has a true meaning and every approved metric still runs."""
    db = Database(path)
    guide = yaml.safe_load((ROOT / "config" / "columns.yml").read_text())
    found = []
    for view, v in catalog.items():
        for c in set(v["columns"]) ^ set(guide[view]["columns"]):
            found.append(f"{view}.{c}: " + ("has no meaning in config/columns.yml." if c in v["columns"] else "is described in config/columns.yml but is gone."))
    if found:
        return found
    for view, checks in guide["checks"].items():
        for c in checks:
            if db.run(f"SELECT {c['sql']} FROM mart.{view}").rows[0][0] is not True:
                found.append(f"{view}.{c['column']}: its meaning says {c['says']!r}, which is no longer true.")
    known = Catalog(metrics.load(), db, {**db.files(), "catalog": yaml.safe_dump(catalog)})
    blank = {k: [] if "list" in str(f.annotation) else 0 if f.annotation is int else "" for k, f in Plan.model_fields.items()}
    for key, m in known.metrics.items():
        try:
            rows = db.run(metric_sql(known, Plan(**{**blank, "action": "run_step", "metrics": [key], "years": list(YEARS)}))).rows
            if not rows or rows[0][-1] is None:
                found.append(f"Metric {m['name']} gives no result.")
        except Exception as e:
            found.append(f"Metric {m['name']} does not run: {str(e)[:160]}")
    return found


def take_into_use(new: Path) -> list[str]:
    """Build next to the current database, check it, and only then replace the current one. Returns what stopped it."""
    pinned = []
    for s in SOURCES:
        with duckdb.connect() as con:
            columns = _load(con, "n", new / f"{s.name}.csv")
            pinned.append(replace(s, rows=con.execute("SELECT count(*) FROM n").fetchone()[0], columns=len(columns), sha256=B.sha256(new / f"{s.name}.csv")))
    trial = DATABASE.with_name("claims.trial.duckdb")
    try:
        try:
            facts = B.build(new, trial, pinned)
        except (B.IngestError, duckdb.Error) as e:
            return [str(e)]
        db = Database(trial)
        catalog = data_catalog.generate(db)
        db.close()
        if wrong := problems_in(trial, catalog):
            return wrong
        shutil.copy2(DATABASE, DATABASE.with_name("claims.before.duckdb"))
        keep = RAW.with_name("raw.before")
        if keep.exists():
            shutil.rmtree(keep)
        shutil.copytree(RAW, keep)
        for s in SOURCES:
            shutil.copy2(new / f"{s.name}.csv", RAW)
        trial.replace(DATABASE)
        data_catalog.FILE.write_text(data_catalog.as_text(catalog))
        PINS.write_text("# Written by claims-update when new data is approved. Do not edit.\n"
                        + yaml.safe_dump({s.name: {"rows": s.rows, "columns": s.columns, "sha256": s.sha256} for s in pinned}, sort_keys=False))
        (ROOT / "docs" / "data-quality.md").write_text(B.report.to_markdown(facts))
        return []
    finally:
        trial.unlink(missing_ok=True)


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--from", dest="folder", type=Path, required=True, help="folder with the new files")
    p.add_argument("--approve", action="store_true", help="take the new data into use")
    a = p.parse_args()
    found = compare(RAW, a.folder)
    for f in sorted(found, key=lambda f: f.level != "STOP"):
        print(f"{f.level:5}  {f.file}: {f.text}")
    stops = sum(f.level == "STOP" for f in found)
    if not found:
        print("No change in structure or in the lists of values.")
    if stops:
        sys.exit(f"\n{stops} to fix first. The data in use was not touched.")
    if not a.approve:
        print("\nNothing was changed. To take this data into use, run it again with --approve.")
        return
    if wrong := take_into_use(a.folder):
        sys.exit("The new data was not taken into use:\n" + "\n".join(f"- {w}" for w in wrong))
    print("\nThe new data is in use on this computer, with a new catalog. Next: uv run pytest, then uv run claims-publish.")


if __name__ == "__main__":
    main()
