"""JobRunner: executes Jobs in the background (ADR-0002).

For every Job: persist ``running`` before the Tool starts, run the Tool
through the Dispatcher, then persist ``done``/``failed`` together with the
result or error. The database is the source of truth; the in-memory queue
only tells the worker that there is something to do.

One application instance is assumed: recovery treats every ``running`` Job
as interrupted.
"""

import logging
import queue
import threading

from core.dispatcher import Dispatcher
from core.errors import UnknownOperationError
from core.job import Job, JobStatus
from repositories.contracts import ConcurrentJobUpdateError, JobRepositoryPort
from services.job_copy import copy_job
from services.observability import log_event
from services.correlation import (
    correlation_id_var,
    get_correlation_id,
)
from contextvars import copy_context
from dataclasses import dataclass


DEFAULT_TIMEOUT = 60.0
_STOP = object()


@dataclass(frozen=True, slots=True)
class _QueuedJob:
    job: Job
    correlation_id: str | None


def _error(code: str, message: str) -> dict[str, object]:
    return {"code": code, "message": message, "details": []}


_INTERNAL_ERROR = _error("INTERNAL_ERROR", "The document could not be processed.")


class JobRunner:
    """A single background worker thread (PyMuPDF is not thread-safe)."""

    def __init__(
        self,
        repository: JobRepositoryPort,
        dispatcher: Dispatcher,
        timeout: float = DEFAULT_TIMEOUT,
    ):
        self._repository = repository
        self._dispatcher = dispatcher
        self._timeout = timeout
        self._queue: queue.Queue = queue.Queue()
        self._worker: threading.Thread | None = None
        self._stopping = threading.Event()

    # ---- lifecycle -------------------------------------------------------

    def start(self) -> None:
        """Recover unfinished Jobs, then start the worker.

        Call once, before the application accepts requests.
        """
        if self._worker is not None:
            raise RuntimeError("JobRunner is already started")
        self.recover()
        self._stopping.clear()
        self._worker = threading.Thread(
            target=self._work, name="job-runner", daemon=True
        )
        self._worker.start()

    def stop(self) -> None:
        """Finish the current Job and stop.

        Jobs still queued stay ``created`` and are recovered on next start.
        """
        if self._worker is None:
            return
        self._stopping.set()
        self._queue.put(_STOP)
        self._worker.join()
        self._worker = None

    def recover(self) -> None:
        """``created`` -> queue again; ``running`` -> ``failed``."""
        unfinished = self._repository.list_unfinished()
        for job in sorted(unfinished, key=lambda item: item.created_at):
            if job.status == JobStatus.CREATED:
                self.enqueue(job)
            elif job.status == JobStatus.RUNNING:
                interrupted = copy_job(job)
                interrupted.recover_after_restart()
                self._save(interrupted, JobStatus.RUNNING)

    # ---- execution -------------------------------------------------------

    def enqueue(self, job: Job) -> None:
        self._queue.put(
            _QueuedJob(
                job=copy_job(job),
                correlation_id=get_correlation_id(),
            )
        )

    def wait_idle(self) -> None:
        """Block until every queued Job has been processed."""
        self._queue.join()


    def _work(self) -> None:
        while True:
            item = self._queue.get()

            try:
                if item is _STOP:
                    return

                if not self._stopping.is_set():
                    token = correlation_id_var.set(
                        item.correlation_id
                    )

                    try:
                        self.run(item.job)

                    except Exception:
                        # The worker must survive; the Job is
                        # recovered on restart.
                        log_event(
                            "job.execution_error",
                            level=logging.ERROR,
                            job_id=item.job.id,
                            operation=item.job.operation,
                            outcome="interrupted",
                            error_code="INTERNAL_ERROR",
                        )

                    finally:
                        correlation_id_var.reset(token)

            finally:
                self._queue.task_done()


    def run(self, job: Job) -> None:
        """Execute one ``created`` Job and persist every transition."""
        if job.status != JobStatus.CREATED:
            return

        working = copy_job(job)
        running: list[Job] = []  # filled once `running` is committed
        failure: list[BaseException] = []
        lock = threading.Lock()
        abandoned = threading.Event()

        def on_started() -> None:
            # The lock keeps "save running" and "give up" from overlapping.
            with lock:
                if abandoned.is_set():
                    raise TimeoutError("Job was abandoned before it started")

                if not self._save(
                    copy_job(working), JobStatus.CREATED
                ):
                    raise ConcurrentJobUpdateError(
                        "Job is already being handled"
                    )

                running.append(copy_job(working))

        def execute() -> None:
            try:
                self._dispatcher.dispatch(working, on_started=on_started)
            except BaseException as exc:  # reported to the waiting thread
                failure.append(exc)

        # A separate thread so that a hanging Tool can be abandoned. Python
        # cannot kill it, but its outcome is never saved.
        context = copy_context()
        thread = threading.Thread(
            target=context.run,
            args=(execute,),
            name=f"job-{job.id}",
            daemon=True,
        )
        thread.start()
        thread.join(self._timeout)

        if thread.is_alive():
            with lock:
                abandoned.set()
            if running:
                self._fail(
                    running[0],
                    _error("PROCESSING_TIMEOUT", "Processing took too long."),
                )
            else:
                log_event(
                    "job.not_started",
                    level=logging.WARNING,
                    job_id=job.id,
                    operation=job.operation,
                    outcome="not_started",
                    error_code="PROCESSING_TIMEOUT",
                )
            return

        if failure:
            self._handle_failure(job, running, failure[0])
            return

        if working.status == JobStatus.FAILED and (
            _code(working) == "INTERNAL_ERROR"
        ):
            # Do not expose unexpected exception messages to clients or logs.
            self._fail(running[0], _INTERNAL_ERROR)
            return

        self._save(copy_job(working), JobStatus.RUNNING)

    def _handle_failure(
        self, job: Job, running: list[Job], exc: BaseException
    ) -> None:
        if isinstance(exc, ConcurrentJobUpdateError):
            return

        elif isinstance(exc, UnknownOperationError):
            # No Tool: the Job still has to leave `created` legally.
            started = copy_job(job)
            started.start()

            if self._save(started, JobStatus.CREATED):
                self._fail(started, _INTERNAL_ERROR)

        elif running:
            self._fail(running[0], _INTERNAL_ERROR)

        else:
            # `running` was not saved, so the Tool did not run.
            log_event(
                "job.not_started",
                level=logging.ERROR,
                job_id=job.id,
                operation=job.operation,
                outcome="not_started",
                error_code="INTERNAL_ERROR",
            )

    def _fail(self, running_job: Job, error: dict[str, object]) -> None:
        failed = copy_job(running_job)
        failed.fail(error)
        self._save(failed, JobStatus.RUNNING)

    def _save(self, job: Job, expected_status: JobStatus) -> bool:
        try:
            self._repository.save_transition(
                job=job,
                expected_status=expected_status,
            )
        except ConcurrentJobUpdateError:
            log_event(
                "job.transition_conflict",
                level=logging.WARNING,
                job_id=job.id,
                operation=job.operation,
                outcome="discarded",
                error_code="CONCURRENT_UPDATE",
            )
            return False

        except Exception:
            log_event(
                "job.persistence_error",
                level=logging.ERROR,
                job_id=job.id,
                operation=job.operation,
                outcome="not_persisted",
                error_code="PERSISTENCE_ERROR",
            )
            raise

        self._log_transition(job)
        return True

    @staticmethod
    def _log_transition(job: Job) -> None:
        """Log a state transition only after successful persistence."""
        if job.status == JobStatus.RUNNING:
            log_event(
                "job.started",
                job_id=job.id,
                operation=job.operation,
                outcome="running",
            )

        elif job.status == JobStatus.DONE:
            log_event(
                "job.finished",
                job_id=job.id,
                operation=job.operation,
                outcome="done",
            )

        elif job.status == JobStatus.FAILED:
            log_event(
                "job.failed",
                level=logging.ERROR,
                job_id=job.id,
                operation=job.operation,
                outcome="failed",
                error_code=_code(job),
            )


def _code(job: Job) -> str | None:
    error = job.error
    return error.get("code") if isinstance(error, dict) else None
