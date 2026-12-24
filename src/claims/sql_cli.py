"""Run your own SQL on the claims data. Read-only, free, and no model is used.

    uv run claims-sql                      type queries, each ending with ;
    uv run claims-sql "SELECT ..."         run one query
"""

import sys

from claims.safety.database import Database, QueryFailed

SHOW = 50
TABLES = "SELECT table_name AS view_name FROM information_schema.tables WHERE table_schema = 'mart' ORDER BY 1"


def run(db: Database, sql: str) -> str:
    sql = sql.strip().rstrip(";").strip()
    if not sql:
        return ""
    if sql.lower() == "tables":
        sql = TABLES
    try:
        r = db.run(sql, max_rows=100_000)
    except QueryFailed as e:
        return f"Error: {e}"
    rows = [r.columns] + [["" if v is None else str(v) for v in row] for row in r.rows[:SHOW]]
    wide = [max(len(x[i]) for x in rows) for i in range(len(r.columns))]
    lines = ["  ".join(v.ljust(w) for v, w in zip(row, wide)).rstrip() for row in rows]
    lines.insert(1, "  ".join("-" * w for w in wide))
    more = f", first {SHOW} shown" if len(r.rows) > SHOW else ""
    return "\n".join(lines) + f"\n({len(r.rows):,} rows{more})"


def main():
    try:
        db = Database()
    except FileNotFoundError as e:
        sys.exit(str(e))
    if len(sys.argv) > 1:
        print(run(db, " ".join(sys.argv[1:])))
        return
    print("Type SQL and end it with ;   Type tables; to list the views, or quit to leave.")
    lines: list[str] = []
    while True:
        try:
            line = input("sql> " if not lines else "...> ")
        except (EOFError, KeyboardInterrupt):
            print()
            return
        if not lines and line.strip().lower().rstrip(";") in ("quit", "exit"):
            return
        lines.append(line)
        if line.rstrip().endswith(";"):
            print(run(db, "\n".join(lines)) + "\n")
            lines = []


if __name__ == "__main__":
    main()
