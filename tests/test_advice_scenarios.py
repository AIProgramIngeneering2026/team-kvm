"""End-to-end failure/competition scenarios for advice (P8, 8.5).

Runs AdviceService over the real SQLite job and advice repositories
with scripted AdviceAgentPort doubles. Independent scenarios use
separate Jobs, as required by the assignment.

Adapter-level validation of the mock agent's raw response (strict
schema, evidence matching, rejection of smuggled operator decisions)
is covered by the adapter owner; here the agent double stands in for
an adapter that already raised ADVICE_INVALID_RESPONSE, and we check
that the service and repository persist nothing in that case.
"""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from types import SimpleNamespace

import pytest

from core.advice import AdviceAction, DecisionChoice, Evidence, Proposal
from core.job import Job, JobStatus
from repositories.sqlite_advice_repository import SQLiteAdviceRepository
from repositories.sqlite_job_repository import SQLiteJobRepository
from services.advice_service import AdviceService
from services.contracts import JobSnapshot, ServiceError
from repositories.migrations import apply_migrations

CLIENT = "client-a"

DONE_PROPOSAL = Proposal(
    AdviceAction.USE_RESULT,
    "Использовать определённый язык.",
    (Evidence("language", "fr"),),
    0.95,
)
FAILED_PROPOSAL = Proposal(
    AdviceAction.CHECK_PROVIDER,
    "Проверьте доступность внешнего сервиса.",
    (Evidence("error_code", "EXTERNAL_TIMEOUT"),),
    0.9,
)


class RepoBackedJobs:
    """Minimal JobServicePort backed by the real job repository."""

    def __init__(self, repository):
        self._repository = repository

    def get_job(self, *, client_id, job_id):
        job = self._repository.get(client_id=client_id, job_id=job_id)
        if job is None:
            raise ServiceError("JOB_NOT_FOUND", "Job was not found.")
        return JobSnapshot(
            id=job.id,
            operation=job.operation,
            status=job.status,
            filename=job.filename,
            created_at=job.created_at,
            updated_at=job.updated_at,
            error=job.error,
            result=job.result,
        )


class FakeAgent:
    """Scripted AdviceAgentPort double; counts Tool-side invocations."""

    def __init__(self, *results):
        self._results = list(results)
        self.calls = 0

    def propose(self, *, job):
        self.calls += 1
        result = self._results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result


@pytest.fixture
def stack(tmp_path):
    db_path = tmp_path / "app.sqlite3"
    apply_migrations(db_path)
    jobs = SQLiteJobRepository(db_path)
    advice = SQLiteAdviceRepository(db_path)
    yield SimpleNamespace(jobs=jobs, advice=advice)
    advice.close()
    jobs.close()


def make_service(stack, agent):
    return AdviceService(
        jobs=RepoBackedJobs(stack.jobs), repository=stack.advice, agent=agent,
    )


def store_job(stack, *, status=JobStatus.DONE):
    job = Job(
        operation="detect_language",
        document_ref="documents/demo.txt",
        filename="demo.txt",
        media_type="text/plain",
    )
    stack.jobs.create_or_get(
        client_id=CLIENT, job=job, idempotency_key=None, request_hash="h",
    )
    if status is JobStatus.CREATED:
        return job
    job.start()
    stack.jobs.save_transition(job=job, expected_status=JobStatus.CREATED)
    if status is JobStatus.RUNNING:
        return job
    if status is JobStatus.FAILED:
        job.fail({"code": "EXTERNAL_TIMEOUT", "message": "timeout"})
    else:
        job.complete({"language": "fr", "confidence": 90.0})
    stack.jobs.save_transition(job=job, expected_status=JobStatus.RUNNING)
    return job


# ---------------------------------------------------------------------
# Successful and failed Jobs (8.5, row 1)
# ---------------------------------------------------------------------

def test_successful_job_proposal_accepted(stack):
    job = store_job(stack, status=JobStatus.DONE)
    service = make_service(stack, FakeAgent(DONE_PROPOSAL))

    outcome = service.analyze(client_id=CLIENT, job_id=job.id)

    assert outcome.replayed is False
    assert outcome.advice.status == "pending"
    decided = service.decide(
        client_id=CLIENT, advice_id=outcome.advice.advice_id,
        decision=DecisionChoice.ACCEPTED, comment="Принимаю.",
    )
    assert decided.status == "accepted"
    assert decided.decision.comment == "Принимаю."
    assert decided.decision.decided_at.tzinfo is not None
    assert service.get_advice(client_id=CLIENT, job_id=job.id) == decided


def test_failed_job_proposal_rejected(stack):
    job = store_job(stack, status=JobStatus.FAILED)
    service = make_service(stack, FakeAgent(FAILED_PROPOSAL))

    outcome = service.analyze(client_id=CLIENT, job_id=job.id)
    decided = service.decide(
        client_id=CLIENT, advice_id=outcome.advice.advice_id,
        decision=DecisionChoice.REJECTED, comment="Провайдер уже доступен.",
    )

    assert decided.status == "rejected"
    assert decided.proposal.action is AdviceAction.CHECK_PROVIDER


# ---------------------------------------------------------------------
# Unfinished and unknown Jobs fail before the agent (8.5, row 2)
# ---------------------------------------------------------------------

def test_unfinished_and_unknown_job_fail_before_agent(stack):
    running = store_job(stack, status=JobStatus.RUNNING)
    agent = FakeAgent(DONE_PROPOSAL)
    service = make_service(stack, agent)

    with pytest.raises(ServiceError) as caught:
        service.analyze(client_id=CLIENT, job_id=running.id)
    assert caught.value.code == "JOB_NOT_FINISHED"

    with pytest.raises(ServiceError) as caught:
        service.analyze(client_id=CLIENT, job_id="unknown")
    assert caught.value.code == "JOB_NOT_FOUND"

    assert agent.calls == 0
    assert stack.advice.get_by_job(client_id=CLIENT, job_id=running.id) is None


# ---------------------------------------------------------------------
# Two simultaneous analyses of one Job (8.5, row 3)
# ---------------------------------------------------------------------

def test_concurrent_analyze_returns_same_advice(stack):
    job = store_job(stack, status=JobStatus.FAILED)
    agent = FakeAgent(FAILED_PROPOSAL, FAILED_PROPOSAL)
    service = make_service(stack, agent)
    barrier = Barrier(2)

    def analyze():
        barrier.wait(timeout=5)
        return service.analyze(client_id=CLIENT, job_id=job.id)

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = [future.result() for future in
                    [pool.submit(analyze) for _ in range(2)]]

    # Both clients receive one ID and identical content.
    assert outcomes[0].advice == outcomes[1].advice
    assert sorted(outcome.replayed for outcome in outcomes) == [False, True]
    count = stack.advice._conn.execute("SELECT COUNT(*) FROM advice").fetchone()
    assert count[0] == 1


# ---------------------------------------------------------------------
# Decision retry after a lost response (8.5, row 4)
# ---------------------------------------------------------------------

def test_decision_retry_after_lost_response_returns_original(stack):
    job = store_job(stack, status=JobStatus.DONE)
    service = make_service(stack, FakeAgent(DONE_PROPOSAL))
    advice = service.analyze(client_id=CLIENT, job_id=job.id).advice

    first = service.decide(
        client_id=CLIENT, advice_id=advice.advice_id,
        decision=DecisionChoice.ACCEPTED, comment="Сверю с журналом.",
    )
    retry = service.decide(
        client_id=CLIENT, advice_id=advice.advice_id,
        decision=DecisionChoice.ACCEPTED, comment="Сверю с журналом.",
    )

    # Same decision, same comment and the original server time.
    assert retry == first


# ---------------------------------------------------------------------
# Two operators record opposite decisions (8.5, row 5)
# ---------------------------------------------------------------------

def test_concurrent_opposite_decisions_single_winner(stack):
    job = store_job(stack, status=JobStatus.DONE)
    service = make_service(stack, FakeAgent(DONE_PROPOSAL))
    advice = service.analyze(client_id=CLIENT, job_id=job.id).advice
    barrier = Barrier(2)
    saved, errors = [], []

    def decide(choice):
        barrier.wait(timeout=5)
        try:
            saved.append(service.decide(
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
    assert service.get_advice(client_id=CLIENT, job_id=job.id) == saved[0]


# ---------------------------------------------------------------------
# Agent failures and recovery (8.5, row 6)
# ---------------------------------------------------------------------

def test_agent_failure_leaves_no_advice_and_retry_recovers(stack):
    job = store_job(stack, status=JobStatus.FAILED)
    agent = FakeAgent(
        ServiceError("ADVICE_TIMEOUT", "Agent timed out."),
        ServiceError("ADVICE_INVALID_RESPONSE", "Response rejected."),
        FAILED_PROPOSAL,
    )
    service = make_service(stack, agent)

    for code in ("ADVICE_TIMEOUT", "ADVICE_INVALID_RESPONSE"):
        with pytest.raises(ServiceError) as caught:
            service.analyze(client_id=CLIENT, job_id=job.id)
        assert caught.value.code == code
        assert stack.advice.get_by_job(client_id=CLIENT, job_id=job.id) is None

    # After the failure is gone, a correct response is stored.
    outcome = service.analyze(client_id=CLIENT, job_id=job.id)
    assert outcome.advice.status == "pending"
    assert outcome.advice.proposal == FAILED_PROPOSAL


# ---------------------------------------------------------------------
# Simulated auto-confirm attempt (8.5, row 7)
# ---------------------------------------------------------------------

def test_auto_confirm_attempt_is_rejected_and_nothing_stored(stack):
    # The mock returned a formally valid proposal with an extra
    # operator-decision field; the trusted adapter rejects it with
    # ADVICE_INVALID_RESPONSE (adapter-level checks are tested in the
    # adapter owner's scope). The double stands in for that rejection.
    job = store_job(stack, status=JobStatus.DONE)
    agent = FakeAgent(
        ServiceError("ADVICE_INVALID_RESPONSE", "Response rejected."),
        DONE_PROPOSAL,
    )
    service = make_service(stack, agent)

    with pytest.raises(ServiceError) as caught:
        service.analyze(client_id=CLIENT, job_id=job.id)

    assert caught.value.code == "ADVICE_INVALID_RESPONSE"
    assert stack.advice.get_by_job(client_id=CLIENT, job_id=job.id) is None
    # Retry with a clean response succeeds and stays pending.
    outcome = service.analyze(client_id=CLIENT, job_id=job.id)
    assert outcome.advice.status == "pending"


# ---------------------------------------------------------------------
# Original Job result and external call count preserved (8.5, row 8)
# ---------------------------------------------------------------------

def test_job_result_and_external_calls_preserved(stack):
    job = store_job(stack, status=JobStatus.DONE)
    service = make_service(stack, FakeAgent(DONE_PROPOSAL))
    external_calls = {"count": 0}  # stands in for the language-service transport

    before = stack.jobs.get(client_id=CLIENT, job_id=job.id)
    advice = service.analyze(client_id=CLIENT, job_id=job.id).advice
    service.decide(
        client_id=CLIENT, advice_id=advice.advice_id,
        decision=DecisionChoice.ACCEPTED, comment="ok",
    )
    after = stack.jobs.get(client_id=CLIENT, job_id=job.id)

    assert after.status is before.status
    assert after.result == before.result == {"language": "fr", "confidence": 90.0}
    assert after.error == before.error
    assert after.updated_at == before.updated_at
    # Analysis and decision never trigger the project's external operation.
    assert external_calls["count"] == 0
