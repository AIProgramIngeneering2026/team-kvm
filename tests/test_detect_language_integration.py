import json
import time

import pytest
from fastapi.testclient import TestClient

from api.main import create_app
from repositories.migrations import apply_migrations
from tests.fakes.libretranslate_fake import FakeLibreTranslate
from integrations.libretranslate_client import LibreTranslateHttpClient


@pytest.fixture
def fake():
    with FakeLibreTranslate() as server:
        yield server


@pytest.fixture
def client(tmp_path, monkeypatch, fake):
    db_path = tmp_path / "jobs.sqlite3"
    storage_root = tmp_path / "storage"

    apply_migrations(db_path)

    monkeypatch.setenv("JOB_DB_PATH", str(db_path))
    monkeypatch.setenv("JOB_STORAGE_ROOT", str(storage_root))

    monkeypatch.setenv(
        "API_CLIENT_KEYS_JSON",
        json.dumps({"test-key": "test-client"}),
    )

    monkeypatch.setenv("LANGUAGE_DETECT_URL", fake.url)
    monkeypatch.delenv("LANGUAGE_DETECT_API_KEY", raising=False)

    with TestClient(create_app()) as test_client:
        test_client.headers.update({
            "X-API-Key": "test-key",
        })

        yield test_client


@pytest.fixture
def short_deadline(monkeypatch):
    def create_http_client(endpoint_url, *, api_key=None):
        return LibreTranslateHttpClient(
            endpoint_url=endpoint_url,
            api_key=api_key,
            attempt_timeout_s=2.0,
            total_timeout_s=0.5,
            max_attempts=3,
            retry_delay_s=0.1,
        )

    monkeypatch.setattr(
        "services.bootstrap.LibreTranslateHttpClient",
        create_http_client,
    )


def create_language_job(client, text="Bonjour tout le monde"):
    response = client.post(
        "/api/v1/jobs",
        data={"operation": "detect_language"},
        files={
            "file": (
                "example.txt",
                text.encode("utf-8"),
                "text/plain",
            ),
        },
    )

    assert response.status_code == 202, response.text

    job = response.json()

    assert job["operation"] == "detect_language"

    return job["id"]


def wait_for_terminal_job(client, job_id, timeout=10.0):
    deadline = time.monotonic() + timeout

    while time.monotonic() < deadline:
        response = client.get(f"/api/v1/jobs/{job_id}")

        assert response.status_code == 200, response.text

        job = response.json()

        if job["status"] in ("done", "failed"):
            return job

        time.sleep(0.05)

    pytest.fail(
        f"Job {job_id} did not reach a terminal state "
        f"within {timeout} seconds."
    )


def test_detect_language_success(client, fake):
    fake.queue_response(
        status=200,
        content_type="application/json",
        payload=[
            {
                "language": "fr",
                "confidence": 90.0,
            },
        ],
    )

    text = "Bonjour tout le monde"
    job_id = create_language_job(client, text)

    job = wait_for_terminal_job(client, job_id)

    assert job["status"] == "done", job
    assert job["error"] is None

    response = client.get(f"/api/v1/jobs/{job_id}/result")

    assert response.status_code == 200, response.text

    assert response.json() == {
        "job_id": job_id,
        "status": "done",
        "operation": "detect_language",
        "result": {
            "language": "fr",
            "confidence": 90.0,
        },
    }

    assert fake.request_count == 1
    assert fake.requests[0]["path"] == "/detect"
    assert json.loads(fake.requests[0]["body"]) == {
        "q": text,
    }


def test_detect_language_rejects_invalid_confidence(client, fake):
    fake.queue_response(
        status=200,
        content_type="application/json",
        payload=[
            {
                "language": "fr",
                "confidence": 150,
            },
        ],
    )

    job_id = create_language_job(client)

    job = wait_for_terminal_job(client, job_id)

    assert job["status"] == "failed", job
    assert job["error"] is not None
    assert job["error"]["code"] == "EXTERNAL_CONTRACT_ERROR"

    response = client.get(f"/api/v1/jobs/{job_id}/result")

    assert response.status_code == 409, response.text

    body = response.json()

    assert body["error"]["code"] == "EXTERNAL_CONTRACT_ERROR"
    assert "result" not in body

    assert fake.request_count == 1


@pytest.mark.parametrize(
    ("responses", "expected_status", "expected_code", "expected_requests"),
    [
        pytest.param(
            [{"delay_s": 2.0}],
            "failed",
            "EXTERNAL_TIMEOUT",
            3,
            id="T6-attempt-timeout",
        ),
        pytest.param(
            [
                {"status": 503},
                {
                    "status": 200,
                    "payload": [
                        {"language": "fr", "confidence": 90.0},
                    ],
                },
            ],
            "done",
            None,
            2,
            id="T8-503-then-200",
        ),
        pytest.param(
            [{"status": 400}],
            "failed",
            "EXTERNAL_UNAVAILABLE",
            1,
            id="T9-400",
        ),
    ],
)
def test_detect_language_transport_outcomes(
    client,
    fake,
    responses,
    expected_status,
    expected_code,
    expected_requests,
):
    for response in responses:
        fake.queue_response(**response)

    job_id = create_language_job(client)

    job = wait_for_terminal_job(client, job_id)

    assert job["status"] == expected_status, job

    response = client.get(f"/api/v1/jobs/{job_id}/result")

    if expected_status == "done":
        assert job["error"] is None
        assert response.status_code == 200, response.text

        assert response.json()["result"] == {
            "language": "fr",
            "confidence": 90.0,
        }

    else:
        assert job["error"] is not None
        assert job["error"]["code"] == expected_code

        assert response.status_code == 409, response.text

        body = response.json()

        assert body["error"]["code"] == expected_code
        assert "result" not in body

    assert fake.request_count == expected_requests


def test_detect_language_total_deadline(
    short_deadline,
    client,
    fake,
):
    fake.queue_response(delay_s=2.0)

    job_id = create_language_job(client)

    job = wait_for_terminal_job(client, job_id)

    assert job["status"] == "failed", job
    assert job["error"] is not None
    assert job["error"]["code"] == "EXTERNAL_TIMEOUT"

    response = client.get(f"/api/v1/jobs/{job_id}/result")

    assert response.status_code == 409, response.text

    body = response.json()

    assert body["error"]["code"] == "EXTERNAL_TIMEOUT"
    assert "result" not in body

    assert fake.request_count == 1