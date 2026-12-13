"""Timeouts and bounded retries of LibreTranslateHttpClient (P6, 6.4 and 6.5).

Everything runs against local servers with shortened time limits.
"""

import json
import socket
import threading
import time

import pytest

from core.dispatcher import Dispatcher
from core.job import Job, JobStatus
from core.registry import ToolRegistry
from core.tools.contract import ToolResult
from integrations.language_contract import LanguageIntegrationError
from integrations.libretranslate_client import LibreTranslateHttpClient
from tests.fakes.libretranslate_fake import FakeLibreTranslate

FRENCH = [{"language": "fr", "confidence": 90.0}]


@pytest.fixture
def fake():
    with FakeLibreTranslate() as server:
        yield server


def make_client(url, **limits):
    params = dict(attempt_timeout_s=1.0, total_timeout_s=3.0, retry_delay_s=0.01)
    params.update(limits)
    return LibreTranslateHttpClient(url, **params)


def failure_of(client):
    with pytest.raises(LanguageIntegrationError) as exc_info:
        client.detect_raw("Bonjour")
    return exc_info.value


def test_contract_defaults():
    client = LibreTranslateHttpClient("http://127.0.0.1:5000/detect")

    assert (client._attempt_timeout_s, client._total_timeout_s) == (1.0, 4.0)
    assert (client._max_attempts, client._retry_delay_s) == (3, 0.1)


# ---- success ---------------------------------------------------------------


def test_returns_decoded_payload(fake):
    fake.queue_response(payload=FRENCH)

    assert make_client(fake.url).detect_raw("Bonjour") == FRENCH
    assert json.loads(fake.requests[0]["body"]) == {"q": "Bonjour"}


def test_api_key_is_sent_when_configured(fake):
    LibreTranslateHttpClient(fake.url, api_key="secret").detect_raw("Bonjour")

    assert json.loads(fake.requests[0]["body"]) == {"q": "Bonjour", "api_key": "secret"}


# ---- 6.4: waiting is limited -----------------------------------------------


def test_slow_attempt_is_abandoned_and_retry_succeeds(fake):
    fake.queue_response(delay_s=1.0)
    fake.queue_response(payload=FRENCH)

    client = make_client(fake.url, attempt_timeout_s=0.2)

    assert client.detect_raw("Bonjour") == FRENCH
    assert fake.request_count == 2


def test_always_slow_service_ends_with_safe_error(fake):
    fake.queue_response(delay_s=1.0)
    started = time.monotonic()

    error = failure_of(make_client(fake.url, attempt_timeout_s=0.1))

    assert error.code == "EXTERNAL_TIMEOUT"
    assert fake.url not in error.message
    assert fake.request_count == 3
    assert time.monotonic() - started < 0.9


def test_total_timeout_stops_the_operation(fake):
    fake.queue_response(delay_s=2.0)
    started = time.monotonic()

    error = failure_of(make_client(fake.url, attempt_timeout_s=5.0, total_timeout_s=0.3))

    assert error.code == "EXTERNAL_TIMEOUT"
    assert fake.request_count == 1
    assert time.monotonic() - started < 1.0


def test_no_retry_when_the_pause_does_not_fit_in_the_budget(fake):
    fake.queue_response(status=503)

    failure_of(make_client(fake.url, total_timeout_s=0.5, retry_delay_s=1.0))

    assert fake.request_count == 1


def test_trickling_response_cannot_outlive_the_attempt_timeout():
    """Each byte arrives quickly, so a per-read timeout would never fire."""
    server = socket.create_server(("127.0.0.1", 0))
    stop = threading.Event()

    def serve():
        connection, _ = server.accept()
        with connection:
            connection.recv(65536)
            connection.sendall(
                b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                b"Content-Length: 1000\r\n\r\n"
            )
            try:
                while not stop.wait(0.05):
                    connection.sendall(b" ")
            except OSError:
                pass  # the client has given up

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.getsockname()[1]}/detect"
    started = time.monotonic()
    try:
        error = failure_of(make_client(url, attempt_timeout_s=0.3, max_attempts=1))
    finally:
        stop.set()
        thread.join(timeout=2)
        server.close()

    assert error.code == "EXTERNAL_TIMEOUT"
    assert time.monotonic() - started < 1.5


# ---- 6.5: bounded retries --------------------------------------------------


@pytest.mark.parametrize("status", [502, 503, 504])
def test_temporary_status_is_retried_until_success(fake, status):
    fake.queue_response(status=status)
    fake.queue_response(payload=FRENCH)

    assert make_client(fake.url).detect_raw("Bonjour") == FRENCH
    assert fake.request_count == 2


def test_persistent_temporary_failure_stops_after_three_attempts(fake):
    fake.queue_response(status=503)

    error = failure_of(make_client(fake.url))

    assert error.code == "EXTERNAL_UNAVAILABLE"
    assert fake.request_count == 3


@pytest.mark.parametrize("status", [206, 302, 400, 401, 403, 404, 429, 500])
def test_permanent_status_is_not_retried(fake, status):
    fake.queue_response(status=status)

    error = failure_of(make_client(fake.url))

    assert error.code == "EXTERNAL_UNAVAILABLE"
    assert fake.request_count == 1


@pytest.mark.parametrize(
    "response",
    [{"content_type": "text/plain"}, {"raw_body": b"not json"}],
    ids=["content-type", "invalid-json"],
)
def test_contract_violation_is_not_retried(fake, response):
    fake.queue_response(**response)

    error = failure_of(make_client(fake.url))

    assert error.code == "EXTERNAL_CONTRACT_ERROR"
    assert fake.request_count == 1


def test_unreachable_service_is_reported_as_unavailable():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]

    error = failure_of(make_client(f"http://127.0.0.1:{port}/detect"))

    assert error.code == "EXTERNAL_UNAVAILABLE"
    assert error.retryable is True


def test_bad_address_is_not_retryable():
    error = failure_of(make_client("ftp://example.invalid/detect"))

    assert error.retryable is False


# ---- outcome of the Job (contract scenarios T6-T9) -------------------------


class TransportTool:
    """Minimal Tool around the client: only transport errors matter here."""

    name = "detect_language"

    def __init__(self, client):
        self._client = client

    def execute(self, tool_input):
        try:
            payload = self._client.detect_raw("Bonjour")
        except LanguageIntegrationError as error:
            return ToolResult.failure(error.code, error.message)
        return ToolResult.success({"payload": payload})


def run_job(client):
    registry = ToolRegistry()
    registry.register(TransportTool(client))
    job = Job("detect_language", "documents/a", "a.txt", "text/plain")
    Dispatcher(registry).dispatch(job)
    return job


@pytest.mark.parametrize(
    ("responses", "limits", "status", "code", "requests"),
    [
        pytest.param(
            [{"delay_s": 1.0}], {"attempt_timeout_s": 0.1},
            JobStatus.FAILED, "EXTERNAL_TIMEOUT", 3, id="T6-attempt-timeout",
        ),
        pytest.param(
            [{"delay_s": 0.2}], {"total_timeout_s": 0.5, "attempt_timeout_s": 0.15},
            JobStatus.FAILED, "EXTERNAL_TIMEOUT", None, id="T7-total-deadline",
        ),
        pytest.param(
            [{"status": 503}, {"payload": FRENCH}], {},
            JobStatus.DONE, None, 2, id="T8-503-then-200",
        ),
        pytest.param(
            [{"status": 400}], {},
            JobStatus.FAILED, "EXTERNAL_UNAVAILABLE", 1, id="T9-400",
        ),
    ],
)
def test_job_outcome(fake, responses, limits, status, code, requests):
    for response in responses:
        fake.queue_response(**response)

    job = run_job(make_client(fake.url, **limits))

    assert job.status == status
    assert (job.error.code if job.error else None) == code
    if requests is not None:
        assert fake.request_count == requests
    if status == JobStatus.DONE:
        assert job.result == {"payload": FRENCH}
