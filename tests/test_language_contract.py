"""Tests for the LibreTranslate HTTP contract (P6, 6.2) and the managed fake (P6, 6.6).

All HTTP checks go through the local FakeLibreTranslate server:
no internet access and no API keys are required.
"""

import time

import httpx
import pytest

from integrations.language_contract import (
    LanguageIntegrationError,
    require_detect_http_contract,
)
from tests.fakes.libretranslate_fake import FakeLibreTranslate


@pytest.fixture
def fake():
    with FakeLibreTranslate().start() as server:
        yield server


def detect(fake: FakeLibreTranslate, text: str = "Bonjour, je m'appelle Michel.") -> httpx.Response:
    return httpx.post(fake.url, json={"q": text}, timeout=5.0)


# ---------------------------------------------------------------------------
# require_detect_http_contract: successful responses
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "content_type",
    ["application/json", "application/json; charset=utf-8"],
)
def test_valid_response_is_accepted(content_type):
    require_detect_http_contract(200, content_type)


# ---------------------------------------------------------------------------
# require_detect_http_contract: status violations
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("status", [502, 503, 504])
def test_retryable_statuses_raise_retryable_unavailable(status):
    with pytest.raises(LanguageIntegrationError) as exc_info:
        require_detect_http_contract(status, "application/json")

    assert exc_info.value.code == "EXTERNAL_UNAVAILABLE"
    assert exc_info.value.retryable is True


@pytest.mark.parametrize("status", [206, 302, 400, 401, 403, 404, 429, 500])
def test_other_statuses_raise_non_retryable_unavailable(status):
    with pytest.raises(LanguageIntegrationError) as exc_info:
        require_detect_http_contract(status, "application/json")

    assert exc_info.value.code == "EXTERNAL_UNAVAILABLE"
    assert exc_info.value.retryable is False


# ---------------------------------------------------------------------------
# require_detect_http_contract: Content-Type violations
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("content_type", ["text/plain", "text/html", None, ""])
def test_wrong_content_type_raises_contract_error(content_type):
    with pytest.raises(LanguageIntegrationError) as exc_info:
        require_detect_http_contract(200, content_type)

    assert exc_info.value.code == "EXTERNAL_CONTRACT_ERROR"
    assert exc_info.value.retryable is False


# ---------------------------------------------------------------------------
# Contract checks over real HTTP through the fake (mandatory P6 scenarios)
# ---------------------------------------------------------------------------


def test_valid_json_with_wrong_content_type_is_rejected(fake):
    # The body is a perfectly readable, valid response...
    fake.queue_response(
        status=200,
        payload=[{"language": "fr", "confidence": 90.0}],
        content_type="text/plain",
    )

    response = detect(fake)
    body = response.json()  # ...but the HTTP contract is violated
    assert body == [{"language": "fr", "confidence": 90.0}]

    with pytest.raises(LanguageIntegrationError) as exc_info:
        require_detect_http_contract(
            response.status_code, response.headers.get("content-type")
        )

    assert exc_info.value.code == "EXTERNAL_CONTRACT_ERROR"
    assert exc_info.value.retryable is False


def test_valid_json_with_wrong_status_is_rejected(fake):
    fake.queue_response(status=206, payload=[{"language": "fr", "confidence": 90.0}])

    response = detect(fake)
    assert response.json() == [{"language": "fr", "confidence": 90.0}]

    with pytest.raises(LanguageIntegrationError) as exc_info:
        require_detect_http_contract(
            response.status_code, response.headers.get("content-type")
        )

    assert exc_info.value.code == "EXTERNAL_UNAVAILABLE"
    assert exc_info.value.retryable is False


# ---------------------------------------------------------------------------
# Fake behaviour (P6, 6.6)
# ---------------------------------------------------------------------------


def test_fake_returns_valid_success_response_by_default(fake):
    response = detect(fake)

    require_detect_http_contract(response.status_code, response.headers.get("content-type"))
    assert response.json() == [{"language": "en", "confidence": 95.0}]
    assert fake.request_count == 1


def test_fake_replays_temporary_failure_then_success(fake):
    fake.queue_response(status=503)
    fake.queue_response(payload=[{"language": "fr", "confidence": 90.0}])

    first = detect(fake)
    second = detect(fake)

    assert first.status_code == 503
    assert second.status_code == 200
    assert second.json() == [{"language": "fr", "confidence": 90.0}]
    assert fake.request_count == 2


def test_fake_repeats_persistent_failure(fake):
    fake.queue_response(status=400)

    first = detect(fake)
    second = detect(fake)

    assert first.status_code == 400
    assert second.status_code == 400
    assert fake.request_count == 2


def test_fake_sends_valid_headers_with_invalid_data(fake):
    fake.queue_response(raw_body=b"this is not json")

    response = detect(fake)

    require_detect_http_contract(response.status_code, response.headers.get("content-type"))
    with pytest.raises(ValueError):
        response.json()


def test_fake_supports_response_delay(fake):
    fake.queue_response(delay_s=0.3)

    started = time.monotonic()
    response = detect(fake)
    elapsed = time.monotonic() - started

    assert response.status_code == 200
    assert elapsed >= 0.3


def test_fake_records_request_bodies(fake):
    detect(fake, text="Hello world")

    assert b"Hello world" in fake.requests[0]["body"]
