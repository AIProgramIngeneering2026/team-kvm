"""Journal events of the advice flow (P8, 8.6).

Thin decorators around the real components; they add events and change
nothing else:

* ``advice.created``           the first proposal for a Job was stored;
* ``advice.decided``           the operator's decision was stored for the first time;
* ``advice.validation_failed`` the agent timed out or its answer was rejected.

Every event carries the correlation ID of the HTTP request (taken from the
request context by ``log_event``), ``job_id`` and, once it exists,
``advice_id``. The creating request and the deciding request have different
correlation IDs; ``advice_id`` and ``job_id`` link them. A rejected answer
has no ``advice_id``: nothing was stored.

Only identifiers, the operation, an outcome and safe codes are written. The
operator's comment, the proposal text, the evidence, the raw agent answer,
document data and API keys never reach the journal.
"""

from __future__ import annotations

import logging

from core.advice import Advice, DecisionChoice, Proposal
from services.advice_agent import AdviceAgentError
from services.advice_contracts import (
    AdviceAgentPort,
    AdviceOutcome,
    AdviceRepositoryPort,
)
from services.contracts import JobSnapshot
from services.observability import log_event

OPERATION = "detect_language"
_AGENT_FAILURES = {"ADVICE_INVALID_RESPONSE", "ADVICE_TIMEOUT"}


class LoggingAdviceAgent:
    """``AdviceAgentPort`` that reports rejected or late agent answers."""

    def __init__(self, agent: AdviceAgentPort) -> None:
        self._agent = agent

    def propose(self, *, job: JobSnapshot) -> Proposal:
        try:
            return self._agent.propose(job=job)
        except AdviceAgentError as error:
            if error.code in _AGENT_FAILURES:
                log_event(
                    "advice.validation_failed",
                    level=logging.WARNING,
                    job_id=job.id,
                    operation=OPERATION,
                    outcome="rejected",
                    error_code=error.code,
                    reason=error.reason,
                )
            raise


class LoggingAdviceRepository:
    """``AdviceRepositoryPort`` that reports stored proposals and decisions."""

    def __init__(self, repository: AdviceRepositoryPort) -> None:
        self._repository = repository

    def get_by_job(self, *, client_id: str, job_id: str) -> Advice | None:
        return self._repository.get_by_job(client_id=client_id, job_id=job_id)

    def get_by_id(self, *, client_id: str, advice_id: str) -> Advice | None:
        return self._repository.get_by_id(client_id=client_id, advice_id=advice_id)

    def create_or_get(
        self, *, client_id: str, job_id: str, proposal: Proposal
    ) -> AdviceOutcome:
        outcome = self._repository.create_or_get(
            client_id=client_id, job_id=job_id, proposal=proposal
        )
        if not outcome.replayed:
            log_event(
                "advice.created",
                job_id=outcome.advice.job_id,
                advice_id=outcome.advice.advice_id,
                operation=OPERATION,
                outcome=outcome.advice.status,
            )
        return outcome

    def save_decision(
        self, *, client_id: str, advice_id: str, decision: DecisionChoice, comment: str
    ) -> Advice:
        # An identical retry returns the stored record, so the event is
        # written only when the record had no decision before. Two retries
        # racing for the very first decision can both be reported.
        before = self._repository.get_by_id(client_id=client_id, advice_id=advice_id)
        advice = self._repository.save_decision(
            client_id=client_id, advice_id=advice_id, decision=decision, comment=comment
        )
        if before is not None and before.decision is None:
            log_event(
                "advice.decided",
                job_id=advice.job_id,
                advice_id=advice.advice_id,
                operation=OPERATION,
                outcome=advice.status,
            )
        return advice
