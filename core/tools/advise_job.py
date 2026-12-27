"""Mock advice agent: the ``advise_job`` Tool (P8, 8.3).

Deterministic rules, no network, no storage and no access to the Job: the
only input is the small context built by the trusted adapter and passed in
``ToolInput.options`` (docs/p8-contract.md, section 8.3). The Tool only
proposes; it never decides, changes a Job or performs the advice.
"""

from __future__ import annotations

import math

from core.advice import AdviceAction
from core.tools.contract import (
    VALIDATION_ERROR,
    ErrorDetail,
    ToolInput,
    ToolResult,
    validation_failure,
)

NAME = "advise_job"
OPERATION = "detect_language"

# At or above this language confidence (0-100) the result can be used as is.
HIGH_CONFIDENCE_PERCENT = 80.0

_COMMON_KEYS = {"operation", "status"}
_DONE_KEYS = _COMMON_KEYS | {"language", "language_confidence"}
_FAILED_KEYS = _COMMON_KEYS | {"error_code"}

_PROVIDER_CODES = {"EXTERNAL_TIMEOUT", "EXTERNAL_UNAVAILABLE"}
_CONTRACT_CODES = {"EXTERNAL_CONTRACT_ERROR"}


def _invalid(issue: str) -> ToolResult:
    return validation_failure([ErrorDetail("options", issue)])


def _proposal(action, reason, facts, confidence) -> ToolResult:
    return ToolResult.success(
        {
            "action": action.value,
            "reason": reason,
            "evidence": [{"field": f, "value": v} for f, v in facts],
            "confidence": confidence,
        }
    )


class AdviseJobTool:
    """Proposes the next step for a finished ``detect_language`` Job."""

    name = NAME

    def execute(self, input: ToolInput) -> ToolResult:
        context = input.options
        if not isinstance(context, dict):
            return _invalid("Context must be an object.")
        if context.get("operation") != OPERATION:
            return _invalid("Unsupported operation.")

        status = context.get("status")
        if status == "done":
            return self._for_done(context)
        if status == "failed":
            return self._for_failed(context)
        return _invalid("Job status must be done or failed.")

    @staticmethod
    def _for_done(context: dict) -> ToolResult:
        if set(context) != _DONE_KEYS:
            return _invalid("Unexpected or missing context fields.")
        language = context["language"]
        percent = context["language_confidence"]
        if (
            not isinstance(language, str)
            or not language
            or type(percent) is not float
            or not math.isfinite(percent)
            or not 0 <= percent <= 100
        ):
            return _invalid("Invalid language or confidence.")

        facts = [("language", language), ("language_confidence", percent)]
        if percent >= HIGH_CONFIDENCE_PERCENT:
            return _proposal(
                AdviceAction.USE_RESULT,
                "Язык определён с высокой уверенностью, результат можно использовать.",
                facts,
                round(percent / 100, 2),
            )
        return _proposal(
            AdviceAction.VERIFY_LANGUAGE,
            "Уверенность определения невысокая, проверьте язык вручную.",
            facts,
            0.7,
        )

    @staticmethod
    def _for_failed(context: dict) -> ToolResult:
        if set(context) != _FAILED_KEYS:
            return _invalid("Unexpected or missing context fields.")
        code = context["error_code"]
        if not isinstance(code, str) or not code:
            return _invalid("Invalid error code.")

        facts = [("error_code", code)]
        if code in _PROVIDER_CODES:
            return _proposal(
                AdviceAction.CHECK_PROVIDER,
                "Проверьте доступность сервиса определения языка.",
                facts,
                0.9,
            )
        if code in _CONTRACT_CODES:
            return _proposal(
                AdviceAction.CHECK_CONTRACT,
                "Проверьте формат ответа провайдера.",
                facts,
                0.9,
            )
        return _proposal(
            AdviceAction.MANUAL_REVIEW,
            "Причина отказа неизвестна, нужен ручной разбор.",
            facts,
            0.5,
        )
