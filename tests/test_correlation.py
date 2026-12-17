
import json
import logging
from uuid import uuid4

import pytest

from core.job import JobStatus
from core.tools.contract import ToolResult
from services.correlation import (
    correlation_id_var,
    get_correlation_id,
)
from services.observability import log_event
from tests.test_job_runner import StubTool, add, make, stored


LOGGER_NAME = "team_kvm.events"


@pytest.fixture(autouse=True)
def isolate_context_and_logger(monkeypatch):
    logger = logging.getLogger(LOGGER_NAME)

    monkeypatch.setattr(logger, "propagate", True)
    monkeypatch.setattr(logger, "handlers", [])

    token = correlation_id_var.set(None)

    try:
        yield
    finally:
        correlation_id_var.reset(token)


def read_events(caplog):
    return [
        json.loads(record.getMessage())
        for record in caplog.records
        if record.name == LOGGER_NAME
    ]


def job_events(caplog, job_id):
    return [
        event
        for event in read_events(caplog)
        if event["job_id"] == job_id
    ]


def test_correlation_id_defaults_to_none():
    assert get_correlation_id() is None


def test_log_event_uses_current_context(caplog):
    correlation_id = str(uuid4())
    token = correlation_id_var.set(correlation_id)

    try:
        with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
            log_event("test.event")
    finally:
        correlation_id_var.reset(token)

    events = read_events(caplog)

    assert len(events) == 1
    assert events[0]["correlation_id"] == correlation_id
    assert get_correlation_id() is None


def test_explicit_correlation_id_overrides_context(caplog):
    context_id = str(uuid4())
    explicit_id = str(uuid4())

    token = correlation_id_var.set(context_id)

    try:
        with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
            log_event(
                "test.event",
                correlation_id=explicit_id,
            )
    finally:
        correlation_id_var.reset(token)

    events = read_events(caplog)

    assert len(events) == 1
    assert events[0]["correlation_id"] == explicit_id


def test_correlation_id_reaches_background_worker(caplog):
    correlation_id = str(uuid4())

    repository, runner = make(StubTool())

    with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
        runner.start()

        try:
            job = add(repository)

            token = correlation_id_var.set(correlation_id)

            try:
                runner.enqueue(job)
            finally:
                correlation_id_var.reset(token)

            runner.wait_idle()
        finally:
            runner.stop()

    events = job_events(caplog, job.id)

    assert [event["event"] for event in events] == [
        "job.started",
        "job.finished",
    ]

    assert all(
        event["correlation_id"] == correlation_id
        for event in events
    )

    assert stored(repository, job).status == JobStatus.DONE
    assert get_correlation_id() is None


def test_correlation_id_reaches_tool_execution_thread(caplog):
    correlation_id = str(uuid4())
    observed_ids = []

    def action():
        observed_ids.append(get_correlation_id())
        return ToolResult.success({"text": "ok"})

    repository, runner = make(StubTool(action))

    with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
        runner.start()

        try:
            job = add(repository)

            token = correlation_id_var.set(correlation_id)

            try:
                runner.enqueue(job)
            finally:
                correlation_id_var.reset(token)

            runner.wait_idle()
        finally:
            runner.stop()

    assert observed_ids == [correlation_id]
    assert stored(repository, job).status == JobStatus.DONE


def test_failed_job_preserves_correlation_id(caplog):
    correlation_id = str(uuid4())

    tool = StubTool(
        lambda: ToolResult.failure("TEXT_NOT_FOUND", "no text")
    )

    repository, runner = make(tool)

    with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
        runner.start()

        try:
            job = add(repository)

            token = correlation_id_var.set(correlation_id)

            try:
                runner.enqueue(job)
            finally:
                correlation_id_var.reset(token)

            runner.wait_idle()
        finally:
            runner.stop()

    events = job_events(caplog, job.id)

    assert [event["event"] for event in events] == [
        "job.started",
        "job.failed",
    ]

    assert all(
        event["correlation_id"] == correlation_id
        for event in events
    )

    assert events[-1]["error_code"] == "TEXT_NOT_FOUND"
    assert stored(repository, job).status == JobStatus.FAILED


def test_correlation_context_does_not_leak_between_jobs(caplog):
    first_id = str(uuid4())
    second_id = str(uuid4())

    repository, runner = make(StubTool())

    with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
        runner.start()

        try:
            first = add(repository)
            second = add(repository)
            third = add(repository)

            for job, correlation_id in (
                (first, first_id),
                (second, second_id),
                (third, None),
            ):
                token = correlation_id_var.set(correlation_id)

                try:
                    runner.enqueue(job)
                finally:
                    correlation_id_var.reset(token)

            runner.wait_idle()
        finally:
            runner.stop()

    for job, expected_id in (
        (first, first_id),
        (second, second_id),
        (third, None),
    ):
        events = job_events(caplog, job.id)

        assert [event["event"] for event in events] == [
            "job.started",
            "job.finished",
        ]

        assert all(
            event["correlation_id"] == expected_id
            for event in events
        )

        assert stored(repository, job).status == JobStatus.DONE


def test_recovered_job_has_no_original_correlation_id(caplog):
    repository, runner = make(StubTool())
    job = add(repository)

    with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
        runner.start()

        try:
            runner.wait_idle()
        finally:
            runner.stop()

    events = job_events(caplog, job.id)

    assert [event["event"] for event in events] == [
        "job.started",
        "job.finished",
    ]

    assert all(
        event["correlation_id"] is None
        for event in events
    )

    assert stored(repository, job).status == JobStatus.DONE
