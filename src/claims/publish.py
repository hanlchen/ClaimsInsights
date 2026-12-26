"""Copy the finished tables into PostgreSQL: uv run claims-publish

The address of the owner's login is in the environment variable CLAIMS_OWNER_URL. The new tables are loaded next to the old ones and take
their place in one step, so the app never sees half of a load. The version before stays, and --back returns to it."""

import argparse
import hashlib
import os
import sys
from datetime import datetime, timezone

import duckdb
import psycopg
from psycopg import sql as S

from claims import data_catalog, queue
from claims.runs import LOGGER, SETUP
from claims.safety.database import DATABASE, Database
from claims.safety.sql_guard import ALLOWED_VIEWS

READER = "claims_reader"
# Text sorts by character code, as in the local file. Otherwise the server's language setting decides, and ties and lists change order.
KINDS = {"VARCHAR": 'text COLLATE "C"', "DOUBLE": "double precision"}


def _prepare(con) -> None:
    """The reader can read the mart tables and do nothing else."""
    if not con.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (READER,)).fetchone():
        con.execute(S.SQL("CREATE ROLE {} LOGIN").format(S.Identifier(READER)))  # its password is set by hand, never by this program
    con.execute(S.SQL("ALTER ROLE {} SET default_transaction_read_only = on").format(S.Identifier(READER)))
    con.execute(S.SQL("ALTER ROLE {} SET statement_timeout = '10s'").format(S.Identifier(READER)))
    con.execute(S.SQL("ALTER ROLE {} CONNECTION LIMIT 20").format(S.Identifier(READER)))
    if not con.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (LOGGER,)).fetchone():
        con.execute(S.SQL("CREATE ROLE {} LOGIN").format(S.Identifier(LOGGER)))  # may add to the run log and read it, and nothing else
    if not con.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (queue.QUEUER,)).fetchone():
        con.execute(S.SQL("CREATE ROLE {} LOGIN").format(S.Identifier(queue.QUEUER)))  # may use the queue of the API, and nothing else
    con.execute(S.SQL("ALTER ROLE {} CONNECTION LIMIT 20").format(S.Identifier(queue.QUEUER)))
    for line in (*SETUP, *queue.SETUP):
        con.execute(line)
    con.execute("REVOKE ALL ON SCHEMA public FROM PUBLIC")
    con.execute(S.SQL("REVOKE TEMPORARY ON DATABASE {} FROM PUBLIC").format(S.Identifier(con.info.dbname)))


def _copy(source, con) -> dict[str, int]:
    con.execute("DROP SCHEMA IF EXISTS mart_new CASCADE")
    con.execute("CREATE SCHEMA mart_new")
    counts = {}
    for view in sorted(ALLOWED_VIEWS):
        columns = [(r[0], KINDS.get(r[1], r[1])) for r in source.execute(f"DESCRIBE mart.{view}").fetchall()]
        table = S.Identifier("mart_new", view)
        con.execute(S.SQL("CREATE TABLE {} ({})").format(table, S.SQL(", ").join(S.SQL("{} {}").format(S.Identifier(c), S.SQL(k)) for c, k in columns)))
        rows = source.execute(f"SELECT * FROM mart.{view}")
        with con.cursor() as cursor, cursor.copy(S.SQL("COPY {} FROM STDIN").format(table)) as copy:
            while some := rows.fetchmany(5000):
                for r in some:
                    copy.write_row(r)
        counts[view] = con.execute(S.SQL("SELECT count(*) FROM {}").format(table)).fetchone()[0]
        want = source.execute(f"SELECT count(*) FROM mart.{view}").fetchone()[0]
        if counts[view] != want:
            raise SystemExit(f"{view}: {counts[view]} rows arrived, but there are {want}. Nothing was changed.")
        con.execute(S.SQL("ANALYZE {}").format(table))
    return counts


def _about(path) -> dict[str, str]:
    """What the app needs to know about this data. Refused when the saved catalog is not the one for this data."""
    db = Database(path)
    files = db.files()
    if data_catalog.as_text(data_catalog.generate(db)) != files["catalog"]:
        raise SystemExit("config/catalog.yml does not match the data. Run: uv run claims-update (or claims-catalog). Nothing was changed.")
    data = hashlib.sha256(path.read_bytes()).hexdigest()
    mark = hashlib.sha256("".join([data, *(files[n] for n in ("catalog", "columns", "metrics"))]).encode()).hexdigest()[:10]
    return {**files, "version": f"{datetime.now(timezone.utc):%Y-%m-%d %H:%M:%S} {mark}"}


def _swap(con, new: str, old: str) -> None:
    """new becomes mart, and mart becomes old."""
    con.execute(S.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(S.Identifier(old)) if old != new else "SELECT 1")
    if con.execute("SELECT to_regnamespace('mart')").fetchone()[0]:
        con.execute(S.SQL("REVOKE USAGE ON SCHEMA mart FROM {}").format(S.Identifier(READER)))
        con.execute(S.SQL("ALTER SCHEMA mart RENAME TO {}").format(S.Identifier("mart_leaving")))
    con.execute(S.SQL("ALTER SCHEMA {} RENAME TO mart").format(S.Identifier(new)))
    if con.execute("SELECT to_regnamespace('mart_leaving')").fetchone()[0]:
        con.execute(S.SQL("ALTER SCHEMA mart_leaving RENAME TO {}").format(S.Identifier(old)))
    con.execute(S.SQL("GRANT USAGE ON SCHEMA mart TO {}").format(S.Identifier(READER)))
    con.execute(S.SQL("GRANT SELECT ON ALL TABLES IN SCHEMA mart TO {}").format(S.Identifier(READER)))


def publish(address: str, path=DATABASE) -> dict[str, int]:
    about = _about(path)
    with duckdb.connect(str(path), read_only=True) as source, psycopg.connect(address) as con:  # one transaction: all of it or nothing
        _prepare(con)
        counts = _copy(source, con)
        con.execute("CREATE TABLE mart_new.about (name text PRIMARY KEY, value text NOT NULL)")
        for pair in about.items():
            con.execute("INSERT INTO mart_new.about VALUES (%s, %s)", pair)
        _swap(con, "mart_new", "mart_before")
    return counts


def back(address: str) -> None:
    with psycopg.connect(address) as con:
        if not con.execute("SELECT to_regnamespace('mart_before')").fetchone()[0]:
            raise SystemExit("There is no earlier version to go back to.")
        _swap(con, "mart_before", "mart_before")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--back", action="store_true", help="return to the version before")
    args = p.parse_args()
    address = os.environ.get("CLAIMS_OWNER_URL")
    if not address:
        sys.exit("Set CLAIMS_OWNER_URL to the address of the database first.")
    if args.back:
        back(address)
        print("Back to the version before.")
        return
    for view, n in publish(address).items():
        print(f"{view}: {n:,} rows")


if __name__ == "__main__":
    main()
