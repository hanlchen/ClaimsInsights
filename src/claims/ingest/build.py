"""Build data/claims.duckdb from the pinned source files. Run: uv run claims-build"""

import argparse
import hashlib
import os
import sys
import urllib.request
from collections.abc import Sequence
from pathlib import Path

import duckdb

from claims.ingest import report
from claims.ingest.schema import ALLOWED_VALUES, BASE_URL, SOURCES, Source

ROOT = Path(__file__).resolve().parents[3]
HERE = Path(__file__).resolve().parent


class IngestError(Exception):
    """The source data broke a rule that must stop the build."""


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def download(raw_dir: Path) -> None:
    raw_dir.mkdir(parents=True, exist_ok=True)
    for s in SOURCES:
        path = raw_dir / f"{s.name}.csv"
        if path.exists():
            continue  # its checksum is checked in load_raw
        print(f"Downloading {s.name}.csv")
        part = path.with_suffix(".part")
        with urllib.request.urlopen(f"{BASE_URL}/{s.name}.csv", timeout=60) as r:
            part.write_bytes(r.read())
        part.replace(path)


def load_raw(con: duckdb.DuckDBPyConnection, raw_dir: Path, sources: Sequence[Source]) -> None:
    con.execute("CREATE SCHEMA raw")
    for s in sources:
        path = raw_dir / f"{s.name}.csv"
        if not path.exists():
            raise IngestError(f"{s.name}: file not found at {path}")
        digest = sha256(path)
        if digest != s.sha256:
            raise IngestError(f"{s.name}: checksum differs from the pinned file")
        # Only an empty field becomes NULL, so the text "None" survives in every column.
        con.execute(
            f"""CREATE TABLE raw.{s.name} AS
                SELECT *, ? AS _file, now() AS _loaded_at, ? AS _sha256
                FROM read_csv(?, header=true, all_varchar=true, nullstr='', delim=',', quote='"')""",
            [path.name, digest, str(path)],
        )
        n_rows = con.execute(f"SELECT count(*) FROM raw.{s.name}").fetchone()[0]
        n_cols = len(source_columns(con, s.name))
        if (n_rows, n_cols) != (s.rows, s.columns):
            raise IngestError(
                f"{s.name}: expected {s.rows} rows x {s.columns} columns, found {n_rows} x {n_cols}"
            )


def source_columns(con: duckdb.DuckDBPyConnection, table: str) -> list[str]:
    rows = con.execute(f"DESCRIBE raw.{table}").fetchall()
    return [r[0] for r in rows if not r[0].startswith("_")]


def build_typed(con: duckdb.DuckDBPyConnection, sources: Sequence[Source]) -> None:
    con.execute("CREATE SCHEMA typed")
    for s in sources:
        select = []
        for col in source_columns(con, s.name):
            text = f"trim({col})"
            type_ = s.types.get(col)
            if type_ is None:
                select.append(f"{text} AS {col}")
                continue
            sql_type = "INTEGER" if type_ == "FLAG" else type_
            check_converts(con, s.name, col, text, type_, sql_type)
            select.append(f"CAST({text} AS {sql_type}) AS {col}")
        con.execute(f"CREATE TABLE typed.{s.name} AS SELECT {', '.join(select)} FROM raw.{s.name}")


def check_converts(con, table: str, col: str, text: str, type_: str, sql_type: str) -> None:
    """Every typed column is complete in the pinned files, so a blank is an error too."""
    bad = f"try_cast({text} AS {sql_type}) IS NULL"
    if type_ == "DATE":
        bad += f" OR NOT regexp_full_match({text}, '\\d{{4}}-\\d{{2}}-\\d{{2}}')"
    elif type_ == "FLAG":
        bad += f" OR {text} NOT IN ('0', '1')"
    else:  # refuse to round silently
        bad += f" OR abs(try_cast({text} AS DOUBLE) - try_cast({text} AS {sql_type})::DOUBLE) > 1e-9"
    n, example = con.execute(
        f"SELECT count(*), min(coalesce({text}, '(blank)')) FROM raw.{table} WHERE {bad}"
    ).fetchone()
    if n:
        raise IngestError(f"{table}.{col}: {n} values are not a valid {type_}, for example {example!r}")


def check_typed(con: duckdb.DuckDBPyConnection, sources: Sequence[Source]) -> None:
    for s in sources:
        keys = ", ".join(s.key)
        any_null = " OR ".join(f"{k} IS NULL" for k in s.key)
        if n := con.execute(f"SELECT count(*) FROM typed.{s.name} WHERE {any_null}").fetchone()[0]:
            raise IngestError(f"{s.name}: {n} rows have a blank key ({keys})")
        if n := con.execute(
            f"SELECT count(*) FROM (SELECT 1 FROM typed.{s.name} GROUP BY {keys} HAVING count(*) > 1)"
        ).fetchone()[0]:
            raise IngestError(f"{s.name}: {n} duplicated keys ({keys})")
    for table in ("medical_claims", "pharmacy_claims", "adherence"):
        if n := con.execute(
            f"SELECT count(*) FROM typed.{table} ANTI JOIN typed.members USING (member_id)"
        ).fetchone()[0]:
            raise IngestError(f"{table}: {n} rows have no matching member")
    for (table, col), allowed in ALLOWED_VALUES.items():
        found = {r[0] for r in con.execute(f"SELECT DISTINCT {col} FROM typed.{table}").fetchall()}
        if unexpected := found - allowed:
            raise IngestError(f"{table}.{col}: unexpected values {sorted(map(str, unexpected))}")


def load_denial_codes(con: duckdb.DuckDBPyConnection, path: Path) -> None:
    con.execute(
        "CREATE TABLE clean.denial_codes AS SELECT * FROM read_csv(?, header=true, all_varchar=true)",
        [str(path)],
    )
    missing = con.execute(
        """SELECT DISTINCT denial_code_carc FROM clean.medical_claims
           WHERE denial_code_carc IS NOT NULL
             AND denial_code_carc NOT IN (SELECT denial_code FROM clean.denial_codes)"""
    ).fetchall()
    if missing:
        raise IngestError(f"denial codes without a description: {sorted(r[0] for r in missing)}")


def check_no_rows_lost(con: duckdb.DuckDBPyConnection, sources: Sequence[Source]) -> None:
    for s in sources:
        n = con.execute(f"SELECT count(*) FROM clean.{s.name}").fetchone()[0]
        if n != s.rows:
            raise IngestError(f"clean.{s.name}: has {n} rows, raw has {s.rows}")


def build(raw_dir: Path, db_path: Path, sources: Sequence[Source] = SOURCES,
          denial_codes: Path = ROOT / "config" / "denial_codes.csv") -> dict:
    """Build into a temporary file, then swap it in. A failed build leaves the old database alone."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = db_path.with_suffix(".building")
    tmp.unlink(missing_ok=True)
    try:
        with duckdb.connect(str(tmp)) as con:
            load_raw(con, raw_dir, sources)
            build_typed(con, sources)
            check_typed(con, sources)
            con.execute("CREATE SCHEMA clean")
            con.execute((HERE / "clean.sql").read_text())
            check_no_rows_lost(con, sources)
            load_denial_codes(con, denial_codes)
            con.execute("DROP SCHEMA typed CASCADE")
            con.execute("CREATE SCHEMA mart")
            con.execute((HERE / "mart.sql").read_text())
            facts = report.collect(con)
        os.replace(tmp, db_path)
        return facts
    finally:
        tmp.unlink(missing_ok=True)
        Path(f"{tmp}.wal").unlink(missing_ok=True)


def main() -> int:
    p = argparse.ArgumentParser(description="Build the claims database from the pinned files.")
    p.add_argument("--raw-dir", type=Path, default=ROOT / "data" / "raw")
    p.add_argument("--db", type=Path, default=ROOT / "data" / "claims.duckdb")
    p.add_argument("--report", type=Path, default=ROOT / "docs" / "data-quality.md")
    a = p.parse_args()
    try:
        download(a.raw_dir)
        facts = build(a.raw_dir, a.db)
    except (IngestError, duckdb.Error, OSError) as e:
        print(f"BUILD FAILED: {e}", file=sys.stderr)
        return 1
    a.report.write_text(report.to_markdown(facts))
    print(f"Built {a.db}\nReport: {a.report}\nFingerprint: {facts['fingerprint']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
