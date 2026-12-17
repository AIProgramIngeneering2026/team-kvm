
import json
import subprocess
import sys


def run_logging_script(script: str):
    return subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        check=True,
        timeout=10,
    )


def test_structured_logging_writes_json_to_stdout():
    result = run_logging_script(
        """
from services.observability import configure_logging, log_event

configure_logging()

log_event(
    "job.finished",
    job_id="test-job",
    operation="extract_text",
    outcome="done",
)
"""
    )

    lines = result.stdout.splitlines()

    assert len(lines) == 1
    assert result.stderr == ""

    event = json.loads(lines[0])

    assert event["event"] == "job.finished"
    assert event["level"] == "INFO"
    assert event["job_id"] == "test-job"
    assert event["operation"] == "extract_text"
    assert event["outcome"] == "done"


def test_repeated_configuration_does_not_duplicate_events():
    result = run_logging_script(
        """
from services.observability import configure_logging, log_event

configure_logging()
configure_logging()
configure_logging()

log_event("job.started", job_id="test-job")
"""
    )

    lines = result.stdout.splitlines()

    assert len(lines) == 1
    assert json.loads(lines[0])["event"] == "job.started"


def test_logging_respects_event_levels():
    result = run_logging_script(
        """
import logging

from services.observability import configure_logging, log_event

configure_logging()

log_event("debug.event", level=logging.DEBUG)
log_event("info.event", level=logging.INFO)
log_event("warning.event", level=logging.WARNING)
log_event("error.event", level=logging.ERROR)
"""
    )

    events = [
        json.loads(line)
        for line in result.stdout.splitlines()
    ]

    assert [event["level"] for event in events] == [
        "INFO",
        "WARNING",
        "ERROR",
    ]


def test_configure_logging_in_current_process(
    monkeypatch, capsys
):
    import logging

    from services.observability import (
        configure_logging,
        log_event,
        logger,
    )

    # Isolate logger configuration from other tests.
    monkeypatch.setattr(logger, "handlers", [])
    monkeypatch.setattr(logger, "propagate", True)
    monkeypatch.setattr(logger, "level", logging.NOTSET)

    configure_logging()
    configure_logging()

    assert logger.level == logging.INFO
    assert logger.propagate is False
    assert len(logger.handlers) == 1

    log_event(
        "job.finished",
        job_id="test-job",
        operation="extract_text",
        outcome="done",
    )

    captured = capsys.readouterr()
    lines = captured.out.splitlines()

    assert len(lines) == 1
    assert captured.err == ""

    event = json.loads(lines[0])

    assert event["event"] == "job.finished"
    assert event["job_id"] == "test-job"
    assert event["outcome"] == "done"


def test_logging_scope_restores_configuration():
    import logging

    from services.observability import (
        logging_scope,
        logger,
    )

    previous_handlers = tuple(logger.handlers)
    previous_level = logger.level
    previous_propagate = logger.propagate

    for _ in range(2):
        with logging_scope():
            assert logger.level == logging.INFO
            assert logger.propagate is False

            handlers = [
                handler
                for handler in logger.handlers
                if getattr(
                    handler,
                    "_team_kvm_json",
                    False,
                )
            ]

            assert len(handlers) == 1

        assert tuple(logger.handlers) == previous_handlers
        assert logger.level == previous_level
        assert logger.propagate == previous_propagate


def test_logging_scope_restores_after_exception():
    import pytest

    from services.observability import (
        logging_scope,
        logger,
    )

    previous_handlers = tuple(logger.handlers)
    previous_level = logger.level
    previous_propagate = logger.propagate

    with pytest.raises(RuntimeError, match="startup failed"):
        with logging_scope():
            raise RuntimeError("startup failed")

    assert tuple(logger.handlers) == previous_handlers
    assert logger.level == previous_level
    assert logger.propagate == previous_propagate