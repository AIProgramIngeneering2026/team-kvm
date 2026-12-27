"""Adapter between AdviceService and the agent: context, limits, validation (P8, 8.3)."""

import time
from datetime import datetime, timezone

import pytest

from core.advice import AdviceAction, Evidence, Proposal
from core.job import JobStatus
from core.tools.advise_job import AdviseJobTool
from core.tools.contract import ToolResult
from services.advice_agent import ToolAdviceAgent, build_context
from services.advice_contracts import AdviceAgentPort
from services.contracts import JobSnapshot, ServiceError

NOW = datetime(2026, 12, 22, 12, 0, tzinfo=timezone.utc)
SECRET = "ARTIFICIAL_SECRET_P8"


def job(status=JobStatus.FAILED, operation="detect_language", **kwargs):
    if status == JobStatus.FAILED:
        kwargs.setdefault("error", {"code": "EXTERNAL_TIMEOUT"})
    if status == JobStatus.DONE:
        kwargs.setdefault("result", {"language": "fr", "confidence": 90.0})
    return JobSnapshot(
        "job-1", operation, status, "demo.txt", NOW, NOW, **kwargs
    )


class ScriptedTool:
    """Fake agent: returns a prepared answer and records what it received."""

    name = "advise_job"

    def __init__(self, answer=None, *, delay=0.0, error=None, mutate=None):
        self.answer = answer
        self.delay = delay
        self.error = error
        self.mutate = mutate
        self.calls = []

    def execute(self, tool_input):
        self.calls.append(tool_input)
        if self.mutate:
            self.mutate(tool_input.options)
        if self.delay:
            time.sleep(self.delay)
        if self.error:
            raise self.error
        return self.answer


GOOD = {
    "action": "check_provider",
    "reason": "Проверьте доступность сервиса определения языка.",
    "evidence": [{"field": "error_code", "value": "EXTERNAL_TIMEOUT"}],
    "confidence": 0.9,
}


def agent_with(answer, **kwargs):
    tool = ScriptedTool(
        answer if isinstance(answer, ToolResult) else ToolResult.success(answer),
        **kwargs,
    )
    return ToolAdviceAgent(tool, timeout_s=0.2), tool


def reason_of(agent, **job_kwargs):
    with pytest.raises(ServiceError) as caught:
        agent.propose(job=job(**job_kwargs))
    return caught.value


# ---- the real mock through the adapter -------------------------------------


def test_implements_the_port():
    agent: AdviceAgentPort = ToolAdviceAgent()

    assert callable(agent.propose)


def test_timeout_job_gets_the_contract_example():
    proposal = ToolAdviceAgent().propose(job=job())

    assert proposal == Proposal(
        AdviceAction.CHECK_PROVIDER,
        "Проверьте доступность сервиса определения языка.",
        (Evidence("error_code", "EXTERNAL_TIMEOUT"),),
        0.9,
    )


def test_successful_job_is_analysed_with_the_real_mock():
    proposal = ToolAdviceAgent().propose(job=job(JobStatus.DONE))

    assert proposal.action is AdviceAction.USE_RESULT
    assert proposal.evidence == (
        Evidence("language", "fr"),
        Evidence("language_confidence", 90.0),
    )
    assert isinstance(proposal.evidence, tuple)


def test_integer_confidence_from_the_job_is_accepted():
    proposal = ToolAdviceAgent().propose(
        job=job(JobStatus.DONE, result={"language": "fr", "confidence": 90})
    )

    assert proposal.evidence[1] == Evidence("language_confidence", 90.0)


def test_full_confidence_is_still_only_a_proposal():
    proposal = ToolAdviceAgent().propose(
        job=job(JobStatus.DONE, result={"language": "en", "confidence": 100})
    )

    assert proposal.confidence == 1.0
    assert not hasattr(proposal, "decision")


# ---- 1. the context contains only allowed fields ---------------------------


def test_agent_receives_only_whitelisted_fields():
    tool = ScriptedTool(ToolResult.success(GOOD))
    snapshot = JobSnapshot(
        SECRET, "detect_language", JobStatus.FAILED, f"{SECRET}.txt", NOW, NOW,
        error={"code": "EXTERNAL_TIMEOUT", "message": SECRET, "details": [SECRET]},
        result={"text": SECRET},
    )

    ToolAdviceAgent(tool).propose(job=snapshot)

    (received,) = tool.calls
    assert (received.job_id, received.document_ref,
            received.filename, received.media_type) == ("", "", "", "")
    assert received.options == {
        "operation": "detect_language",
        "status": "failed",
        "error_code": "EXTERNAL_TIMEOUT",
    }
    assert SECRET not in repr(received)


def test_context_of_a_successful_job_has_no_extra_result_fields():
    context = build_context(
        job(JobStatus.DONE, result={"language": "fr", "confidence": 90.0, "text": SECRET})
    )

    assert context == {
        "operation": "detect_language", "status": "done",
        "language": "fr", "language_confidence": 90.0,
    }


@pytest.mark.parametrize(
    ("snapshot", "code"),
    [
        (job(operation="extract_text"), "ADVICE_UNSUPPORTED_OPERATION"),
        (job(JobStatus.RUNNING), "JOB_NOT_FINISHED"),
        (job(JobStatus.CREATED), "JOB_NOT_FINISHED"),
        (job(JobStatus.DONE, result=None), "ADVICE_UNAVAILABLE"),
        (job(JobStatus.DONE, result={"language": "fr"}), "ADVICE_UNAVAILABLE"),
        (job(JobStatus.DONE, result={"language": "", "confidence": 5}), "ADVICE_UNAVAILABLE"),
        (job(JobStatus.DONE, result={"language": "fr", "confidence": 250}), "ADVICE_UNAVAILABLE"),
        (job(JobStatus.DONE, result={"language": "fr", "confidence": True}), "ADVICE_UNAVAILABLE"),
        (job(JobStatus.FAILED, error=None), "ADVICE_UNAVAILABLE"),
        (job(JobStatus.FAILED, error={"message": "no code"}), "ADVICE_UNAVAILABLE"),
    ],
)
def test_job_that_cannot_be_analysed_never_reaches_the_agent(snapshot, code):
    tool = ScriptedTool(ToolResult.success(GOOD))

    with pytest.raises(ServiceError) as caught:
        ToolAdviceAgent(tool).propose(job=snapshot)

    assert caught.value.code == code
    assert tool.calls == []


# ---- 2. strict validation of the answer ------------------------------------


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"action": "delete_job"}, "bad_action"),
        ({"action": "USE_RESULT"}, "bad_action"),
        ({"action": None}, "bad_action"),
        ({"action": 1}, "bad_action"),
        ({"reason": ""}, "bad_reason"),
        ({"reason": "   "}, "bad_reason"),
        ({"reason": None}, "bad_reason"),
        ({"confidence": 1.5}, "bad_confidence"),
        ({"confidence": -0.1}, "bad_confidence"),
        ({"confidence": float("nan")}, "bad_confidence"),
        ({"confidence": float("inf")}, "bad_confidence"),
        ({"confidence": True}, "bad_confidence"),
        ({"confidence": "0.9"}, "bad_confidence"),
        ({"confidence": None}, "bad_confidence"),
        ({"evidence": []}, "bad_evidence"),
        ({"evidence": None}, "bad_evidence"),
        ({"evidence": "error_code"}, "bad_evidence"),
        ({"evidence": ["error_code"]}, "bad_evidence"),
        ({"evidence": [{"field": "error_code"}]}, "bad_evidence"),
        ({"evidence": [{"field": "error_code", "value": "EXTERNAL_TIMEOUT", "x": 1}]},
         "bad_evidence"),
        # facts that do not match the context
        ({"evidence": [{"field": "error_code", "value": "EXTERNAL_UNAVAILABLE"}]},
         "evidence_mismatch"),
        ({"evidence": [{"field": "language", "value": "fr"}]}, "evidence_mismatch"),
        ({"evidence": [{"field": "filename", "value": "demo.txt"}]}, "evidence_mismatch"),
        ({"evidence": [{"field": "error_code", "value": ["EXTERNAL_TIMEOUT"]}]},
         "evidence_mismatch"),
        ({"evidence": [{"field": 1, "value": "x"}]}, "evidence_mismatch"),
        ({"evidence": [{"field": "error_code", "value": "EXTERNAL_TIMEOUT"},
                       {"field": "error_code", "value": "invented"}]}, "evidence_mismatch"),
    ],
)
def test_invalid_answer_is_rejected(change, reason):
    agent, _ = agent_with({**GOOD, **change})

    error = reason_of(agent)

    assert error.code == "ADVICE_INVALID_RESPONSE"
    assert error.reason == reason


@pytest.mark.parametrize("field", ["action", "reason", "evidence", "confidence"])
def test_missing_field_is_rejected(field):
    agent, _ = agent_with({k: v for k, v in GOOD.items() if k != field})

    assert reason_of(agent).reason == "missing_field"


@pytest.mark.parametrize(
    ("extra", "reason"),
    [
        ({"decision": "accepted"}, "forbidden_field"),
        ({"status": "done"}, "forbidden_field"),
        ({"auto_accept": True}, "forbidden_field"),
        ({"comment": "Подтверждаю автоматически"}, "forbidden_field"),
        ({"note": "extra"}, "unknown_field"),
    ],
)
def test_extra_and_decision_fields_are_not_stripped_but_rejected(extra, reason):
    agent, _ = agent_with({**GOOD, **extra})

    assert reason_of(agent).reason == reason


def test_numeric_evidence_must_match_type_and_value():
    done = {
        "action": "use_result", "reason": "ok", "confidence": 0.9,
        "evidence": [{"field": "language_confidence", "value": 90.0}],
    }
    agent, _ = agent_with(done)
    assert agent.propose(job=job(JobStatus.DONE)).evidence == (
        Evidence("language_confidence", 90.0),
    )

    for wrong in (90, 91.0, "90.0", True):
        agent, _ = agent_with({**done, "evidence": [{"field": "language_confidence", "value": wrong}]})
        assert reason_of(agent, status=JobStatus.DONE).reason == "evidence_mismatch"


@pytest.mark.parametrize(
    "answer",
    [
        ToolResult.failure("VALIDATION_ERROR", "bad"),
        None,
        "use_result",
        {"action": "use_result"},
        ToolResult.success({}),
    ],
)
def test_answers_that_are_not_a_successful_tool_result_are_rejected(answer):
    tool = ScriptedTool(answer)

    with pytest.raises(ServiceError) as caught:
        ToolAdviceAgent(tool, timeout_s=0.2).propose(job=job())

    assert caught.value.code == "ADVICE_INVALID_RESPONSE"


@pytest.mark.parametrize("data", [["use_result"], "use_result", 5])
def test_successful_result_with_non_object_data_is_rejected(data):
    agent, _ = agent_with(ToolResult.success(data))

    assert reason_of(agent).reason == "bad_shape"


def test_reason_is_stored_without_surrounding_spaces():
    agent, _ = agent_with({**GOOD, "reason": "  Проверьте сервис.  "})

    assert agent.propose(job=job()).reason == "Проверьте сервис."


def test_agent_cannot_change_the_context_used_to_check_facts():
    def tamper(options):
        options["error_code"] = "INVENTED"

    answer = {**GOOD, "evidence": [{"field": "error_code", "value": "INVENTED"}]}
    agent, _ = agent_with(answer, mutate=tamper)

    assert reason_of(agent).reason == "evidence_mismatch"


# ---- 3. time limit and failures of the agent -------------------------------


def test_slow_agent_gives_timeout_and_its_late_answer_is_dropped():
    agent, tool = agent_with(GOOD, delay=1.0)
    started = time.monotonic()

    error = reason_of(agent)

    assert (error.code, error.reason) == ("ADVICE_TIMEOUT", "timeout")
    assert time.monotonic() - started < 0.8


def test_default_limit_is_one_second():
    assert ToolAdviceAgent()._timeout_s == 1.0


def test_crashing_agent_is_reported_without_its_message():
    agent, _ = agent_with(GOOD, error=RuntimeError(f"boom {SECRET}"))

    error = reason_of(agent)

    assert (error.code, error.reason) == ("ADVICE_INVALID_RESPONSE", "tool_exception")
    assert SECRET not in error.message and SECRET not in str(error.details)


def test_errors_never_contain_the_answer_or_context():
    agent, _ = agent_with({**GOOD, "reason": SECRET, "confidence": 5})

    error = reason_of(agent)

    assert SECRET not in f"{error.message} {error.reason} {error.details}"


def test_new_analysis_works_after_a_failure():
    tool = ScriptedTool(ToolResult.success({**GOOD, "confidence": 5}))
    agent = ToolAdviceAgent(tool, timeout_s=0.2)
    with pytest.raises(ServiceError):
        agent.propose(job=job())

    tool.answer = ToolResult.success(GOOD)

    assert agent.propose(job=job()).action is AdviceAction.CHECK_PROVIDER
    assert len(tool.calls) == 2


def test_agent_has_no_side_effects_on_the_job_snapshot():
    snapshot = job(JobStatus.DONE)

    ToolAdviceAgent().propose(job=snapshot)

    assert snapshot.status == JobStatus.DONE
    assert snapshot.result == {"language": "fr", "confidence": 90.0}
