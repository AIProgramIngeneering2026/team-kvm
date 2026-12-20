"""Failure of the external service seen through the log (P7, 7.6).

The scenarios are reproduced by tests/reproduce_external_failure.py; the
conclusions are written down in docs/p7-failure-analysis.md.
"""

from datetime import datetime

import pytest

from tests.reproduce_external_failure import reproduce


@pytest.fixture(scope="module")
def timeout_case():
    return reproduce("timeout")


def event_names(case, correlation_id):
    return [e["event"] for e in case.request_events(correlation_id)]


@pytest.mark.parametrize(
    ("scenario", "code", "provider_requests"),
    [
        ("timeout", "EXTERNAL_TIMEOUT", 3),
        ("unavailable", "EXTERNAL_UNAVAILABLE", 3),
        ("bad_payload", "EXTERNAL_CONTRACT_ERROR", 1),
    ],
)
def test_failure_is_visible_in_job_and_log(scenario, code, provider_requests):
    case = reproduce(scenario)

    assert case.job["status"] == "failed"
    assert case.job["error"]["code"] == code
    failed = [e for e in case.events if e["event"] == "job.failed"]
    assert [(e["job_id"], e["operation"], e["error_code"]) for e in failed] == [
        (case.job_id, "detect_language", code)
    ]
    assert case.provider_requests == provider_requests


def test_events_of_one_job_are_linked_across_requests(timeout_case):
    case = timeout_case

    assert case.create_correlation_id != case.status_correlation_id
    created = case.request_events(case.create_correlation_id)
    status = case.request_events(case.status_correlation_id)
    job_events = [e for e in created + status if e["job_id"]]
    assert {e["job_id"] for e in job_events} == {case.job_id}
    assert {"job.created", "job.started", "job.failed"} <= {
        e["event"] for e in created
    }
    assert [e["event"] for e in status if e["job_id"]] == ["job.status_requested"]


def test_log_shows_how_long_the_job_ran(timeout_case):
    created = timeout_case.request_events(timeout_case.create_correlation_id)
    stamps = {e["event"]: datetime.fromisoformat(e["timestamp"]) for e in created}

    seconds = (stamps["job.failed"] - stamps["job.started"]).total_seconds()

    # More than one attempt timeout (1 s) and within the total budget (4 s).
    assert 1.0 < seconds < 4.5


def test_log_does_not_show_attempts_or_what_the_provider_did(timeout_case):
    """The limit of the evidence: nothing is logged between start and failure.

    If attempt logging is added later, this test must be updated together
    with the "what the log cannot show" section of the analysis.
    """
    names = event_names(timeout_case, timeout_case.create_correlation_id)

    started, failed = names.index("job.started"), names.index("job.failed")
    between = names[started + 1 : failed]
    assert not [n for n in between if n.startswith(("http.client", "attempt"))]
    assert all("attempt" not in key for e in timeout_case.events for key in e)
    # The only proof that the provider received three requests is its own side.
    assert timeout_case.provider_requests == 3


def test_events_contain_no_document_text_url_or_key(timeout_case):
    text = " ".join(str(e) for e in timeout_case.events)

    for forbidden in ("Bonjour", "demo.txt", "127.0.0.1", "reproduction-key", "demo-1"):
        assert forbidden not in text
