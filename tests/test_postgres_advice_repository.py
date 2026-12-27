"""Tests for the PostgreSQL advice repository (P8, 8.4).

These tests need a reachable PostgreSQL database. Point PG_TEST_DSN at
it, e.g.:

    PG_TEST_DSN=postgresql://app:postgres@localhost:5432/docflow_test

Without PG_TEST_DSN the whole module is skipped (local runs and CI
without the service stay green), like test_postgres_job_repository.py.
"""

from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from core.advice import DecisionChoice, Evidence, AdviceAction, Proposal
from core.job import Job, JobStatus
from repositories.migrations_pg import apply_migrations
from repositories.postgres_advice_repository import PostgresAdviceRepository
from repositories.postgres_job_repository import PostgresJobRepository
from services.contracts import ServiceError

PG_TEST_DSN = os.getenv("PG_TEST_DSN")

pytestmark = pytest.mark.skipif(
    not PG_TEST_DSN, reason="PG_TEST_DSN is not set (no PostgreSQL available)"
)

CLIENT = "client-a"
OTHER_CLIENT = "client-b"

PROPOSAL = Proposal(
    AdviceAction.CHECK_PROVIDER,
    "Проверьте доступность сервиса.",
    (Evidence("error_code", "EXTERNAL_TIMEOUT"),),
    0.9,
)


@pytest.fixture
def repos():
    apply_migrations(PG_TEST_DSN)
    jobs = PostgresJobRepository(PG_TEST_DSN)
    with jobs._lock:
        jobs._conn.execute(
            "TRUNCATE jobs, idempotency_keys, job_status_history, advice"
            " RESTART IDENTITY CASCADE"
        )
        jobs._conn.commit()
    advice = PostgresAdviceRepository(PG_TEST_DSN)
    yield jobs, advice
    advice.close()
    jobs.close()


def store_finished_job(jobs, *, client_id=CLIENT) -> Job:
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
    job.fail({"code": "EXTERNAL_TIMEOUT"})
    jobs.save_transition(job=job, expected_status=JobStatus.RUNNING)
    return job


def test_round_trip_and_replay(repos):
    jobs, repo = repos
    job = store_finished_job(jobs)

    first = repo.create_or_get(client_id=CLIENT, job_id=job.id, proposal=PROPOSAL)
    second = repo.create_or_get(client_id=CLIENT, job_id=job.id, proposal=PROPOSAL)

    assert first.replayed is False
    assert second.replayed is True
    assert second.advice == first.advice
    assert repo.get_by_job(client_id=CLIENT, job_id=job.id) == first.advice
    assert repo.get_by_job(client_id=OTHER_CLIENT, job_id=job.id) is None


def test_decision_final_retry_and_conflict(repos):
    jobs, repo = repos
    job = store_finished_job(jobs)
    advice = repo.create_or_get(
        client_id=CLIENT, job_id=job.id, proposal=PROPOSAL,
    ).advice

    first = repo.save_decision(
        client_id=CLIENT, advice_id=advice.advice_id,
        decision=DecisionChoice.ACCEPTED, comment="Принято.",
    )
    retry = repo.save_decision(
        client_id=CLIENT, advice_id=advice.advice_id,
        decision=DecisionChoice.ACCEPTED, comment="Принято.",
    )
    assert retry == first

    with pytest.raises(ServiceError) as caught:
        repo.save_decision(
            client_id=CLIENT, advice_id=advice.advice_id,
            decision=DecisionChoice.REJECTED, comment="Передумал.",
        )
    assert caught.exception.code == "ADVICE_DECISION_CONFLICT"


def test_concurrent_opposite_decisions_single_winner(repos):
    jobs, repo = repos
    job = store_finished_job(jobs)
    advice = repo.create_or_get(
        client_id=CLIENT, job_id=job.id, proposal=PROPOSAL,
    ).advice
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
    assert repo.get_by_id(client_id=CLIENT, advice_id=advice.advice_id) == saved[0]
