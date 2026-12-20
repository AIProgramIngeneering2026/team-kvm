"""PostgreSQL implementation of the JobRepositoryPort contract (P7, 7.4).

Mirrors repositories/sqlite_job_repository.py behaviour on a server
database. See repositories/contracts.py for the interface and
docs/p4-contracts.md for the agreed behaviour (idempotency, atomic
transitions, optimistic concurrency, recovery).

Properties:
- Every write runs in one transaction: a Job and its idempotency key
  are inserted atomically; a status transition is stored together with
  the result/error and history.
- Optimistic concurrency: ``save_transition`` applies only when the
  stored status still equals ``expected_status``; otherwise
  ConcurrentJobUpdateError is raised and nothing is written.
- Idempotency-key races are resolved with
  ``INSERT ... ON CONFLICT (client_id, key) DO NOTHING``: the loser
  rolls back its half-written Job and replays the winner.

The schema is created by migrations (repositories/migrations_pg.py
reading migrations_pg/*.sql), never at runtime.
"""

from __future__ import annotations

import json
import threading
from datetime import datetime, timezone

import psycopg
from psycopg.rows import dict_row

from core.job import Job, JobStatus
from repositories.contracts import (
    ConcurrentJobUpdateError,
    CreateStoredJobOutcome,
    IdempotencyConflictError,
    StoredJobPage,
)


class PostgresJobRepository:
    """Stores Jobs and idempotency keys in a PostgreSQL database."""

    def __init__(self, dsn: str):
        self._dsn = dsn
        self._lock = threading.RLock()
        self._conn = psycopg.connect(
            self._dsn, autocommit=False, row_factory=dict_row
        )

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def __enter__(self) -> "PostgresJobRepository":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def ping(self) -> None:
        """Check database availability (used by health checks, P7 7.3).

        Returns None when the database answers, raises otherwise.
        """
        self._conn.execute("SELECT 1")

    # ------------------------------------------------------------------
    # JobRepositoryPort
    # ------------------------------------------------------------------

    def create_or_get(
        self,
        *,
        client_id: str,
        job: Job,
        idempotency_key: str | None,
        request_hash: str,
    ) -> CreateStoredJobOutcome:
        with self._lock:
            if idempotency_key is not None:
                existing = self._find_key(client_id, idempotency_key)
                if existing is not None:
                    return self._replay(client_id, existing, request_hash)
            try:
                self._insert_job(client_id, job)
                if idempotency_key is not None:
                    cursor = self._conn.execute(
                        "INSERT INTO idempotency_keys"
                        " (client_id, key, request_hash, job_id, created_at)"
                        " VALUES (%s, %s, %s, %s, %s)"
                        " ON CONFLICT (client_id, key) DO NOTHING",
                        (
                            client_id,
                            idempotency_key,
                            request_hash,
                            job.id,
                            _now_iso(),
                        ),
                    )
                    if cursor.rowcount == 0:
                        # Lost a race against another writer using the
                        # same key: roll back the half-written Job and
                        # re-read the winner.
                        self._conn.rollback()
                        existing = self._find_key(client_id, idempotency_key)
                        if existing is None:  # pragma: no cover
                            raise ConcurrentJobUpdateError(job.id)
                        return self._replay(client_id, existing, request_hash)
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
            return CreateStoredJobOutcome(job=job, replayed=False)

    def get(self, *, client_id: str, job_id: str) -> Job | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM jobs WHERE id = %s AND client_id = %s",
                (job_id, client_id),
            ).fetchone()
            if row is None:
                return None
            return self._row_to_job(row)

    def list_jobs(
        self,
        *,
        client_id: str,
        status: JobStatus | None = None,
        operation: str | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> StoredJobPage:
        where = ["client_id = %s"]
        params: list[object] = [client_id]
        if status is not None:
            where.append("status = %s")
            params.append(JobStatus(status).value)
        if operation is not None:
            where.append("operation = %s")
            params.append(operation)
        condition = " AND ".join(where)

        with self._lock:
            total = self._conn.execute(
                f"SELECT COUNT(*) AS c FROM jobs WHERE {condition}", params
            ).fetchone()["c"]
            rows = self._conn.execute(
                f"SELECT * FROM jobs WHERE {condition}"
                " ORDER BY created_at DESC, seq DESC LIMIT %s OFFSET %s",
                (*params, limit, offset),
            ).fetchall()
            return StoredJobPage(
                items=tuple(self._row_to_job(row) for row in rows),
                total=total,
            )

    def save_transition(self, *, job: Job, expected_status: JobStatus) -> None:
        with self._lock:
            try:
                cursor = self._conn.execute(
                    "UPDATE jobs SET status = %s, result = %s, error = %s,"
                    " updated_at = %s WHERE id = %s AND status = %s",
                    (
                        job.status.value,
                        _dump_json(job.result),
                        _dump_json(job.error),
                        _iso(job.updated_at),
                        job.id,
                        JobStatus(expected_status).value,
                    ),
                )
                if cursor.rowcount == 0:
                    raise ConcurrentJobUpdateError(job.id)
                self._conn.execute(
                    "DELETE FROM job_status_history WHERE job_id = %s", (job.id,)
                )
                with self._conn.cursor() as history_cursor:
                    history_cursor.executemany(
                        "INSERT INTO job_status_history"
                        " (job_id, seq, status, changed_at)"
                        " VALUES (%s, %s, %s, %s)",
                        [
                            (job.id, seq, status.value, _iso(job.updated_at))
                            for seq, status in enumerate(job.history, start=1)
                        ],
                    )
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

    def list_unfinished(self) -> tuple[Job, ...]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM jobs WHERE status IN ('created', 'running')"
                " ORDER BY created_at ASC, seq ASC"
            ).fetchall()
            return tuple(self._row_to_job(row) for row in rows)

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _find_key(self, client_id: str, key: str) -> dict | None:
        return self._conn.execute(
            "SELECT request_hash, job_id FROM idempotency_keys"
            " WHERE client_id = %s AND key = %s",
            (client_id, key),
        ).fetchone()

    def _replay(
        self, client_id: str, key_row: dict, request_hash: str
    ) -> CreateStoredJobOutcome:
        if key_row["request_hash"] != request_hash:
            raise IdempotencyConflictError()
        job = self.get(client_id=client_id, job_id=key_row["job_id"])
        if job is None:  # pragma: no cover - key always references its Job
            raise ConcurrentJobUpdateError(key_row["job_id"])
        return CreateStoredJobOutcome(job=job, replayed=True)

    def _insert_job(self, client_id: str, job: Job) -> None:
        self._conn.execute(
            "INSERT INTO jobs"
            " (id, client_id, operation, filename, media_type, document_ref,"
            "  options, status, result, error, created_at, updated_at)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (
                job.id,
                client_id,
                job.operation,
                job.filename,
                job.media_type,
                job.document_ref,
                _dump_json(job.options) or "{}",
                job.status.value,
                _dump_json(job.result),
                _dump_json(job.error),
                _iso(job.created_at),
                _iso(job.updated_at),
            ),
        )
        with self._conn.cursor() as history_cursor:
            history_cursor.executemany(
                "INSERT INTO job_status_history (job_id, seq, status, changed_at)"
                " VALUES (%s, %s, %s, %s)",
                [
                    (job.id, seq, status.value, _iso(job.updated_at))
                    for seq, status in enumerate(job.history, start=1)
                ],
            )

    def _row_to_job(self, row: dict) -> Job:
        history_rows = self._conn.execute(
            "SELECT status FROM job_status_history WHERE job_id = %s ORDER BY seq",
            (row["id"],),
        ).fetchall()
        return Job.restore(
            id=row["id"],
            operation=row["operation"],
            document_ref=row["document_ref"],
            filename=row["filename"],
            media_type=row["media_type"],
            options=_load_json(row["options"]) or {},
            status=JobStatus(row["status"]),
            result=_load_json(row["result"]),
            error=_load_json(row["error"]),
            created_at=datetime.fromisoformat(row["created_at"]),
            updated_at=datetime.fromisoformat(row["updated_at"]),
            history=[JobStatus(h["status"]) for h in history_rows] or None,
        )


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _iso(value: datetime) -> str:
    return value.isoformat()


def _dump_json(value: object) -> str | None:
    if value is None:
        return None
    to_dict = getattr(value, "to_dict", None)
    if callable(to_dict):  # e.g. ToolError from core.tools.contract
        value = to_dict()
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _load_json(raw: str | None) -> object | None:
    if raw is None:
        return None
    return json.loads(raw)
