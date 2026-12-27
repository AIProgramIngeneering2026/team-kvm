"""Trusted adapter between AdviceService and the ``advise_job`` Tool (P8, 8.3).

Implements ``AdviceAgentPort``. Everything the agent may know is decided
here, and nothing it answers is trusted:

* the context is built from a whitelist of Job fields (docs/p8-contract.md);
  the Tool receives a copy, the original stays here for checking facts;
* waiting is limited (1 s by default); a late answer is discarded;
* the answer is checked strictly before a ``Proposal`` exists: exactly the
  four agreed fields, a closed list of actions, a finite confidence in 0..1,
  and every fact must match the original context by name, type and value;
* any failure becomes a ``ServiceError`` before anything is stored.

``AdviceAgentError.reason`` is a short safe code for the log
(``advice.validation_failed``); it never contains the answer, the context
or exception text.
"""

from __future__ import annotations

import copy
import math
import threading
from collections.abc import Mapping
from typing import Any

from core.advice import AdviceAction, Evidence, Proposal
from core.job import JobStatus
from core.tools.advise_job import AdviseJobTool
from core.tools.contract import Tool, ToolInput, ToolResult
from services.contracts import JobSnapshot, ServiceError

OPERATION = "detect_language"
DEFAULT_TIMEOUT_S = 1.0

PROPOSAL_FIELDS = frozenset({"action", "reason", "evidence", "confidence"})
# Fields that would mean the agent tries to decide or change the Job.
FORBIDDEN_FIELDS = frozenset(
    {"decision", "status", "comment", "decided_at", "accepted", "rejected", "auto_accept"}
)


class AdviceAgentError(ServiceError):
    """A ServiceError that also carries a safe reason code for the log."""

    def __init__(self, code: str, message: str, reason: str) -> None:
        super().__init__(code, message)
        self.reason = reason


def _invalid(reason: str) -> AdviceAgentError:
    return AdviceAgentError(
        "ADVICE_INVALID_RESPONSE", "The advice agent returned an invalid response.", reason
    )


def build_context(job: JobSnapshot) -> dict[str, object]:
    """Whitelisted context of a finished ``detect_language`` Job.

    Raises ServiceError when the Job cannot be analysed. Only these keys
    ever leave this function: operation, status and, depending on the
    status, language/language_confidence or error_code.
    """
    if job.operation != OPERATION:
        raise AdviceAgentError(
            "ADVICE_UNSUPPORTED_OPERATION", "Unsupported operation.", "unsupported_operation"
        )
    if job.status == JobStatus.DONE:
        result = job.result
        language = result.get("language") if isinstance(result, Mapping) else None
        confidence = result.get("confidence") if isinstance(result, Mapping) else None
        if (
            not isinstance(language, str)
            or not language
            or isinstance(confidence, bool)
            or not isinstance(confidence, (int, float))
            or not math.isfinite(confidence)
            or not 0 <= confidence <= 100
        ):
            raise AdviceAgentError(
                "ADVICE_UNAVAILABLE", "The Job result cannot be analysed.", "job_data_invalid"
            )
        return {
            "operation": OPERATION,
            "status": "done",
            "language": language,
            "language_confidence": float(confidence),
        }
    if job.status == JobStatus.FAILED:
        code = job.error.get("code") if isinstance(job.error, Mapping) else None
        if not isinstance(code, str) or not code:
            raise AdviceAgentError(
                "ADVICE_UNAVAILABLE", "The Job error cannot be analysed.", "job_data_invalid"
            )
        return {"operation": OPERATION, "status": "failed", "error_code": code}
    raise AdviceAgentError("JOB_NOT_FINISHED", "Job has not finished.", "job_not_finished")


class ToolAdviceAgent:
    """``AdviceAgentPort`` implementation on top of a Tool such as ``advise_job``."""

    def __init__(self, tool: Tool | None = None, *, timeout_s: float = DEFAULT_TIMEOUT_S):
        self._tool = tool if tool is not None else AdviseJobTool()
        self._timeout_s = timeout_s

    def propose(self, *, job: JobSnapshot) -> Proposal:
        context = build_context(job)
        result = self._call_tool(context)
        return self._validate(result, context)

    # ---- calling the Tool ------------------------------------------------

    def _call_tool(self, context: dict[str, object]) -> object:
        # The Tool gets its own copy: whatever it does to it, the facts are
        # checked against the untouched original.
        tool_input = ToolInput(
            job_id="",
            document_ref="",
            filename="",
            media_type="",
            options=copy.deepcopy(context),
        )
        outcome: dict[str, Any] = {}

        def run() -> None:
            try:
                outcome["result"] = self._tool.execute(tool_input)
            except BaseException:  # reported without its text
                outcome["crashed"] = True

        # A daemon thread cannot be killed, but if it is too slow its result
        # is simply never read.
        worker = threading.Thread(target=run, name="advice-agent", daemon=True)
        worker.start()
        worker.join(self._timeout_s)

        if worker.is_alive():
            raise AdviceAgentError(
                "ADVICE_TIMEOUT", "The advice agent did not answer in time.", "timeout"
            )
        if outcome.get("crashed"):
            raise _invalid("tool_exception")
        return outcome.get("result")

    # ---- validation ------------------------------------------------------

    def _validate(self, result: object, context: dict[str, object]) -> Proposal:
        if not isinstance(result, ToolResult):
            raise _invalid("not_a_tool_result")
        if not result.ok:
            raise _invalid("tool_failed")
        data = result.data
        if not isinstance(data, dict):
            raise _invalid("bad_shape")

        extra = set(data) - PROPOSAL_FIELDS
        if extra & FORBIDDEN_FIELDS:
            raise _invalid("forbidden_field")
        if extra:
            raise _invalid("unknown_field")
        if set(data) != PROPOSAL_FIELDS:
            raise _invalid("missing_field")

        action = self._action(data["action"])
        reason = data["reason"]
        if not isinstance(reason, str) or not reason.strip():
            raise _invalid("bad_reason")
        confidence = data["confidence"]
        if (
            type(confidence) not in (int, float)
            or not math.isfinite(confidence)
            or not 0 <= confidence <= 1
        ):
            raise _invalid("bad_confidence")
        evidence = self._evidence(data["evidence"], context)

        # Every field is already checked, so Proposal cannot refuse them.
        return Proposal(action, reason.strip(), evidence, confidence)

    @staticmethod
    def _action(value: object) -> AdviceAction:
        if not isinstance(value, str):
            raise _invalid("bad_action")
        try:
            return AdviceAction(value)
        except ValueError:
            raise _invalid("bad_action") from None

    @staticmethod
    def _evidence(raw: object, context: dict[str, object]) -> tuple[Evidence, ...]:
        if not isinstance(raw, (list, tuple)) or not raw:
            raise _invalid("bad_evidence")
        facts = []
        for item in raw:
            if not isinstance(item, dict) or set(item) != {"field", "value"}:
                raise _invalid("bad_evidence")
            field, value = item["field"], item["value"]
            if not isinstance(field, str) or field not in context:
                raise _invalid("evidence_mismatch")
            original = context[field]
            # Same name, same type (so True is not 1 and 90 is not 90.0), same value.
            if type(value) is not type(original) or value != original:
                raise _invalid("evidence_mismatch")
            facts.append(Evidence(field, value))
        return tuple(facts)
