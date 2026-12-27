"""Tests for the SQLite advice repository and its migration (P8, 8.4/8.5).

Covers the contract requirements: one advice per Job, atomic
create-or-replay, final first decision with idempotent retry,
ownership filtering through the Job, persistence across restarts
and single-winner behaviour under concurrency.
"""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from core.advice import AdviceAction, DecisionChoice, Evidence, Proposal
from core.job import Job, JobStatus
from repositories.migrations import MIGRATIONS_DIR, apply_migrations, current_version
from repositories.sqlite_advice_repository import SQLiteAdviceRepository
from repositories.sqlite_job_repository import SQLiteJobRepository
from services.contracts import ServiceError

CLIENT = "client-a"
OTHER_CLIENT = "client-b"

PROPOSAL = Proposal(
    AdviceAction.CHECK_PROVIDER,
    "Проверьте доступность сервиса определения языка.",
    (Evidence("error_code", "EXTERNAL_TIMEOUT"),),
    0.9,
)


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "app.sqlite3"
    apply_migrations(path)
    return path


@pytest.fixture
def jobs(db_path):
    repository = SQLiteJobRepository(db_path)
    yield repository
    repository.close()


@pytest.fixture
def repo(db_path):
    repository = SQLiteAdviceRepository(db_path)
    yield repository
    repository.close()


def store_finished_job(jobs, *, client_id=CLIENT, result=None, error=None) -> Job:
    """Store a completed detect_language Job through the job repository."""
    job = Job(
        operation="detect_language",
        document_ref="documents/demo.txt",
        filename="demo.txt",
        media_type="text/plain",
    )
    jobs.create_or_get(
        client_id=client_id, job=job, idempotency_key=None, request_hash="h",
    )
    job.start()
    jobs.save_transition(job=job, expected_status=JobStatus.CREATED)
    if error is not None:
        job.fail(error)
    else:
        job.complete(result if result is not None
                     else {"language": "fr", "confidence": 90.0})
    jobs.save_transition(job=job, expected_status=JobStatus.RUNNING)
    return job


def create_advice(repo, job, client_id=CLIENT, proposal=PROPOSAL):
    return repo.create_or_get(client_id=client_id, job_id=job.id, proposal=proposal)


# ---------------------------------------------------------------------
# Migration (8.4)
# ---------------------------------------------------------------------

def test_migration_preserves_existing_job_from_previous_version(tmp_path):
    import sqlite3

    # Simulate a database of the previous version: schema 0001 only.
    path = tmp_path / "old.sqlite3"
    connection = sqlite3.connect(path)
    connection.executescript(
        (MIGRATIONS_DIR / "0001_init.sql").read_text(encoding="utf-8")
    )
    connection.execute(
        "CREATE TABLE schema_migrations"
        " (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)"
    )
    connection.execute(
        "INSERT INTO schema_migrations VALUES (1, '2026-12-01T00:00:00+00:00')"
    )
    connection.commit()
    connection.close()

    # The old client stores a finished Job.
    jobs = SQLiteJobRepository(path)
    job = store_finished_job(jobs, result={"language": "fr", "confidence": 90.0})

    # Migration to the new version.
    assert apply_migrations(path) == [2]
    assert current_version(path) == 2

    # The old client still reads the previous result; no advice yet.
    preserved = jobs.get(client_id=CLIENT, job_id=job.id)
    assert preserved.status is JobStatus.DONE
    assert preserved.result == {"language": "fr", "confidence": 90.0}
    with SQLiteAdviceRepository(path) as repo:
        assert repo.get_by_job(client_id=CLIENT, job_id=job.id) is None
    jobs.close()


# ---------------------------------------------------------------------
# create_or_get / reads (8.4)
# ---------------------------------------------------------------------

def test_create_and_read_round_trip(repo, jobs):
    job = store_finished_job(jobs, error={"code": "EXTERNAL_TIMEOUT"})

    outcome = create_advice(repo, job)

    assert outcome.replayed is False
    advice = outcome.advice
    assert advice.status == "pending"
    assert advice.job_id == job.id
    assert advice.proposal == PROPOSAL
    assert advice.created_at.tzinfo is not None
    assert repo.get_by_job(client_id=CLIENT, job_id=job.id) == advice
    assert repo.get_by_id(client_id=CLIENT, advice_id=advice.advice_id) == advice


def test_second_create_returns_winner_replayed(repo, jobs):
    job = store_finished_job(jobs, error={"code": "EXTERNAL_TIMEOUT"})
    first = create_advice(repo, job)

    second = create_advice(repo, job, proposal=PROPOSAL)

    assert second.replayed is True
    assert second.advice == first.advice  # same ID, time and content
    # Exactly one advice row exists.
    rows = repo._conn.execute("SELECT COUNT(*) FROM advice").fetchone()
    assert rows[0] == 1


def test_create_requires_owned_job(repo, jobs):
    job = store_finished_job(jobs)

    with pytest.raises(ServiceError) as caught:
        create_advice(repo, job, client_id=OTHER_CLIENT)
    assert caught.value.code == "JOB_NOT_FOUND"

    with pytest.raises(ServiceError) as caught:
        repo.create_or_get(client_id=CLIENT, job_id="missing", proposal=PROPOSAL)
    assert caught.value.code == "JOB_NOT_FOUND"

    # The owner can still create the advice afterwards.
    outcome = create_advice(repo, job)
    assert outcome.replayed is False


def test_get_methods_hide_foreign_records(repo, jobs):
    job = store_finished_job(jobs, error={"code": "X"})
    advice = create_advice(repo, job).advice

    assert repo.get_by_job(client_id=OTHER_CLIENT, job_id=job.id) is None
    assert repo.get_by_id(client_id=OTHER_CLIENT, advice_id=advice.advice_id) is None


# ---------------------------------------------------------------------
# save_decision (8.4)
# ---------------------------------------------------------------------

def test_first_decision_is_final_and_stripped(repo, jobs):
    job = store_finished_job(jobs, error={"code": "X"})
    advice = create_advice(repo, job).advice

    saved = repo.save_decision(
        client_id=CLIENT, advice_id=advice.advice_id,
        decision=DecisionChoice.ACCEPTED, comment="  Сверю с журналом.  ",
    )

    assert saved.status == "accepted"
    assert saved.decision.comment == "Сверю с журналом."
    assert saved.decision.decided_at.tzinfo is not None
    assert repo.get_by_id(client_id=CLIENT, advice_id=advice.advice_id) == saved


def test_identical_retry_returns_original_without_time_update(repo, jobs):
    job = store_finished_job(jobs, error={"code": "X"})
    advice = create_advice(repo, job).advice
    first = repo.save_decision(
        client_id=CLIENT, advice_id=advice.advice_id,
        decision=DecisionChoice.ACCEPTED, comment="Принято.",
    )

    retry = repo.save_decision(
        client_id=CLIENT, advice_id=advice.advice_id,
        decision=DecisionChoice.ACCEPTED, comment="Принято.",
    )

    assert retry == first
    assert retry.decision.decided_at == first.decision.decided_at


@pytest.mark.parametrize(
    "decision, comment",
    [
        (DecisionChoice.REJECTED, "Принято."),   # another choice
        (DecisionChoice.ACCEPTED, "Другое."),    # another comment
    ],
)
def test_conflicting_decision_raises_and_keeps_first(repo, jobs, decision, comment):
    job = store_finished_job(jobs, error={"code": "X"})
    advice = create_advice(repo, job).advice
    first = repo.save_decision(
        client_id=CLIENT, advice_id=advice.advice_id,
        decision=DecisionChoice.ACCEPTED, comment="Принято.",
    )

    with pytest.raises(ServiceError) as caught:
        repo.save_decision(
            client_id=CLIENT, advice_id=advice.advice_id,
            decision=decision, comment=comment,
        )

    assert caught.value.code == "ADVICE_DECISION_CONFLICT"
    assert repo.get_by_id(client_id=CLIENT, advice_id=advice.advice_id) == first


def test_decision_requires_existing_accessible_advice(repo, jobs):
    with pytest.raises(ServiceError) as caught:
        repo.save_decision(
            client_id=CLIENT, advice_id="missing",
            decision=DecisionChoice.ACCEPTED, comment="ok",
        )
    assert caught.value.code == "ADVICE_NOT_FOUND"

    job = store_finished_job(jobs, error={"code": "X"})
    advice = create_advice(repo, job).advice
    with pytest.raises(ServiceError) as caught:
        repo.save_decision(
            client_id=OTHER_CLIENT, advice_id=advice.advice_id,
            decision=DecisionChoice.ACCEPTED, comment="ok",
        )
    assert caught.value.code == "ADVICE_NOT_FOUND"


# ---------------------------------------------------------------------
# Persistence and Job integrity (8.4/8.5)
# ---------------------------------------------------------------------

def test_persistence_across_restart(db_path, jobs):
    job = store_finished_job(jobs, error={"code": "X"})
    with SQLiteAdviceRepository(db_path) as repo:
        advice = create_advice(repo, job).advice
        repo.save_decision(
            client_id=CLIENT, advice_id=advice.advice_id,
            decision=DecisionChoice.REJECTED, comment="Не актуально.",
        )

    # "Restart": a fresh repository instance over the same file.
    with SQLiteAdviceRepository(db_path) as repo:
        restored = repo.get_by_job(client_id=CLIENT, job_id=job.id)

    assert restored.status == "rejected"
    assert restored.decision.comment == "Не актуально."
    assert restored.proposal == PROPOSAL
    assert restored.decision.decided_at.tzinfo is not None


def test_job_row_unchanged_by_advice_flow(repo, jobs):
    job = store_finished_job(jobs, result={"language": "fr", "confidence": 90.0})
    before = jobs.get(client_id=CLIENT, job_id=job.id)

    advice = create_advice(repo, job).advice
    repo.save_decision(
        client_id=CLIENT, advice_id=advice.advice_id,
        decision=DecisionChoice.ACCEPTED, comment="ok",
    )

    after = jobs.get(client_id=CLIENT, job_id=job.id)
    assert after.status is before.status
    assert after.result == before.result
    assert after.error == before.error
    assert after.updated_at == before.updated_at


# ---------------------------------------------------------------------
# Concurrency (8.5)
# ---------------------------------------------------------------------

def test_concurrent_analyze_creates_single_advice(repo, jobs):
    job = store_finished_job(jobs, error={"code": "EXTERNAL_TIMEOUT"})
    barrier = Barrier(2)

    def analyze():
        barrier.wait(timeout=5)
        return repo.create_or_get(client_id=CLIENT, job_id=job.id, proposal=PROPOSAL)

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(analyze) for _ in range(2)]
        outcomes = [future.result() for future in futures]

    # Both callers see the same ID and identical content.
    assert outcomes[0].advice == outcomes[1].advice
    assert sorted(outcome.replayed for outcome in outcomes) == [False, True]
    count = repo._conn.execute("SELECT COUNT(*) FROM advice").fetchone()
    assert count[0] == 1


def test_concurrent_opposite_decisions_single_winner(repo, jobs):
    job = store_finished_job(jobs, error={"code": "X"})
    advice = create_advice(repo, job).advice
    barrier = Barrier(2)
    saved, errors = [], []

    def decide(choice):
        barrier.wait(timeout=5)
        try:
            saved.append(repo.save_decision(
                client_id=CLIENT, advice_id=advice.advice_id,
                decision=choice, comment=choice.value,
            ))
        except ServiceError as error:
            errors.append(error)

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(decide, DecisionChoice.ACCEPTED),
            pool.submit(decide, DecisionChoice.REJECTED),
        ]
        for future in futures:
            future.result()

    assert len(saved) == 1
    assert len(errors) == 1
    assert errors[0].code == "ADVICE_DECISION_CONFLICT"
    # Reading shows the winning variant.
    assert repo.get_by_id(client_id=CLIENT, advice_id=advice.advice_id) == saved[0]
