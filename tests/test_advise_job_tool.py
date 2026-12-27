"""The ``advise_job`` mock agent (P8, 8.3)."""

import pytest

from core.advice import AdviceAction
from core.tools.advise_job import AdviseJobTool
from core.tools.contract import Tool, ToolInput

DONE = {"operation": "detect_language", "status": "done",
        "language": "fr", "language_confidence": 90.0}
FAILED = {"operation": "detect_language", "status": "failed",
          "error_code": "EXTERNAL_TIMEOUT"}


def run(context):
    return AdviseJobTool().execute(ToolInput("", "", "", "", context))


def test_is_a_tool():
    assert isinstance(AdviseJobTool(), Tool)
    assert AdviseJobTool.name == "advise_job"


def test_contract_example_for_timeout():
    result = run(FAILED)

    assert result.ok
    assert result.data == {
        "action": "check_provider",
        "reason": "Проверьте доступность сервиса определения языка.",
        "evidence": [{"field": "error_code", "value": "EXTERNAL_TIMEOUT"}],
        "confidence": 0.9,
    }


@pytest.mark.parametrize(
    ("error_code", "action"),
    [
        ("EXTERNAL_TIMEOUT", "check_provider"),
        ("EXTERNAL_UNAVAILABLE", "check_provider"),
        ("EXTERNAL_CONTRACT_ERROR", "check_contract"),
        ("INTERNAL_ERROR", "manual_review"),
        ("SOMETHING_NEW", "manual_review"),
    ],
)
def test_failed_job_actions(error_code, action):
    result = run({**FAILED, "error_code": error_code})

    assert result.data["action"] == action
    assert result.data["evidence"] == [{"field": "error_code", "value": error_code}]


@pytest.mark.parametrize(
    ("percent", "action", "confidence"),
    [
        (100.0, "use_result", 1.0),
        (90.0, "use_result", 0.9),
        (80.0, "use_result", 0.8),
        (79.9, "verify_language", 0.7),
        (0.0, "verify_language", 0.7),
    ],
)
def test_done_job_actions(percent, action, confidence):
    result = run({**DONE, "language_confidence": percent})

    assert result.data["action"] == action
    assert result.data["confidence"] == confidence
    assert result.data["evidence"] == [
        {"field": "language", "value": "fr"},
        {"field": "language_confidence", "value": percent},
    ]


def test_same_context_gives_same_answer():
    assert run(DONE) == run(dict(DONE))


def test_answer_never_contains_a_decision():
    for context in (DONE, FAILED):
        data = run(context).data
        assert set(data) == {"action", "reason", "evidence", "confidence"}


@pytest.mark.parametrize(
    "context",
    [
        None,
        [],
        {},
        {**DONE, "operation": "extract_text"},
        {**DONE, "status": "running"},
        {**DONE, "status": "created"},
        {**DONE, "extra": "x"},
        {**DONE, "filename": "secret.txt"},
        {k: v for k, v in DONE.items() if k != "language"},
        {**DONE, "language": ""},
        {**DONE, "language": 5},
        {**DONE, "language_confidence": 150.0},
        {**DONE, "language_confidence": -1.0},
        {**DONE, "language_confidence": float("nan")},
        {**DONE, "language_confidence": 90},  # int: the adapter always sends float
        {**DONE, "language_confidence": True},
        {**FAILED, "error_code": ""},
        {**FAILED, "error_code": None},
        {**FAILED, "language": "fr"},
        {k: v for k, v in FAILED.items() if k != "error_code"},
    ],
)
def test_invalid_context_is_a_validation_error(context):
    result = run(context)

    assert not result.ok
    assert result.error.code == "VALIDATION_ERROR"
