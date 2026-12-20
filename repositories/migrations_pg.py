"""PostgreSQL schema migrations (P7, 7.4).

Numbered SQL files live in the top-level ``migrations_pg/`` directory.
Applied versions are tracked in the ``schema_migrations`` table, so
running the migrator twice is a no-op.

Migrations are applied explicitly — the application never creates
tables at startup:

    python -m repositories.migrations_pg "postgresql://user:pass@host:5432/db"
"""

from __future__ import annotations

import sys
from datetime import datetime, timezone
from pathlib import Path

import psycopg

MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "migrations_pg"


def apply_migrations(dsn: str) -> list[int]:
    """Apply all pending migrations to the database at ``dsn``.

    Returns the list of migration versions that were applied now
    (empty when the database is already up to date).
    """
    applied_now: list[int] = []
    with psycopg.connect(dsn, autocommit=False) as connection:
        connection.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations ("
            "  version INTEGER PRIMARY KEY,"
            "  applied_at TEXT NOT NULL"
            ")"
        )
        applied = {
            row[0]
            for row in connection.execute(
                "SELECT version FROM schema_migrations"
            ).fetchall()
        }

        for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
            version = int(path.name.split("_", 1)[0])
            if version in applied:
                continue
            connection.execute(path.read_text(encoding="utf-8"))
            connection.execute(
                "INSERT INTO schema_migrations (version, applied_at)"
                " VALUES (%s, %s)",
                (version, datetime.now(timezone.utc).isoformat()),
            )
            applied_now.append(version)
        connection.commit()
    return applied_now


def current_version(dsn: str) -> int:
    """Return the latest applied migration version (0 for a fresh DB)."""
    try:
        with psycopg.connect(dsn) as connection:
            row = connection.execute(
                "SELECT COALESCE(MAX(version), 0) FROM schema_migrations"
            ).fetchone()
            return int(row[0])
    except (psycopg.errors.UndefinedTable, psycopg.OperationalError):
        # schema_migrations does not exist yet (or DB unreachable):
        # nothing was applied.
        return 0


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print("Usage: python -m repositories.migrations_pg <postgresql-dsn>")
        raise SystemExit(2)
    applied_versions = apply_migrations(sys.argv[1])
    if applied_versions:
        print(f"Applied migrations: {', '.join(map(str, applied_versions))}")
    else:
        print("Database is already up to date.")
