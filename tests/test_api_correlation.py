
import json
import subprocess
import sys
import time
from uuid import UUID

import pytest
from fastapi.testclient import TestClient

from api.main import create_app
from services.correlation import get_correlation_id
import logging
from services.observability import logger


API_KEY = "ARTIFICIAL_API_SECRET_P7"
IDEMPOTENCY_KEY = "ARTIFICIAL_IDEMPOTENCY_SECRET_P7"
DOCUMENT_CONTENT = "ARTIFICIAL_DOCUMENT_SECRET_P7"
DOCUMENT_NAME = "ARTIFICIAL_FILENAME_SECRET_P7.txt"
INCOMING_ID = "ARTIFICIAL_CORRELATION_SECRET_P7"

JOBS_URL = "/api/v1/jobs"


@pytest.fixture
def client(tmp_path, monkeypatch, caplog):
    caplog.set_level(
        logging.INFO,
        logger="team_kvm.events",
    )
    db_path = tmp_path / "jobs.sqlite3"
    storage_root = tmp_path / "storage"

    subprocess.run(
        [
            sys.executable,
            "-m",
            "repositories.migrations",
            str(db_path),
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=15,
    )

    monkeypatch.setenv("JOB_DB_PATH", str(db_path))
    monkeypatch.setenv(
        "JOB_STORAGE_ROOT",
        str(storage_root),
    )
    monkeypatch.setenv(
        "API_CLIENT_KEYS_JSON",
        json.dumps({API_KEY: "test-client"}),
    )

    with TestClient(create_app()) as test_client:
        logger.addHandler(caplog.handler)

        try:
            yield test_client
        finally:
            logger.removeHandler(caplog.handler)


def create_job(client):
    return client.post(
        JOBS_URL,
        headers={
            "X-API-Key": API_KEY,
            "Idempotency-Key": IDEMPOTENCY_KEY,
            "X-Correlation-ID": INCOMING_ID,
        },
        data={"operation": "extract_text"},
        files={
            "file": (
                DOCUMENT_NAME,
                DOCUMENT_CONTENT.encode("utf-8"),
                "text/plain",
            )
        },
    )


def wait_for_job(client, job_id):
    deadline = time.monotonic() + 5

    while time.monotonic() < deadline:
        response = client.get(
            f"{JOBS_URL}/{job_id}",
            headers={"X-API-Key": API_KEY},
        )

        assert response.status_code == 200

        if response.json()["status"] in ("done", "failed"):
            return response

        time.sleep(0.01)

    pytest.fail("Job did not finish within 5 seconds")


def read_events(caplog):
    events = []

    for record in caplog.records:
        if record.name != "team_kvm.events":
            continue

        try:
            event = json.loads(record.getMessage())
        except json.JSONDecodeError:
            continue

        if isinstance(event, dict) and "event" in event:
            events.append(event)

    return events


def wait_for_finished_event(caplog, job_id):
    deadline = time.monotonic() + 5

    while time.monotonic() < deadline:
        if any(
            event["event"] == "job.finished"
            and event["job_id"] == job_id
            for event in read_events(caplog)
        ):
            return

        time.sleep(0.01)

    pytest.fail("Job finished event was not logged")


def response_correlation_id(response):
    value = response.headers["X-Correlation-ID"]

    assert str(UUID(value)) == value
    assert UUID(value).version == 4

    return value


def test_http_requests_have_independent_correlation_ids(
    client,
    caplog,
):
    first = client.get(JOBS_URL)
    second = client.get(JOBS_URL)

    assert first.status_code == 401
    assert second.status_code == 401

    first_id = response_correlation_id(first)
    second_id = response_correlation_id(second)

    assert first_id != second_id

    events = read_events(caplog)

    for correlation_id in (first_id, second_id):
        request_events = [
            event
            for event in events
            if event["correlation_id"] == correlation_id
        ]

        assert [
            event["event"]
            for event in request_events
        ] == [
            "http.request.started",
            "http.request.finished",
        ]

        assert request_events[-1]["outcome"] == "401"


def test_creation_background_and_status_are_correlated(
    client,
    caplog,
):
    created = create_job(client)

    assert created.status_code == 202

    job_id = created.json()["id"]
    creation_id = response_correlation_id(created)

    completed = wait_for_job(client, job_id)

    assert completed.json()["status"] == "done"

    wait_for_finished_event(caplog, job_id)

    status_id = response_correlation_id(completed)

    assert creation_id != status_id

    events = read_events(caplog)

    creation_events = [
        event
        for event in events
        if event["correlation_id"] == creation_id
    ]

    lifecycle_events = [
        event
        for event in creation_events
        if event["event"] in (
            "job.created",
            "job.started",
            "job.finished",
        )
    ]

    assert len(lifecycle_events) == 3

    assert {
        event["event"]
        for event in lifecycle_events
    } == {
        "job.created",
        "job.started",
        "job.finished",
    }

    assert all(
        event["job_id"] == job_id
        for event in lifecycle_events
    )

    assert all(
        event["operation"] == "extract_text"
        for event in lifecycle_events
    )

    status_events = [
        event
        for event in events
        if event["event"] == "job.status_requested"
        and event["correlation_id"] == status_id
    ]

    assert len(status_events) == 1
    assert status_events[0]["job_id"] == job_id
    assert status_events[0]["outcome"] == "done"

    assert get_correlation_id() is None


def test_idempotent_replay_has_new_correlation_id(
    client,
    caplog,
):
    created = create_job(client)

    assert created.status_code == 202

    job_id = created.json()["id"]
    creation_id = response_correlation_id(created)

    completed = wait_for_job(client, job_id)

    assert completed.json()["status"] == "done"

    wait_for_finished_event(caplog, job_id)

    replayed = create_job(client)

    assert replayed.status_code == 200
    assert replayed.json()["id"] == job_id
    assert replayed.headers["Idempotency-Replayed"] == "true"

    replay_id = response_correlation_id(replayed)

    assert replay_id != creation_id

    events = read_events(caplog)

    related = [
        event
        for event in events
        if event["job_id"] == job_id
    ]

    for event_name in (
        "job.created",
        "job.started",
        "job.finished",
    ):
        matching = [
            event
            for event in related
            if event["event"] == event_name
        ]

        assert len(matching) == 1
        assert matching[0]["correlation_id"] == creation_id

    replay_events = [
        event
        for event in related
        if event["event"] == "job.replayed"
    ]

    assert len(replay_events) == 1
    assert replay_events[0]["correlation_id"] == replay_id


def test_sensitive_request_data_is_not_logged(
    client,
    capsys,
    caplog,
):
    created = create_job(client)

    assert created.status_code == 202

    job_id = created.json()["id"]

    assert response_correlation_id(created) != INCOMING_ID

    completed = wait_for_job(client, job_id)

    assert completed.json()["status"] == "done"

    wait_for_finished_event(caplog, job_id)

    result = client.get(
        f"{JOBS_URL}/{job_id}/result",
        headers={"X-API-Key": API_KEY},
    )

    assert result.status_code == 200

    captured = capsys.readouterr()

    output = "\n".join(
        [
            captured.out,
            captured.err,
            caplog.text,
            *(
                record.getMessage()
                for record in caplog.records
            ),
        ]
    )

    events = read_events(caplog)

    assert any(
        event["event"] == "job.created"
        for event in events
    )

    assert any(
        event["event"] == "job.finished"
        for event in events
    )

    assert any(
        event["event"] == "job.result_requested"
        for event in events
    )

    for secret in (
        API_KEY,
        IDEMPOTENCY_KEY,
        DOCUMENT_CONTENT,
        DOCUMENT_NAME,
        INCOMING_ID,
    ):
        assert secret not in output


def test_validation_error_has_correlation_id(
    client,
    caplog,
):
    response = client.get(
        f"{JOBS_URL}/invalid-uuid",
        headers={"X-API-Key": API_KEY},
    )

    assert response.status_code == 400

    correlation_id = response_correlation_id(response)

    events = read_events(caplog)

    related = [
        event
        for event in events
        if event["correlation_id"] == correlation_id
    ]

    assert [
        event["event"]
        for event in related
    ] == [
        "http.request.started",
        "http.request.finished",
    ]

    assert related[-1]["outcome"] == "400"


def test_unexpected_error_has_safe_correlated_logs(
    caplog,
):
    secret = "ARTIFICIAL_EXCEPTION_SECRET_P7"

    app = create_app(enable_services=False)

    @app.get("/test-unexpected-error")
    async def unexpected_error():
        raise RuntimeError(secret)

    with caplog.at_level(
        logging.INFO,
        logger="team_kvm.events",
    ):
        with TestClient(app) as test_client:
            response = test_client.get(
                "/test-unexpected-error"
            )

    assert response.status_code == 500

    assert response.json() == {
        "error": {
            "code": "INTERNAL_ERROR",
            "message": "Internal server error.",
            "details": [],
        }
    }

    correlation_id = response_correlation_id(response)

    events = [
        event
        for event in read_events(caplog)
        if event["correlation_id"] == correlation_id
    ]

    assert [
        event["event"]
        for event in events
    ] == [
        "http.request.started",
        "http.request.error",
        "http.request.finished",
    ]

    assert events[1]["level"] == "ERROR"
    assert events[1]["error_code"] == "INTERNAL_ERROR"

    assert events[2]["level"] == "ERROR"
    assert events[2]["outcome"] == "500"

    assert secret not in caplog.text
    assert secret not in response.text
