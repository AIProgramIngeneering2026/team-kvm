"""Tests for the SQLite Job repository and migrations.

Covers the P4 requirements: persistence across restarts, idempotency
keys stored in the database, atomic status+result transitions and
protection against concurrent/stale writers (see repositories/contracts.py
and docs/p4-contracts.md).
"""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from core.job import Job, JobStatus
from repositories.contracts import (
    ConcurrentJobUpdateError,
    IdempotencyConflictError,
)
from repositories.migrations import apply_migrations, current_version
from repositories.sqlite_job_repository import SQLiteJobRepository

CLIENT = "client-a"
OTHER_CLIENT = "client-b"


def create_job(operation="extract_text") -> Job:
    return Job(
        operation=operation,
        document_ref="documents/test.txt",
        filename="test.txt",
        media_type="text/plain",
    )


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "jobs.sqlite3"
    apply_migrations(path)
    return path


@pytest.fixture
def repo(db_path):
    repository = SQLiteJobRepository(db_path)
    yield repository
    repository.close()


def store(repo, job, client_id=CLIENT, key=None, request_hash="hash-1"):
    return repo.create_or_get(
        client_id=client_id,
        job=job,
        idempotency_key=key,
        request_hash=request_hash,
    )


# ---------------------------------------------------------------------
# Migrations
# ---------------------------------------------------------------------

def test_migrations_apply_to_empty_database(tmp_path):
    path = tmp_path / "fresh.sqlite3"

    applied = apply_migrations(path)

    assert applied == [1, 2]
    assert current_version(path) == 2

    repo = SQLiteJobRepository(path)
    try:
        tables = {
            row[0]
            for row in repo._conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
    finally:
        repo.close()
    assert {"jobs", "idempotency_keys", "job_status_history", "advice",
            "schema_migrations"} <= tables


def test_migrations_are_idempotent(tmp_path):
    path = tmp_path / "fresh.sqlite3"
    apply_migrations(path)

    assert apply_migrations(path) == []
    assert current_version(path) == 2


# ---------------------------------------------------------------------
# create_or_get / idempotency
# ---------------------------------------------------------------------

def test_create_and_get_roundtrip(repo):
    job = create_job()

    outcome = store(repo, job, key="key-1")

    assert outcome.replayed is False
    stored = repo.get(client_id=CLIENT, job_id=job.id)
    assert stored is not None
    assert stored.id == job.id
    assert stored.status == JobStatus.CREATED
    assert stored.operation == "extract_text"
    assert stored.filename == "test.txt"
    assert stored.created_at == job.created_at
    assert stored.updated_at == job.updated_at


def test_replay_same_key_and_content_returns_existing_job(repo):
    first = create_job()
    store(repo, first, key="key-1")

    outcome = store(repo, create_job(), key="key-1")

    assert outcome.replayed is True
    assert outcome.job.id == first.id
    assert repo.list_jobs(client_id=CLIENT).total == 1


def test_replay_returns_failed_job(repo):
    job = create_job()
    store(repo, job, key="key-1")
    job.start()
    repo.save_transition(job=job, expected_status=JobStatus.CREATED)
    job.fail({"code": "DOCUMENT_CORRUPTED", "message": "bad pdf", "details": []})
    repo.save_transition(job=job, expected_status=JobStatus.RUNNING)

    outcome = store(repo, create_job(), key="key-1")

    assert outcome.replayed is True
    assert outcome.job.id == job.id
    assert outcome.job.status == JobStatus.FAILED
    assert outcome.job.error["code"] == "DOCUMENT_CORRUPTED"


def test_same_key_with_different_content_conflicts(repo):
    store(repo, create_job(), key="key-1", request_hash="hash-1")

    with pytest.raises(IdempotencyConflictError):
        store(repo, create_job(), key="key-1", request_hash="hash-2")

    assert repo.list_jobs(client_id=CLIENT).total == 1


def test_without_key_every_request_creates_job(repo):
    store(repo, create_job())
    store(repo, create_job())

    assert repo.list_jobs(client_id=CLIENT).total == 2


def test_same_key_for_different_clients_is_independent(repo):
    first = create_job()
    second = create_job()
    store(repo, first, client_id=CLIENT, key="key-1")
    store(repo, second, client_id=OTHER_CLIENT, key="key-1")

    assert repo.get(client_id=CLIENT, job_id=first.id) is not None
    assert repo.get(client_id=OTHER_CLIENT, job_id=second.id) is not None
    assert repo.list_jobs(client_id=CLIENT).total == 1
    assert repo.list_jobs(client_id=OTHER_CLIENT).total == 1


def test_concurrent_same_key_creates_single_job(repo):
    barrier = Barrier(4)

    def attempt():
        barrier.wait(timeout=5)
        return store(repo, create_job(), key="key-1")

    with ThreadPoolExecutor(max_workers=4) as executor:
        outcomes = [future.result(timeout=5) for future in
                    [executor.submit(attempt) for _ in range(4)]]

    created = [outcome for outcome in outcomes if not outcome.replayed]
    replayed = [outcome for outcome in outcomes if outcome.replayed]
    assert len(created) == 1
    assert len(replayed) == 3
    assert all(outcome.job.id == created[0].job.id for outcome in replayed)
    assert repo.list_jobs(client_id=CLIENT).total == 1


# ---------------------------------------------------------------------
# get / list_jobs
# ---------------------------------------------------------------------

def test_get_hides_jobs_of_other_clients(repo):
    job = create_job()
    store(repo, job)

    assert repo.get(client_id=OTHER_CLIENT, job_id=job.id) is None
    assert repo.get(client_id=CLIENT, job_id="missing") is None


def test_list_jobs_orders_newest_first_with_pagination(repo):
    jobs = [create_job() for _ in range(3)]
    for job in jobs:
        store(repo, job)

    page = repo.list_jobs(client_id=CLIENT, limit=2, offset=0)
    assert page.total == 3
    assert [job.id for job in page.items] == [jobs[2].id, jobs[1].id]

    page = repo.list_jobs(client_id=CLIENT, limit=2, offset=2)
    assert page.total == 3
    assert [job.id for job in page.items] == [jobs[0].id]


def test_list_jobs_filters_by_status_and_operation(repo):
    extract = create_job(operation="extract_text")
    stats = create_job(operation="text_statistics")
    store(repo, extract)
    store(repo, stats)
    extract.start()
    repo.save_transition(job=extract, expected_status=JobStatus.CREATED)

    running = repo.list_jobs(client_id=CLIENT, status=JobStatus.RUNNING)
    assert [job.id for job in running.items] == [extract.id]
    assert running.total == 1

    by_operation = repo.list_jobs(client_id=CLIENT, operation="text_statistics")
    assert [job.id for job in by_operation.items] == [stats.id]

    assert repo.list_jobs(client_id=OTHER_CLIENT).total == 0


# ---------------------------------------------------------------------
# save_transition / atomicity
# ---------------------------------------------------------------------

def test_save_transition_persists_status_result_and_history(repo):
    job = create_job()
    store(repo, job)

    job.start()
    repo.save_transition(job=job, expected_status=JobStatus.CREATED)
    job.complete({"text": "Hello", "page_count": 1, "format": "txt"})
    repo.save_transition(job=job, expected_status=JobStatus.RUNNING)

    stored = repo.get(client_id=CLIENT, job_id=job.id)
    assert stored.status == JobStatus.DONE
    assert stored.result == {"text": "Hello", "page_count": 1, "format": "txt"}
    assert stored.history == (JobStatus.CREATED, JobStatus.RUNNING, JobStatus.DONE)
    assert stored.updated_at == job.updated_at


def test_save_transition_rejects_stale_expected_status(repo):
    job = create_job()
    store(repo, job)
    job.start()
    repo.save_transition(job=job, expected_status=JobStatus.CREATED)

    stale_copy = repo.get(client_id=CLIENT, job_id=job.id)
    assert stale_copy.status == JobStatus.RUNNING
    stale_copy.complete({"text": "stale"})

    with pytest.raises(ConcurrentJobUpdateError):
        repo.save_transition(job=stale_copy, expected_status=JobStatus.CREATED)

    stored = repo.get(client_id=CLIENT, job_id=job.id)
    assert stored.status == JobStatus.RUNNING
    assert stored.result is None


def test_concurrent_update_error_writes_nothing(repo):
    job = create_job()
    store(repo, job)
    job.start()
    repo.save_transition(job=job, expected_status=JobStatus.CREATED)
    job.complete({"text": "real result"})
    repo.save_transition(job=job, expected_status=JobStatus.RUNNING)

    late_copy = repo.get(client_id=CLIENT, job_id=job.id)
    # An outdated worker tries to overwrite the finished Job.
    with pytest.raises(ConcurrentJobUpdateError):
        repo.save_transition(job=late_copy, expected_status=JobStatus.RUNNING)

    stored = repo.get(client_id=CLIENT, job_id=job.id)
    assert stored.status == JobStatus.DONE
    assert stored.result == {"text": "real result"}
    assert stored.history == (JobStatus.CREATED, JobStatus.RUNNING, JobStatus.DONE)


# ---------------------------------------------------------------------
# Restart / recovery
# ---------------------------------------------------------------------

def test_jobs_survive_restart(db_path, repo):
    job = create_job()
    store(repo, job, key="key-1")
    job.start()
    repo.save_transition(job=job, expected_status=JobStatus.CREATED)
    job.complete({"text": "persistent"})
    repo.save_transition(job=job, expected_status=JobStatus.RUNNING)
    repo.close()

    reopened = SQLiteJobRepository(db_path)
    try:
        stored = reopened.get(client_id=CLIENT, job_id=job.id)
        assert stored.status == JobStatus.DONE
        assert stored.result == {"text": "persistent"}

        replay = store(reopened, create_job(), key="key-1")
        assert replay.replayed is True
        assert replay.job.id == job.id
    finally:
        reopened.close()


def test_list_unfinished_returns_created_and_running_only(repo):
    created = create_job()
    running = create_job()
    done = create_job()
    store(repo, created)
    store(repo, running)
    store(repo, done)
    running.start()
    repo.save_transition(job=running, expected_status=JobStatus.CREATED)
    done.start()
    repo.save_transition(job=done, expected_status=JobStatus.CREATED)
    done.complete({"text": "ok"})
    repo.save_transition(job=done, expected_status=JobStatus.RUNNING)

    unfinished = repo.list_unfinished()

    assert {job.id for job in unfinished} == {created.id, running.id}


def test_recovery_after_restart_marks_running_failed(repo, db_path):
    job = create_job()
    store(repo, job)
    job.start()
    repo.save_transition(job=job, expected_status=JobStatus.CREATED)
    repo.close()

    reopened = SQLiteJobRepository(db_path)
    try:
        unfinished = reopened.list_unfinished()
        assert [j.id for j in unfinished] == [job.id]

        recovered = unfinished[0]
        recovered.recover_after_restart()
        reopened.save_transition(job=recovered, expected_status=JobStatus.RUNNING)

        stored = reopened.get(client_id=CLIENT, job_id=job.id)
        assert stored.status == JobStatus.FAILED
        assert stored.error["code"] == "WORKER_INTERRUPTED"
        assert reopened.list_unfinished() == ()
    finally:
        reopened.close()
