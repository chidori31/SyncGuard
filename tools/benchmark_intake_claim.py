"""Compare the pending-claim predicate on a temporary synthetic table."""

import argparse
import json
import os
from statistics import median

import psycopg

QUERY = """
    SELECT event_id FROM intake_bench
    WHERE state='pending' AND available_at <= CURRENT_TIMESTAMP
    ORDER BY available_at,event_id FOR UPDATE SKIP LOCKED LIMIT 1
"""


def plans(cursor):
    cursor.execute(QUERY)
    results = []
    for _ in range(3):
        cursor.execute("EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + QUERY)
        results.append(cursor.fetchone()[0][0])
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rows", type=int, default=100_000)
    args = parser.parse_args()
    if not 100 <= args.rows <= 1_000_000:
        parser.error("--rows must be between 100 and 1000000")
    report = {}
    with psycopg.connect(os.environ["BENCH_DATABASE_DSN"]) as db, db.cursor() as cursor:
        cursor.execute("SHOW server_version")
        report["server"] = cursor.fetchone()[0]
        cursor.execute("""
            CREATE TEMP TABLE intake_bench(
                event_id text PRIMARY KEY, state text, available_at timestamptz
            )
        """)
        cursor.execute(
            """
            INSERT INTO intake_bench
            SELECT n::text, CASE WHEN n %% 100 = 0 THEN 'pending' ELSE 'processed' END,
                   CURRENT_TIMESTAMP - n * INTERVAL '1 second'
            FROM generate_series(1, %s) AS n
        """,
            (args.rows,),
        )
        cursor.execute("ANALYZE intake_bench")
        before = plans(cursor)
        cursor.execute("""
            CREATE INDEX ON intake_bench (available_at,event_id) WHERE state='pending';
            ANALYZE intake_bench
        """)
        after = plans(cursor)
    report["rows"] = args.rows
    report["pending"] = args.rows // 100
    report["before"] = before
    report["after"] = after
    report["median_ms"] = {
        label: median(run["Execution Time"] for run in runs) for label, runs in (("before", before), ("after", after))
    }
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
