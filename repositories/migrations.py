"""Database migrations for the document-processing service.

Migrations are numbered SQL files in the top-level ``migrations/``
directory. Applied versions are tracked in the ``schema_migrations``
table, so running the migrator twice is a no-op.

Migrations are applied explicitly — the application never creates
tables at startup:

    python -m repositories.migrations path/to/database.sqlite3
"""

from __future__ import annotations

import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "migrations"


def apply_migrations(db_path: str | Path) -> list[int]:
    """Apply all pending migrations to the database at ``db_path``.

    Returns the list of migration versions that were applied now
    (empty when the database is already up to date).
    """
    connection = sqlite3.connect(str(db_path))
    try:
        connection.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations ("
            "  version INTEGER PRIMARY KEY,"
            "  applied_at TEXT NOT NULL"
            ")"
        )
        applied = {
            row[0]
            for row in connection.execute("SELECT version FROM schema_migrations")
        }

        applied_now: list[int] = []
        for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
            version = int(path.name.split("_", 1)[0])
            if version in applied:
                continue
            connection.executescript(path.read_text(encoding="utf-8"))
            connection.execute(
                "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
                (version, datetime.now(timezone.utc).isoformat()),
            )
            connection.commit()
            applied_now.append(version)
        return applied_now
    finally:
        connection.close()


def current_version(db_path: str | Path) -> int:
    """Return the latest applied migration version (0 for a fresh DB)."""
    connection = sqlite3.connect(str(db_path))
    try:
        row = connection.execute(
            "SELECT COALESCE(MAX(version), 0) FROM schema_migrations"
        ).fetchone()
        return int(row[0])
    except sqlite3.OperationalError:
        # schema_migrations does not exist yet — nothing was applied.
        return 0
    finally:
        connection.close()


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print("Usage: python -m repositories.migrations <database.sqlite3>")
        raise SystemExit(2)
    applied_versions = apply_migrations(sys.argv[1])
    if applied_versions:
        print(f"Applied migrations: {', '.join(map(str, applied_versions))}")
    else:
        print("Database is already up to date.")
