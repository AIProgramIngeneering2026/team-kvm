"""Shared ports for the advice API, validated agent and persistence."""

from dataclasses import dataclass
from typing import Protocol

from core.advice import Advice, DecisionChoice, Proposal
from services.contracts import JobSnapshot


@dataclass(frozen=True, slots=True)
class AdviceOutcome:
    advice: Advice
    replayed: bool


class AdviceAgentPort(Protocol):
    def propose(self, *, job: JobSnapshot) -> Proposal:
        """Trusted adapter filters input, calls Tool and validates its response."""
        ...


class AdviceRepositoryPort(Protocol):
    def get_by_job(self, *, client_id: str, job_id: str) -> Advice | None:
        """Return None for missing or foreign records."""
        ...

    def get_by_id(self, *, client_id: str, advice_id: str) -> Advice | None:
        """Look up advice through the owning Job."""
        ...

    def create_or_get(
        self, *, client_id: str, job_id: str, proposal: Proposal
    ) -> AdviceOutcome:
        """Atomically insert or return the winner, including its original ID."""
        ...

    def save_decision(
        self, *, client_id: str, advice_id: str, decision: DecisionChoice, comment: str
    ) -> Advice:
        """Return original for identical retry, raise ServiceError on conflict."""
        ...


class AdviceServicePort(Protocol):
    def analyze(self, *, client_id: str, job_id: str) -> AdviceOutcome:
        ...

    def get_advice(self, *, client_id: str, job_id: str) -> Advice:
        ...

    def decide(
        self, *, client_id: str, advice_id: str, decision: DecisionChoice, comment: str
    ) -> Advice:
        ...
