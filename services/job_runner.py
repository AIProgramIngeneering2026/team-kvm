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

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT = 60.0
_STOP = object()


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
        self._queue.put(copy_job(job))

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
                    self.run(item)
            except Exception:
                # The worker must survive; the Job is recovered on restart.
                logger.exception("Job %s was not finished", item.id)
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
                self._repository.save_transition(
                    job=copy_job(working), expected_status=JobStatus.CREATED
                )
                running.append(copy_job(working))

        def execute() -> None:
            try:
                self._dispatcher.dispatch(working, on_started=on_started)
            except BaseException as exc:  # reported to the waiting thread
                failure.append(exc)

        # A separate thread so that a hanging Tool can be abandoned. Python
        # cannot kill it, but its outcome is never saved.
        thread = threading.Thread(target=execute, name=f"job-{job.id}", daemon=True)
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
            return

        if failure:
            self._handle_failure(job, running, failure[0])
            return

        if working.status == JobStatus.FAILED and (
            _code(working) == "INTERNAL_ERROR"
        ):
            # The Dispatcher puts the exception text into the message; keep it
            # in the log only, the client gets a neutral one.
            logger.error("Job %s: %s", job.id, working.error["message"])
            self._fail(running[0], _INTERNAL_ERROR)
            return

        self._save(copy_job(working), JobStatus.RUNNING)

    def _handle_failure(
        self, job: Job, running: list[Job], exc: BaseException
    ) -> None:
        if isinstance(exc, ConcurrentJobUpdateError):
            logger.info("Job %s is already being handled", job.id)
        elif isinstance(exc, UnknownOperationError):
            # No Tool: the Job still has to leave `created` legally.
            started = copy_job(job)
            started.start()
            self._save(started, JobStatus.CREATED)
            self._fail(started, _INTERNAL_ERROR)
        elif running:
            logger.error("Job %s failed", job.id, exc_info=exc)
            self._fail(running[0], _INTERNAL_ERROR)
        else:
            # `running` was not saved, so the Tool did not run.
            logger.error("Job %s was not started", job.id, exc_info=exc)

    def _fail(self, running_job: Job, error: dict[str, object]) -> None:
        failed = copy_job(running_job)
        failed.fail(error)
        self._save(failed, JobStatus.RUNNING)

    def _save(self, job: Job, expected_status: JobStatus) -> None:
        try:
            self._repository.save_transition(job=job, expected_status=expected_status)
        except ConcurrentJobUpdateError:
            logger.warning("Job %s changed meanwhile; outcome dropped", job.id)


def _code(job: Job) -> str | None:
    error = job.error
    return error.get("code") if isinstance(error, dict) else None
