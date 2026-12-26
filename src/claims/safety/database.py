"""A locked-down, read-only connection. Second layer of protection behind the SQL guard.

The data is in a DuckDB file, unless the environment variable CLAIMS_DATABASE_URL gives the address of a PostgreSQL database."""

import os
import threading
from dataclasses import dataclass
from pathlib import Path

import duckdb

from claims.metrics import ROOT
from claims.safety import postgres

DATABASE = ROOT / "data" / "claims.duckdb"
MAX_ROWS = 500
TIMEOUT_SECONDS = 10

LOCKDOWN = {
    "enable_external_access": "false",
    "autoinstall_known_extensions": "false",
    "autoload_known_extensions": "false",
    "python_enable_replacements": "false",
    "memory_limit": "1GB",
    "temp_directory": "",
    "lock_configuration": "true",  # keep last: nothing can be changed after this
}


class QueryFailed(Exception):
    pass


@dataclass
class Result:
    columns: list[str]
    rows: list[tuple]


class Database:
    def __init__(self, path: Path | None = None):
        self._address = os.environ.get("CLAIMS_DATABASE_URL", "") if path is None else ""
        if self._address:
            return
        path = path or DATABASE
        if not Path(path).exists():
            raise FileNotFoundError(f"{path} not found. Run: uv run claims-build")
        self._con = duckdb.connect(str(path), read_only=True, config=LOCKDOWN)

    def run(self, sql: str, max_rows: int = MAX_ROWS, timeout: float = TIMEOUT_SECONDS) -> Result:
        """Run SQL that has already passed the guard, or that our own code wrote."""
        columns, rows = self._postgres(sql, max_rows, timeout) if self._address else self._duckdb(sql, max_rows, timeout)
        if len(rows) > max_rows:
            raise QueryFailed(f"The query returned more than {max_rows} rows. Group the results.")
        return Result(columns, rows)

    def _postgres(self, sql: str, max_rows: int, timeout: float):
        try:
            return postgres.run(self._address, sql, max_rows + 1, timeout)
        except postgres.TimedOut:
            raise QueryFailed(f"The query was stopped after {timeout:g} seconds.") from None
        except postgres.Failed as e:
            raise QueryFailed(str(e)[:400]) from None

    def _duckdb(self, sql: str, max_rows: int, timeout: float):
        con = self._con.cursor()
        timer = threading.Timer(timeout, con.interrupt)
        timer.start()
        try:
            cursor = con.execute(sql)
            rows = cursor.fetchmany(max_rows + 1)
            columns = [d[0] for d in cursor.description]
        except duckdb.InterruptException:
            raise QueryFailed(f"The query was stopped after {timeout:g} seconds.") from None
        except duckdb.Error as e:
            raise QueryFailed(str(e)[:400]) from None
        finally:
            timer.cancel()
            con.close()
        return columns, rows

    def files(self) -> dict[str, str]:
        """The catalog, column meanings and formulas that belong to this data. In PostgreSQL they are published together with the data,
        so the two can never be out of step. With the local file they are the ones in config/."""
        if self._address:
            found = dict(self.run("SELECT name, value FROM mart.about").rows)
            if missing := {"catalog", "columns", "metrics", "version"} - set(found):
                raise QueryFailed(f"The published data has no {', '.join(sorted(missing))}. Publish it again.")
            return found
        return {n: (ROOT / "config" / f"{n}.yml").read_text() for n in ("catalog", "columns", "metrics")} | {"version": "local"}

    def version(self) -> str:
        return self.run("SELECT value FROM mart.about WHERE name = 'version'").rows[0][0] if self._address else "local"

    def close(self):
        if not self._address:  # PostgreSQL connections are shared, and stay open for the next question
            self._con.close()
