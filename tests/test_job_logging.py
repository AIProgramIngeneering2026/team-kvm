
import json
import logging
import threading
from datetime import datetime, timedelta

import pytest

from core.job import JobStatus
from core.tools.contract import ToolResult
from tests.test_job_runner import StubTool, add, make, stored


LOGGER_NAME = "team_kvm.events"

@pytest.fixture(autouse=True)
def isolate_event_logger(monkeypatch):
    logger = logging.getLogger(LOGGER_NAME)

    monkeypatch.setattr(logger, "propagate", True)
    monkeypatch.setattr(logger, "handlers", [])


REQUIRED_FIELDS = {
    "timestamp",
    "level",
    "event",
    "correlation_id",
    "job_id",
    "operation",
    "outcome",
    "error_code",
}


def events_for(caplog, job_id):
    """Return structured log events associated with a Job."""
    events = []

    for record in caplog.records:
        if record.name != LOGGER_NAME:
            continue

        event = json.loads(record.getMessage())

        if event["job_id"] == job_id:
            events.append(event)

    return events


def test_successful_job_events(caplog):
    repository, runner = make(StubTool())
    job = add(repository)

    with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
        runner.run(job)

    events = events_for(caplog, job.id)

    assert [event["event"] for event in events] == [
        "job.started",
        "job.finished",
    ]

    assert events[0]["outcome"] == "running"
    assert events[1]["outcome"] == "done"
    assert events[0]["level"] == "INFO"
    assert events[1]["level"] == "INFO"
    assert events[1]["error_code"] is None
    assert stored(repository, job).status == JobStatus.DONE


def test_failed_job_events(caplog):
    tool = StubTool(
        lambda: ToolResult.failure("TEXT_NOT_FOUND", "no text")
    )
    repository, runner = make(tool)
    job = add(repository)

    with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
        runner.run(job)

    events = events_for(caplog, job.id)

    assert [event["event"] for event in events] == [
        "job.started",
        "job.failed",
    ]

    assert events[1]["outcome"] == "failed"
    assert events[1]["level"] == "ERROR"
    assert events[1]["error_code"] == "TEXT_NOT_FOUND"
    assert stored(repository, job).status == JobStatus.FAILED


def test_event_contains_required_fields(caplog):
    repository, runner = make(StubTool())
    job = add(repository)

    with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
        runner.run(job)

    events = events_for(caplog, job.id)

    assert len(events) == 2

    for event in events:
        assert REQUIRED_FIELDS.issubset(event)
        assert event["job_id"] == job.id
        assert event["operation"] == job.operation

        timestamp = datetime.fromisoformat(event["timestamp"])

        assert timestamp.tzinfo is not None
        assert timestamp.utcoffset() == timedelta(0)

    assert (
        datetime.fromisoformat(events[0]["timestamp"])
        <= datetime.fromisoformat(events[1]["timestamp"])
    )


def test_started_event_is_available_before_tool_execution(caplog):
    repository, runner = make(StubTool())
    job = add(repository)

    observed_events = []
    observed_statuses = []

    def action():
        observed_events.extend(events_for(caplog, job.id))
        observed_statuses.append(stored(repository, job).status)
        return ToolResult.success({"text": "ok"})

    # Use a Tool that inspects the log during execution.
    repository, runner = make(StubTool(action))
    job = add(repository)

    with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
        runner.run(job)

    assert observed_statuses == [JobStatus.RUNNING]
    assert [event["event"] for event in observed_events] == [
        "job.started"
    ]


def test_no_finished_event_when_persistence_fails(
    caplog, monkeypatch
):
    repository, runner = make(StubTool())
    job = add(repository)

    original = repository.save_transition

    def broken_save(*, job, expected_status):
        if job.status == JobStatus.DONE:
            raise RuntimeError("disk full")

        original(job=job, expected_status=expected_status)

    monkeypatch.setattr(
        repository, "save_transition", broken_save
    )

    with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
        with pytest.raises(RuntimeError, match="disk full"):
            runner.run(job)

    events = events_for(caplog, job.id)

    assert [event["event"] for event in events] == [
        "job.started",
        "job.persistence_error",
    ]

    assert events[1]["error_code"] == "PERSISTENCE_ERROR"
    assert stored(repository, job).status == JobStatus.RUNNING


def test_no_started_event_when_running_cannot_be_saved(
    caplog, monkeypatch
):
    tool = StubTool()
    repository, runner = make(tool)
    job = add(repository)

    def broken_save(**kwargs):
        raise RuntimeError("db is down")

    monkeypatch.setattr(
        repository, "save_transition", broken_save
    )

    with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
        runner.run(job)

    events = events_for(caplog, job.id)

    assert [event["event"] for event in events] == [
        "job.persistence_error",
        "job.not_started",
    ]

    assert tool.calls == 0
    assert stored(repository, job).status == JobStatus.CREATED


def test_timeout_is_logged_as_failure(caplog):
    release = threading.Event()
    finished = threading.Event()

    def hang():
        release.wait(5)
        finished.set()
        return ToolResult.success({"text": "late"})

    repository, runner = make(StubTool(hang), timeout=0.1)
    job = add(repository)

    with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
        try:
            runner.run(job)
        finally:
            release.set()
            finished.wait(5)

    events = events_for(caplog, job.id)

    assert [event["event"] for event in events] == [
        "job.started",
        "job.failed",
    ]

    assert events[1]["error_code"] == "PROCESSING_TIMEOUT"
    assert stored(repository, job).status == JobStatus.FAILED


def test_duplicate_job_has_no_duplicate_lifecycle_events(caplog):
    tool = StubTool()
    repository, runner = make(tool)
    job = add(repository)

    with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
        runner.run(job)
        runner.run(job)

    events = events_for(caplog, job.id)

    lifecycle_events = [
        event["event"]
        for event in events
        if event["event"] in {
            "job.started",
            "job.finished",
            "job.failed",
        }
    ]

    assert lifecycle_events == [
        "job.started",
        "job.finished",
    ]

    assert tool.calls == 1
    assert stored(repository, job).status == JobStatus.DONE


def test_unexpected_exception_does_not_leak_secret(caplog):
    secret = "ARTIFICIAL_SECRET_P7_123456"

    def crash():
        raise RuntimeError(secret)

    repository, runner = make(StubTool(crash))
    job = add(repository)

    with caplog.at_level(logging.INFO):
        runner.run(job)

    events = events_for(caplog, job.id)

    assert [event["event"] for event in events] == [
        "job.started",
        "job.failed",
    ]

    assert events[1]["error_code"] == "INTERNAL_ERROR"
    assert secret not in caplog.text
    assert stored(repository, job).status == JobStatus.FAILED


def test_interrupted_job_recovery_is_logged(caplog):
    repository, runner = make(StubTool())
    job = add(repository)

    job.start()

    repository.save_transition(
        job=job,
        expected_status=JobStatus.CREATED,
    )

    with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
        runner.recover()

    events = events_for(caplog, job.id)

    assert len(events) == 1
    assert events[0]["event"] == "job.failed"
    assert events[0]["error_code"] == "WORKER_INTERRUPTED"
    assert events[0]["outcome"] == "failed"
    assert stored(repository, job).status == JobStatus.FAILED
