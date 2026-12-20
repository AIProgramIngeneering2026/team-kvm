"""Tests for the PostgreSQL Job repository and the SQLite->PG transfer (P7, 7.4).

These tests need a reachable PostgreSQL database. Point PG_TEST_DSN at
it, e.g.:

    PG_TEST_DSN=postgresql://app:postgres@localhost:5432/docflow_test

Without PG_TEST_DSN the whole module is skipped (local runs and CI
without the service stay green). In CI the workflow provides a
PostgreSQL service container.
"""

from __future__ import annotations

import os
import sqlite3
from datetime import datetime, timezone

import pytest

from core.job import Job, JobStatus
from repositories.contracts import (
    ConcurrentJobUpdateError,
    IdempotencyConflictError,
)
from repositories.migrations import apply_migrations as apply_sqlite_migrations
from repositories.migrations_pg import apply_migrations
from repositories.pg_transfer import transfer
from repositories.postgres_job_repository import PostgresJobRepository
from repositories.sqlite_job_repository import SQLiteJobRepository

PG_TEST_DSN = os.getenv("PG_TEST_DSN")

pytestmark = pytest.mark.skipif(
    not PG_TEST_DSN, reason="PG_TEST_DSN is not set (no PostgreSQL available)"
)


@pytest.fixture
def repo():
    apply_migrations(PG_TEST_DSN)
    repository = PostgresJobRepository(PG_TEST_DSN)
    with repository._lock:
        repository._conn.execute(
            "TRUNCATE jobs, idempotency_keys, job_status_history"
            " RESTART IDENTITY CASCADE"
        )
        repository._conn.commit()
    yield repository
    repository.close()


def create_job(operation: str = "extract_text") -> Job:
    return Job(
        operation=operation,
        document_ref="documents/test.txt",
        filename="test.txt",
        media_type="text/plain",
    )


def test_create_or_get_creates_and_restores_job(repo):
    job = create_job()

    outcome = repo.create_or_get(
        client_id="client-1", job=job, idempotency_key="key-1", request_hash="hash-1"
    )

    assert outcome.replayed is False
    restored = repo.get(client_id="client-1", job_id=job.id)
    assert restored is not None
    assert restored.id == job.id
    assert restored.status == JobStatus.CREATED
    assert restored.operation == "extract_text"
    assert restored.document_ref == "documents/test.txt"
    assert restored.created_at == job.created_at


def test_create_or_get_replays_same_key_and_hash(repo):
    first = create_job()

    repo.create_or_get(
        client_id="client-1", job=first, idempotency_key="key-1", request_hash="hash-1"
    )
    outcome = repo.create_or_get(
        client_id="client-1", job=create_job(), idempotency_key="key-1",
        request_hash="hash-1",
    )

    assert outcome.replayed is True
    assert outcome.job.id == first.id


def test_create_or_get_rejects_same_key_with_other_hash(repo):
    repo.create_or_get(
        client_id="client-1", job=create_job(), idempotency_key="key-1",
        request_hash="hash-1",
    )

    with pytest.raises(IdempotencyConflictError):
        repo.create_or_get(
            client_id="client-1", job=create_job(), idempotency_key="key-1",
            request_hash="hash-2",
        )


def test_get_hides_jobs_of_other_clients(repo):
    job = create_job()
    repo.create_or_get(
        client_id="client-1", job=job, idempotency_key=None, request_hash="hash-1"
    )

    assert repo.get(client_id="client-2", job_id=job.id) is None


def test_save_transition_stores_result_and_history(repo):
    job = create_job()
    repo.create_or_get(
        client_id="client-1", job=job, idempotency_key=None, request_hash="hash-1"
    )

    job.start()
    repo.save_transition(job=job, expected_status=JobStatus.CREATED)
    job.complete({"text": "Hello"})
    repo.save_transition(job=job, expected_status=JobStatus.RUNNING)

    restored = repo.get(client_id="client-1", job_id=job.id)
    assert restored.status == JobStatus.DONE
    assert restored.result == {"text": "Hello"}
    assert restored.history == (JobStatus.CREATED, JobStatus.RUNNING, JobStatus.DONE)


def test_save_transition_detects_concurrent_update(repo):
    job = create_job()
    repo.create_or_get(
        client_id="client-1", job=job, idempotency_key=None, request_hash="hash-1"
    )

    job.start()
    with pytest.raises(ConcurrentJobUpdateError):
        # Stored status is still `created`; pretending it was `running`.
        repo.save_transition(job=job, expected_status=JobStatus.RUNNING)

    restored = repo.get(client_id="client-1", job_id=job.id)
    assert restored.status == JobStatus.CREATED


def test_list_jobs_filters_and_orders_newest_first(repo):
    older = create_job(operation="extract_text")
    newer = create_job(operation="text_statistics")
    repo.create_or_get(
        client_id="client-1", job=older, idempotency_key=None, request_hash="h1"
    )
    repo.create_or_get(
        client_id="client-1", job=newer, idempotency_key=None, request_hash="h2"
    )
    repo.create_or_get(
        client_id="client-2", job=create_job(), idempotency_key=None, request_hash="h3"
    )

    page = repo.list_jobs(client_id="client-1")
    assert page.total == 2
    assert [j.id for j in page.items] == [newer.id, older.id]

    page = repo.list_jobs(client_id="client-1", operation="extract_text")
    assert page.total == 1
    assert page.items[0].id == older.id


def test_list_unfinished_returns_created_and_running(repo):
    created = create_job()
    running = create_job()
    done = create_job()
    for job in (created, running, done):
        repo.create_or_get(
            client_id="client-1", job=job, idempotency_key=None,
            request_hash=f"h-{job.id}",
        )
    running.start()
    repo.save_transition(job=running, expected_status=JobStatus.CREATED)
    done.start()
    repo.save_transition(job=done, expected_status=JobStatus.CREATED)
    done.complete({"text": "ok"})
    repo.save_transition(job=done, expected_status=JobStatus.RUNNING)

    unfinished = repo.list_unfinished()

    assert {j.id for j in unfinished} == {created.id, running.id}


def test_ping_answers_when_database_is_available(repo):
    assert repo.ping() is None


# ---------------------------------------------------------------------------
# SQLite -> PostgreSQL transfer
# ---------------------------------------------------------------------------


def test_transfer_preserves_job_data(tmp_path, repo):
    sqlite_path = tmp_path / "legacy.sqlite3"
    apply_sqlite_migrations(sqlite_path)
    with SQLiteJobRepository(sqlite_path) as legacy:
        job = create_job()
        legacy.create_or_get(
            client_id="client-1", job=job, idempotency_key="key-1",
            request_hash="hash-1",
        )
        job.start()
        legacy.save_transition(job=job, expected_status=JobStatus.CREATED)
        job.complete({"text": "Hello", "page_count": 1, "format": "txt"})
        legacy.save_transition(job=job, expected_status=JobStatus.RUNNING)

    summary = transfer(str(sqlite_path), PG_TEST_DSN)

    assert summary == {"jobs": 1, "idempotency_keys": 1, "job_status_history": 3}

    restored = repo.get(client_id="client-1", job_id=job.id)
    assert restored is not None
    assert restored.id == job.id
    assert restored.status == JobStatus.DONE
    assert restored.result == {"text": "Hello", "page_count": 1, "format": "txt"}
    assert restored.created_at == job.created_at
    assert restored.history == (JobStatus.CREATED, JobStatus.RUNNING, JobStatus.DONE)

    # Re-running the transfer is a no-op (idempotent).
    second = transfer(str(sqlite_path), PG_TEST_DSN)
    assert second == {"jobs": 0, "idempotency_keys": 0, "job_status_history": 0}
