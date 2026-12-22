"""Immutable advice records. Only the operator can supply a decision."""

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from math import isfinite


class AdviceAction(StrEnum):
    USE_RESULT = "use_result"
    VERIFY_LANGUAGE = "verify_language"
    CHECK_PROVIDER = "check_provider"
    CHECK_CONTRACT = "check_contract"
    MANUAL_REVIEW = "manual_review"


class DecisionChoice(StrEnum):
    ACCEPTED = "accepted"
    REJECTED = "rejected"


@dataclass(frozen=True, slots=True)
class Evidence:
    field: str
    value: str | int | float


@dataclass(frozen=True, slots=True)
class Proposal:
    action: AdviceAction
    reason: str
    evidence: tuple[Evidence, ...]
    confidence: float

    def __post_init__(self) -> None:
        if not isinstance(self.action, AdviceAction):
            raise ValueError("Invalid action")
        if not isinstance(self.reason, str) or not self.reason.strip():
            raise ValueError("Empty reason")
        if not isinstance(self.evidence, tuple) or not self.evidence:
            raise ValueError("Evidence required")
        if not all(isinstance(item, Evidence) for item in self.evidence):
            raise ValueError("Invalid evidence")
        if (type(self.confidence) not in (int, float)
                or not 0 <= self.confidence <= 1 or not isfinite(self.confidence)):
            raise ValueError("Invalid confidence")


@dataclass(frozen=True, slots=True)
class OperatorDecision:
    decision: DecisionChoice
    comment: str
    decided_at: datetime

    def __post_init__(self) -> None:
        if not isinstance(self.decision, DecisionChoice):
            raise ValueError("Invalid decision")
        if not isinstance(self.comment, str) or not self.comment.strip():
            raise ValueError("Empty comment")
        object.__setattr__(self, "comment", self.comment.strip())
        if self.decided_at.utcoffset() is None:
            raise ValueError("Timezone required")


@dataclass(frozen=True, slots=True)
class Advice:
    advice_id: str
    job_id: str
    proposal: Proposal
    created_at: datetime
    decision: OperatorDecision | None = None

    @property
    def status(self) -> str:
        return "pending" if self.decision is None else self.decision.decision.value
