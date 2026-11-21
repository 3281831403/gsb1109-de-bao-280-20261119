#!/usr/bin/env python3
"""Reproducible diagnosis: two PyPika-built reports both missing report_no 'X'.

Business rule (one station, two years of daily rows):
  1. per year, take the first 10 rows ordered by day (ties by unique event key)
  2. merge the two years, take the global top 3 ordered by score

Report 1 (as shipped) applies the 10-row LIMIT *after* merging the years.
Report 2 (as shipped) limits per year but merges with plain UNION (distinct),
which collapses two different source events that project to the same row.

Run from the repo root:  python3 diagnosis/run_diagnosis.py
Writes:                  diagnosis/diagnosis_log.txt
The library is not modified; SQLite is in-memory only.
"""
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from pypika import Order, Query, Table  # noqa: E402

STATION = "S1"
PER_YEAR_LIMIT = 10
TOP_N = 3

t = Table("daily_reports")

# (event_id, report_no, day, score, year) -- event_id is the unique source event key
ROWS = [
    ("E2024-001", "X",   "2024-01-01", 99, 2024),
    ("E2024-002", "Y",   "2024-01-02", 98, 2024),
    ("E2024-003", "Z",   "2024-01-03", 97, 2024),
    ("E2024-004", "R04", "2024-01-04", 90, 2024),
    ("E2024-005", "R05", "2024-01-05", 89, 2024),
    ("E2024-006", "R06", "2024-01-06", 88, 2024),
    ("E2024-007", "R07", "2024-01-07", 87, 2024),
    ("E2024-008", "R08", "2024-01-08", 86, 2024),
    ("E2024-009", "R09", "2024-01-09", 85, 2024),
    ("E2024-010", "R10", "2024-01-10", 84, 2024),
    # time tie with E2024-010 at the per-year cut boundary, loses by event key;
    # score 96 is high but the business rule limits by time first
    ("E2024-011", "R11", "2024-01-10", 96, 2024),
    ("E2024-012", "R12", "2024-01-11", 95, 2024),
    ("E2025-001", "X",   "2025-01-01", 99, 2025),  # second source event for 'X'
    ("E2025-002", "W02", "2025-01-02", 94, 2025),
    ("E2025-003", "W03", "2025-01-03", 93, 2025),
    ("E2025-004", "W04", "2025-01-04", 92, 2025),
    ("E2025-005", "W05", "2025-01-05", 91, 2025),
    ("E2025-006", "W06", "2025-01-06", 90, 2025),
    ("E2025-007", "W07", "2025-01-07", 89, 2025),
    ("E2025-008", "W08", "2025-01-08", 88, 2025),
    ("E2025-009", "W09", "2025-01-09", 87, 2025),
    ("E2025-010", "W10", "2025-01-10", 86, 2025),
    ("E2025-011", "R13", "2025-01-11", 85, 2025),
    ("E2025-012", "R14", "2025-01-12", 84, 2025),
]

LOG_PATH = Path(__file__).with_name("diagnosis_log.txt")
_log = LOG_PATH.open("w", encoding="utf-8")


def emit(text=""):
    print(text)
    _log.write(text + "\n")


def run(conn, title, sql):
    emit(f"\n### {title}")
    emit(sql.rstrip(";") + ";")
    cur = conn.execute(sql)
    cols = [d[0] for d in cur.description]
    rows = cur.fetchall()
    emit("    " + " | ".join(cols))
    for row in rows:
        emit("    " + " | ".join(str(v) for v in row))
    emit(f"    ({len(rows)} row(s))")
    return rows


def year_top10(year, cols):
    """Per-year business selection: ORDER BY day, event_id LIMIT 10 (subquery)."""
    inner = (
        Query.from_(t)
        .select(*cols)
        .where((t.station == STATION) & (t.year == year))
        .orderby(t.day)
        .orderby(t.event_id)
        .limit(PER_YEAR_LIMIT)
    )
    return Query.from_(inner).select("*")


def merged_limit_union(set_op):
    """Buggy shape: UNION the years first, ORDER BY day LIMIT 10 on the merge."""
    def arm(year):
        return (
            Query.from_(t)
            .select(t.report_no, t.score, t.day)
            .where((t.station == STATION) & (t.year == year))
        )

    combined = set_op(arm(2024), arm(2025))
    return combined.orderby("day").limit(PER_YEAR_LIMIT)


def per_year_limit_union(set_op, with_key=False):
    """Correct limit position: LIMIT 10 inside each year's subquery."""
    cols = [t.report_no, t.score] + ([t.event_id] if with_key else [])
    a = year_top10(2024, cols)
    b = year_top10(2025, cols)
    return set_op(a, b)


def final_top3(candidates_sql, extra_order=None, with_key=False):
    """Global top 3 by score from the merged candidates."""
    cols = ["report_no", "score"] + (["event_id"] if with_key else [])
    q = Query.from_(candidates_sql).select(*cols).orderby("score", order=Order.desc)
    if extra_order:
        q = q.orderby(extra_order)
    return q.limit(TOP_N)


def union(a, b):
    # SQLite rejects parenthesised UNION arms; emit "SELECT ... UNION SELECT ..."
    a.wrap_set_operation_queries = False
    return a.union(b)


def union_all(a, b):
    a.wrap_set_operation_queries = False
    return a.union_all(b)


def main():
    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE daily_reports ("
        "station TEXT, event_id TEXT PRIMARY KEY, report_no TEXT, "
        "day TEXT, score INTEGER, year INTEGER)"
    )
    conn.executemany(
        "INSERT INTO daily_reports (event_id, report_no, day, score, year) "
        "VALUES (?,?,?,?,?)",
        [(e, r, d, s, y) for e, r, d, s, y in ROWS],
    )
    conn.execute("UPDATE daily_reports SET station = ?", (STATION,))

    emit("PyPika report diagnosis -- station S1, years 2024/2025")
    emit(f"business rule: per year ORDER BY day LIMIT {PER_YEAR_LIMIT}, "
         f"then merged ORDER BY score DESC LIMIT {TOP_N}")

    # ------------------------------------------------------------------ #
    emit("\n== Step 0: source data and per-year candidate keys (diagnostic side query) ==")
    for year in (2024, 2025):
        q = (
            Query.from_(t)
            .select(t.event_id, t.report_no, t.score, t.day)
            .where((t.station == STATION) & (t.year == year))
            .orderby(t.day)
            .orderby(t.event_id)
        )
        run(conn, f"all {year} rows in business order (LIMIT {PER_YEAR_LIMIT} line marked)", str(q))
        emit(f"    --> first {PER_YEAR_LIMIT} enter the per-year candidates; "
             f"the rest are cut by the per-year LIMIT")

    # ------------------------------------------------------------------ #
    emit("\n== Step 1: Report 1 as shipped (LIMIT applied to the merged union) ==")
    r1 = final_top3(merged_limit_union(union_all))
    run(conn, "Report 1: UNION ALL both years, then ORDER BY day LIMIT 10, then top 3 by score", str(r1))
    emit("    note: ORDER BY day + LIMIT 10 sits OUTSIDE the union -> all 2025 rows,")
    emit("    including E2025-001 (report_no X, score 99), are cut before scoring.")

    # ------------------------------------------------------------------ #
    emit("\n== Step 2: Report 2 as shipped (per-year LIMIT, plain UNION) ==")
    r2 = final_top3(per_year_limit_union(union))
    run(conn, "Report 2: per-year LIMIT 10 subqueries, UNION (distinct), then top 3 by score", str(r2))

    emit("\n-- dedup evidence without touching the original UNION projection --")
    run(conn, "same union with UNION ALL (count only)",
        "SELECT COUNT(*) AS n FROM (" + str(per_year_limit_union(union_all)) + ")")
    run(conn, "same union with UNION distinct (count only)",
        "SELECT COUNT(*) AS n FROM (" + str(per_year_limit_union(union)) + ")")
    # collision finder: side query, original projection untouched
    sub24 = str(year_top10(2024, [t.event_id, t.report_no, t.score]))
    sub25 = str(year_top10(2025, [t.event_id, t.report_no, t.score]))
    run(conn, "which selected events project to the same (report_no, score) row",
        "SELECT a.event_id AS key_2024, b.event_id AS key_2025, a.report_no, a.score "
        f"FROM ({sub24}) a JOIN ({sub25}) b "
        "ON a.report_no = b.report_no AND a.score = b.score")

    # ------------------------------------------------------------------ #
    emit("\n== Step 3: independent controls (2x2: limit position x dedup mode) ==")
    combos = [
        ("merged LIMIT + UNION ALL  (= Report 1)", merged_limit_union(union_all)),
        ("merged LIMIT + UNION      (cross control)", merged_limit_union(union)),
        ("per-year LIMIT + UNION    (= Report 2)", per_year_limit_union(union)),
        ("per-year LIMIT + UNION ALL (both fixed)", per_year_limit_union(union_all)),
    ]
    for label, candidates in combos:
        q = final_top3(candidates)
        rows = run(conn, label, str(q))
        visible = [(r[0], r[1]) for r in rows]
        emit(f"    => visible (report_no, score): {visible}")

    # ------------------------------------------------------------------ #
    emit("\n== Step 4: correct construction (per-year LIMIT, UNION ALL, event key kept) ==")
    final = final_top3(per_year_limit_union(union_all, with_key=True),
                       extra_order="event_id", with_key=True)
    run(conn, "final top 3, ties on score broken by unique event key", str(final))
    emit("    E2024-001 and E2025-001 both score 99 -> tie resolved by event_id;")
    emit("    both source events are kept (UNION ALL), so 'X' correctly appears twice.")

    emit("\n== Conclusion ==")
    emit("Report 1 loses E2025-001 (X,99) at the misplaced merged LIMIT 10 (before scoring).")
    emit("Report 2 selects E2025-001 into the 2025 ten, then plain UNION collapses it")
    emit("into E2024-001's identical (X,99) projection (after selection).")
    emit("Both shipped reports therefore show [X, Y, Z] instead of [X, X, Y].")

    _log.close()
    print(f"\nlog written to {LOG_PATH}")


if __name__ == "__main__":
    main()
