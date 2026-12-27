"""Final integration of the advice flow with the real components (P8, 8.6).

Real app, SQLite, JobService, Tool and agent adapter; only the language
service is a local fake. Events are checked together with API answers.
"""

import pytest

from repositories.sqlite_advice_repository import SQLiteAdviceRepository
from services.advice_agent import ToolAdviceAgent
from services.bootstrap import build_advice_service
from core.tools.contract import ToolResult
from tests.advice_demo import (
    API_KEY,
    DOCUMENT,
    OTHER_API_KEY,
    SCENARIOS,
    EventCollector,
    application,
    decide,
    environment,
    finished_job,
    headers,
    request_advice,
)
from tests.fakes.libretranslate_fake import FakeLibreTranslate

COMMENT_SECRET = "ARTIFICIAL_COMMENT_SECRET_P8"


@pytest.fixture
def stand(tmp_path, monkeypatch):
    """Factory: ``stand("unavailable")`` -> (client, events, fake)."""
    opened = []

    def start(scenario="unavailable"):
        fake = FakeLibreTranslate().start()
        opened.append(fake)
        fake.queue_response(**SCENARIOS[scenario])
        for name, value in environment(tmp_path, fake.url).items():
            monkeypatch.setenv(name, value)
        manager = application(tmp_path)
        client, events = manager.__enter__()
        opened.append(manager)
        return client, events, fake

    yield start
    for item in reversed(opened):
        if isinstance(item, FakeLibreTranslate):
            item.stop()
        else:
            item.__exit__(None, None, None)


def snapshot(client, job_id):
    state = client.get(f"/api/v1/jobs/{job_id}", headers=headers()).json()
    result = client.get(f"/api/v1/jobs/{job_id}/result", headers=headers())
    return state, result.status_code, result.json()


# ---- success and failure, accepted and rejected ----------------------------


def test_failed_job_gets_advice_and_operator_accepts(stand):
    client, events, fake = stand("unavailable")
    job = finished_job(client)
    assert (job["status"], job["error"]["code"]) == ("failed", "EXTERNAL_UNAVAILABLE")

    created = request_advice(client, job["id"])
    advice = created.json()
    decided = decide(client, advice["advice_id"], "accepted", "Сверю с дежурным.")

    assert created.status_code == 201
    assert advice["status"] == "pending" and advice["decision"] is None
    assert advice["proposal"]["action"] == "check_provider"
    assert advice["proposal"]["evidence"] == [
        {"field": "error_code", "value": "EXTERNAL_UNAVAILABLE"}
    ]
    assert decided.status_code == 200
    assert decided.json()["status"] == "accepted"
    assert decided.json()["proposal"] == advice["proposal"]


def test_successful_job_gets_advice_and_operator_rejects(stand):
    client, events, fake = stand("ok")
    job = finished_job(client)

    advice = request_advice(client, job["id"]).json()
    decided = decide(client, advice["advice_id"], "rejected", "Проверю сам.")

    assert job["status"] == "done"
    assert advice["proposal"]["action"] == "use_result"
    assert advice["proposal"]["confidence"] == 0.9
    assert decided.json()["status"] == "rejected"


def test_low_confidence_asks_for_manual_language_check(stand):
    client, events, fake = stand("low_confidence")

    advice = request_advice(client, finished_job(client)["id"]).json()

    assert advice["proposal"]["action"] == "verify_language"


def test_contract_violation_job_gets_check_contract_advice(stand):
    client, events, fake = stand("bad_payload")
    job = finished_job(client)

    advice = request_advice(client, job["id"]).json()

    assert job["error"]["code"] == "EXTERNAL_CONTRACT_ERROR"
    assert advice["proposal"]["action"] == "check_contract"


# ---- advice does not touch the Job or the provider -------------------------


@pytest.mark.parametrize("scenario", ["ok", "unavailable"])
def test_advice_and_decision_leave_job_and_provider_untouched(stand, scenario):
    client, events, fake = stand(scenario)
    job = finished_job(client)
    before = snapshot(client, job["id"])
    calls = fake.request_count

    advice = request_advice(client, job["id"]).json()
    request_advice(client, job["id"])
    client.get(f"/api/v1/jobs/{job['id']}/advice", headers=headers())
    decide(client, advice["advice_id"])
    decide(client, advice["advice_id"])

    assert snapshot(client, job["id"]) == before
    assert fake.request_count == calls


def test_repeat_analysis_and_repeat_decision_return_the_same_records(stand):
    client, events, fake = stand("ok")
    job = finished_job(client)

    first = request_advice(client, job["id"])
    second = request_advice(client, job["id"])
    decided = decide(client, first.json()["advice_id"], "accepted", "Принято.")
    repeated = decide(client, first.json()["advice_id"], "accepted", "  Принято.  ")
    opposite = decide(client, first.json()["advice_id"], "rejected", "Принято.")

    assert (first.status_code, second.status_code) == (201, 200)
    assert second.json() == first.json()
    assert repeated.status_code == 200
    assert repeated.json() == decided.json()  # same stored time
    assert opposite.status_code == 409
    assert opposite.json()["error"]["code"] == "ADVICE_DECISION_CONFLICT"
    assert client.get(f"/api/v1/jobs/{job['id']}/advice", headers=headers()).json() == (
        decided.json()
    )


def test_advice_survives_application_restart(tmp_path, monkeypatch):
    with FakeLibreTranslate() as fake:
        fake.queue_response(**SCENARIOS["ok"])
        for name, value in environment(tmp_path, fake.url).items():
            monkeypatch.setenv(name, value)
        with application(tmp_path) as (client, _):
            job = finished_job(client)
            advice = request_advice(client, job["id"]).json()
            decided = decide(client, advice["advice_id"]).json()
        with application(tmp_path) as (client, _):
            stored = client.get(f"/api/v1/jobs/{job['id']}/advice", headers=headers())

    assert stored.status_code == 200
    assert stored.json() == decided


# ---- access ----------------------------------------------------------------


def test_foreign_client_sees_nothing(stand):
    client, events, fake = stand("ok")
    job = finished_job(client)
    advice = request_advice(client, job["id"]).json()

    foreign_analyze = request_advice(client, job["id"], OTHER_API_KEY)
    foreign_read = client.get(f"/api/v1/jobs/{job['id']}/advice", headers=headers(OTHER_API_KEY))
    foreign_decide = decide(client, advice["advice_id"], api_key=OTHER_API_KEY)
    anonymous = client.post(f"/api/v1/jobs/{job['id']}/advice")

    assert foreign_analyze.status_code == 404
    assert foreign_read.status_code == 404
    assert foreign_decide.status_code == 404
    assert anonymous.status_code == 401
    assert client.get(f"/api/v1/jobs/{job['id']}/advice", headers=headers()).json()[
        "status"
    ] == "pending"


# ---- journal ---------------------------------------------------------------


def test_events_are_linked_by_job_and_advice_with_separate_correlation_ids(stand):
    client, events, fake = stand("ok")
    job = finished_job(client)

    created = request_advice(client, job["id"])
    decided = decide(client, created.json()["advice_id"], comment=COMMENT_SECRET)

    (created_event,) = events.named("advice.created")
    (decided_event,) = events.named("advice.decided")
    advice_id = created.json()["advice_id"]
    assert created_event["correlation_id"] == created.headers["X-Correlation-ID"]
    assert decided_event["correlation_id"] == decided.headers["X-Correlation-ID"]
    assert created_event["correlation_id"] != decided_event["correlation_id"]
    assert {created_event["job_id"], decided_event["job_id"]} == {job["id"]}
    assert {created_event["advice_id"], decided_event["advice_id"]} == {advice_id}
    assert (created_event["outcome"], decided_event["outcome"]) == ("pending", "accepted")


def test_repeats_do_not_write_new_created_or_decided_events(stand):
    client, events, fake = stand("ok")
    job = finished_job(client)
    advice_id = request_advice(client, job["id"]).json()["advice_id"]
    decide(client, advice_id)

    request_advice(client, job["id"])
    decide(client, advice_id)
    decide(client, advice_id, "rejected", "Иначе")  # conflict

    assert len(events.named("advice.created")) == 1
    assert len(events.named("advice.decided")) == 1


def test_journal_has_no_secrets_documents_or_advice_text(stand):
    client, events, fake = stand("unavailable")
    job = finished_job(client)
    advice = request_advice(client, job["id"]).json()
    decide(client, advice["advice_id"], comment=COMMENT_SECRET)

    text = " ".join(str(e) for e in events.events)

    for forbidden in (
        COMMENT_SECRET, API_KEY, OTHER_API_KEY, "demo.txt", "Bonjour",
        DOCUMENT.decode(), advice["proposal"]["reason"], "demo-1",
    ):
        assert forbidden not in text


# ---- agent failures through the whole stack --------------------------------


class ScriptedTool:
    name = "advise_job"

    def __init__(self, answer, delay=0.0):
        self.answer, self.delay = answer, delay

    def execute(self, tool_input):
        import time

        time.sleep(self.delay)
        return self.answer


def with_agent(client, tmp_path, tool, timeout_s=0.2):
    repository = SQLiteAdviceRepository(tmp_path / "jobs.sqlite3")
    client.app.state.advice_service = build_advice_service(
        client.app.state.job_service,
        repository,
        ToolAdviceAgent(tool, timeout_s=timeout_s),
    )
    return repository


GOOD = {
    "action": "check_provider",
    "reason": "Проверьте доступность сервиса определения языка.",
    "evidence": [{"field": "error_code", "value": "EXTERNAL_UNAVAILABLE"}],
    "confidence": 0.9,
}


@pytest.mark.parametrize(
    ("answer", "reason"),
    [
        ({**GOOD, "evidence": [{"field": "error_code", "value": "INVENTED"}]},
         "evidence_mismatch"),
        ({**GOOD, "action": "delete_job"}, "bad_action"),
        ({**GOOD, "confidence": 1.5}, "bad_confidence"),
        ({**GOOD, "decision": "accepted"}, "forbidden_field"),
        ({**GOOD, "reason": COMMENT_SECRET, "auto_accept": True}, "forbidden_field"),
    ],
)
def test_rejected_answer_stores_nothing_logs_a_safe_reason_and_can_be_retried(
    stand, tmp_path, answer, reason
):
    client, events, fake = stand("unavailable")
    job = finished_job(client)
    repository = with_agent(client, tmp_path, ScriptedTool(ToolResult.success(answer)))

    rejected = request_advice(client, job["id"])
    missing = client.get(f"/api/v1/jobs/{job['id']}/advice", headers=headers())
    (event,) = events.named("advice.validation_failed")

    assert rejected.status_code == 502
    assert rejected.json()["error"]["code"] == "ADVICE_INVALID_RESPONSE"
    assert missing.status_code == 404
    assert (event["job_id"], event["error_code"], event["reason"]) == (
        job["id"], "ADVICE_INVALID_RESPONSE", reason,
    )
    assert event["advice_id"] is None
    assert event["correlation_id"] == rejected.headers["X-Correlation-ID"]
    assert COMMENT_SECRET not in str(events.events) + rejected.text
    assert events.named("advice.created") == []

    with_agent(client, tmp_path, ScriptedTool(ToolResult.success(GOOD)))
    retried = request_advice(client, job["id"])
    assert retried.status_code == 201
    assert retried.json()["status"] == "pending"
    repository.close()


def test_slow_agent_gives_timeout_and_a_later_retry_works(stand, tmp_path):
    client, events, fake = stand("unavailable")
    job = finished_job(client)
    with_agent(client, tmp_path, ScriptedTool(ToolResult.success(GOOD), delay=1.0))

    late = request_advice(client, job["id"])
    (event,) = events.named("advice.validation_failed")
    with_agent(client, tmp_path, ScriptedTool(ToolResult.success(GOOD)))
    retried = request_advice(client, job["id"])

    assert late.status_code == 504
    assert late.json()["error"]["code"] == "ADVICE_TIMEOUT"
    assert (event["error_code"], event["reason"]) == ("ADVICE_TIMEOUT", "timeout")
    assert retried.status_code == 201


def test_automatic_acceptance_attempt_leaves_the_proposal_pending(stand, tmp_path):
    client, events, fake = stand("unavailable")
    job = finished_job(client)
    with_agent(
        client, tmp_path,
        ScriptedTool(ToolResult.success({**GOOD, "decision": "accepted", "status": "accepted"})),
    )
    assert request_advice(client, job["id"]).status_code == 502

    with_agent(client, tmp_path, ScriptedTool(ToolResult.success(GOOD)))
    advice = request_advice(client, job["id"]).json()

    assert advice["status"] == "pending"
    assert advice["decision"] is None
