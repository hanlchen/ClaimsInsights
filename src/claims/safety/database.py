"""A locked-down, read-only connection. Second layer of protection behind the SQL guard."""

import threading
from dataclasses import dataclass
from pathlib import Path

import duckdb

from claims.metrics import ROOT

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
    def __init__(self, path: Path = DATABASE):
        if not Path(path).exists():
            raise FileNotFoundError(f"{path} not found. Run: uv run claims-build")
        self._con = duckdb.connect(str(path), read_only=True, config=LOCKDOWN)

    def run(self, sql: str, max_rows: int = MAX_ROWS, timeout: float = TIMEOUT_SECONDS) -> Result:
        """Run SQL that has already passed the guard, or that our own code wrote."""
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
        if len(rows) > max_rows:
            raise QueryFailed(f"The query returned more than {max_rows} rows. Group the results.")
        return Result(columns, rows)

    def close(self):
        self._con.close()
