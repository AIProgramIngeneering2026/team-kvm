import threading

import pytest

from core.dispatcher import Dispatcher
from core.job import Job, JobStatus
from core.registry import ToolRegistry
from core.tools.contract import ToolResult
from services.bootstrap import build_services
from services.contracts import CreateJobCommand
from services.job_runner import JobRunner
from tests.fake_repository import FakeJobRepository

CREATED, RUNNING, DONE, FAILED = JobStatus


class StubTool:
    name = "extract_text"

    def __init__(self, action=lambda: ToolResult.success({"text": "ok"})):
        self.action = action
        self.calls = 0

    def execute(self, tool_input):
        self.calls += 1
        return self.action()


def make(tool, timeout=5):
    registry = ToolRegistry()
    registry.register(tool)
    repository = FakeJobRepository()
    return repository, JobRunner(repository, Dispatcher(registry), timeout)


def add(repository, operation="extract_text"):
    job = Job(operation, "documents/x", "x.txt", "text/plain")
    repository.create_or_get(
        client_id="c", job=job, idempotency_key=None, request_hash="h"
    )
    return job


def stored(repository, job):
    return repository.get(client_id="c", job_id=job.id)


def test_running_is_committed_before_the_tool_starts():
    seen = []
    tool = StubTool()
    repository, runner = make(tool)
    job = add(repository)

    def action():
        seen.append(stored(repository, job).status)
        return ToolResult.success({"text": "ok"})

    tool.action = action
    runner.run(job)

    assert seen == [RUNNING]
    assert repository.saved == [RUNNING, DONE]
    assert stored(repository, job).result == {"text": "ok"}


def test_tool_error_is_saved_as_dictionary():
    tool = StubTool(lambda: ToolResult.failure("TEXT_NOT_FOUND", "no text"))
    repository, runner = make(tool)
    job = add(repository)

    runner.run(job)

    assert stored(repository, job).status == FAILED
    assert stored(repository, job).error == {
        "code": "TEXT_NOT_FOUND",
        "message": "no text",
        "details": [],
    }


def test_exception_text_is_not_published():
    def crash():
        raise RuntimeError("/secret/path")

    repository, runner = make(StubTool(crash))
    job = add(repository)

    runner.run(job)

    error = stored(repository, job).error
    assert error["code"] == "INTERNAL_ERROR"
    assert "secret" not in error["message"]


def test_hanging_tool_times_out_and_late_result_is_ignored():
    release, finished = threading.Event(), threading.Event()

    def hang():
        release.wait(5)
        finished.set()
        return ToolResult.success({"text": "late"})

    repository, runner = make(StubTool(hang), timeout=0.05)
    job = add(repository)

    runner.run(job)
    release.set()
    finished.wait(5)

    assert stored(repository, job).status == FAILED
    assert stored(repository, job).error["code"] == "PROCESSING_TIMEOUT"
    assert repository.saved == [RUNNING, FAILED]


def test_slow_save_of_running_past_timeout_leaves_no_stuck_job():
    tool = StubTool()
    repository, runner = make(tool, timeout=0.05)
    job = add(repository)
    original = repository.save_transition
    release = threading.Event()

    def slow(*, job, expected_status):
        if job.status == RUNNING:
            release.wait(0.2)
        original(job=job, expected_status=expected_status)

    repository.save_transition = slow
    runner.run(job)

    assert stored(repository, job).error["code"] == "PROCESSING_TIMEOUT"


def test_tool_is_not_run_if_running_cannot_be_saved():
    tool = StubTool()
    repository, runner = make(tool)
    job = add(repository)

    def broken(**_):
        raise RuntimeError("db is down")

    repository.save_transition = broken
    runner.run(job)

    assert tool.calls == 0
    assert stored(repository, job).status == CREATED


def test_same_job_queued_twice_runs_once():
    tool = StubTool()
    repository, runner = make(tool)
    job = add(repository)

    runner.run(job)
    runner.run(job)

    assert tool.calls == 1
    assert stored(repository, job).status == DONE


def test_unknown_operation_ends_failed():
    repository, runner = make(StubTool())
    job = add(repository, operation="ocr")

    runner.run(job)

    assert stored(repository, job).error["code"] == "INTERNAL_ERROR"
    assert repository.saved == [RUNNING, FAILED]


def test_recovery_after_restart():
    tool = StubTool()
    repository, runner = make(tool)
    created, interrupted, done = add(repository), add(repository), add(repository)
    for job in (interrupted, done):
        job.start()
        repository.save_transition(job=job, expected_status=CREATED)
    done.complete({"text": "old"})
    repository.save_transition(job=done, expected_status=RUNNING)

    runner.start()
    runner.wait_idle()
    runner.stop()

    assert stored(repository, created).status == DONE
    assert stored(repository, interrupted).error["code"] == "WORKER_INTERRUPTED"
    assert stored(repository, done).result == {"text": "old"}
    assert tool.calls == 1


def test_worker_survives_a_failing_save():
    repository, runner = make(StubTool())
    runner.start()
    original = repository.save_transition
    first, second = add(repository), add(repository)

    def flaky(*, job, expected_status):
        if job.id == first.id and job.status == DONE:
            raise RuntimeError("disk full")
        original(job=job, expected_status=expected_status)

    repository.save_transition = flaky
    runner.enqueue(first)
    runner.enqueue(second)
    runner.wait_idle()
    runner.stop()

    assert stored(repository, first).status == RUNNING  # recovered on restart
    assert stored(repository, second).status == DONE


def test_start_twice_is_rejected():
    _, runner = make(StubTool())
    runner.start()

    with pytest.raises(RuntimeError):
        runner.start()
    runner.stop()


def test_real_tools_and_documents_survive_restart(tmp_path):
    repository = FakeJobRepository()
    service, _ = build_services(repository, tmp_path)  # never started: "crash"
    job_id = service.create_job(
        CreateJobCommand("c", "text_statistics", "a.txt", "text/plain", b"one two")
    ).job.id

    service, runner = build_services(repository, tmp_path)
    runner.start()
    runner.wait_idle()
    runner.stop()

    snapshot = service.get_job(client_id="c", job_id=job_id)
    assert snapshot.status == DONE
    assert snapshot.result == {
        "word_count": 2,
        "character_count": 7,
        "page_count": None,
    }
