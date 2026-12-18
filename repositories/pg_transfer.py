"""One-shot transfer of existing Jobs from SQLite to PostgreSQL (P7, 7.4).

Reads jobs, idempotency keys and status history from the legacy SQLite
database and inserts them into PostgreSQL, preserving job identifiers,
statuses, timestamps, results, errors and history.

The transfer is idempotent: rows that already exist in PostgreSQL are
skipped (ON CONFLICT DO NOTHING), so the command can be re-run safely.

Usage:

    python -m repositories.pg_transfer storage/jobs.sqlite3 \\
        "postgresql://user:pass@host:5432/db"

Run ``python -m repositories.migrations_pg <dsn>`` first, so the target
schema exists.
"""

from __future__ import annotations

import sqlite3
import sys

import psycopg


def transfer(sqlite_path: str, pg_dsn: str) -> dict[str, int]:
    """Copy all stored data from SQLite to PostgreSQL.

    Returns a summary with the number of rows actually inserted per
    table (skipped duplicates are not counted).
    """
    source = sqlite3.connect(sqlite_path)
    source.row_factory = sqlite3.Row
    summary = {"jobs": 0, "idempotency_keys": 0, "job_status_history": 0}
    try:
        jobs = source.execute(
            "SELECT * FROM jobs ORDER BY created_at ASC, rowid ASC"
        ).fetchall()
        keys = source.execute("SELECT * FROM idempotency_keys").fetchall()
        history = source.execute(
            "SELECT * FROM job_status_history ORDER BY job_id, seq"
        ).fetchall()

        with psycopg.connect(pg_dsn, autocommit=False) as target:
            for row in jobs:
                cursor = target.execute(
                    "INSERT INTO jobs"
                    " (id, client_id, operation, filename, media_type,"
                    "  document_ref, options, status, result, error,"
                    "  created_at, updated_at)"
                    " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
                    " ON CONFLICT (id) DO NOTHING",
                    (
                        row["id"],
                        row["client_id"],
                        row["operation"],
                        row["filename"],
                        row["media_type"],
                        row["document_ref"],
                        row["options"],
                        row["status"],
                        row["result"],
                        row["error"],
                        row["created_at"],
                        row["updated_at"],
                    ),
                )
                summary["jobs"] += cursor.rowcount

            for row in keys:
                cursor = target.execute(
                    "INSERT INTO idempotency_keys"
                    " (client_id, key, request_hash, job_id, created_at)"
                    " VALUES (%s, %s, %s, %s, %s)"
                    " ON CONFLICT (client_id, key) DO NOTHING",
                    (
                        row["client_id"],
                        row["key"],
                        row["request_hash"],
                        row["job_id"],
                        row["created_at"],
                    ),
                )
                summary["idempotency_keys"] += cursor.rowcount

            for row in history:
                cursor = target.execute(
                    "INSERT INTO job_status_history"
                    " (job_id, seq, status, changed_at)"
                    " VALUES (%s, %s, %s, %s)"
                    " ON CONFLICT (job_id, seq) DO NOTHING",
                    (row["job_id"], row["seq"], row["status"], row["changed_at"]),
                )
                summary["job_status_history"] += cursor.rowcount

            target.commit()
    finally:
        source.close()
    return summary


if __name__ == "__main__":
    if len(sys.argv) != 3:
        print(
            "Usage: python -m repositories.pg_transfer"
            " <sqlite-path> <postgresql-dsn>"
        )
        raise SystemExit(2)
    result = transfer(sys.argv[1], sys.argv[2])
    print(
        "Transfer finished:"
        f" jobs={result['jobs']},"
        f" idempotency_keys={result['idempotency_keys']},"
        f" job_status_history={result['job_status_history']} inserted."
    )
