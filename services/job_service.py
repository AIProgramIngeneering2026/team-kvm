"""JobService: implementation of ``JobServicePort``.

Validates input, stores the document, creates Jobs idempotently through
``JobRepositoryPort`` and hands new Jobs to the runner. It knows nothing
about HTTP or SQLite.
"""

import hashlib
import logging
import re
from typing import Callable

from core.job import Job, JobStatus
from repositories.contracts import IdempotencyConflictError, JobRepositoryPort
from services.contracts import (
    CreateJobCommand,
    CreateJobOutcome,
    ErrorDetail,
    JobPage,
    JobSnapshot,
    ServiceError,
)
from services.job_copy import json_error
from services.storage import LocalDocumentStorage
from services.observability import log_event

OPERATIONS = ("extract_text", "text_statistics", "detect_language")
MAX_FILE_SIZE = 10 * 1024 * 1024
MAX_LIMIT = 100
_IDEMPOTENCY_KEY = re.compile(r"[\x21-\x7E]{1,255}")


def request_hash(operation: str, content: bytes) -> str:
    """SHA-256 of the operation and the exact document bytes.

    The operation is length-prefixed so the two parts cannot be confused.
    """
    name = operation.encode("utf-8")
    digest = hashlib.sha256(len(name).to_bytes(4, "big"))
    digest.update(name)
    digest.update(content)
    return digest.hexdigest()


def _invalid(field: str, issue: str) -> ServiceError:
    return ServiceError(
        "VALIDATION_ERROR",
        "The request contains invalid fields.",
        (ErrorDetail(field, issue),),
    )


def _unsupported(issue: str) -> ServiceError:
    return ServiceError(
        "UNSUPPORTED_FORMAT",
        "Only PDF and UTF-8 TXT files are supported.",
        (ErrorDetail("file", issue),),
    )


def _check_operation(operation: str) -> None:
    if operation not in OPERATIONS:
        raise _invalid(
            "operation",
            "Value must be extract_text, text_statistics or detect_language.",
        )


def _check_format(media_type: str, content: bytes) -> str:
    """Return the normalised media type or raise UNSUPPORTED_FORMAT."""
    normalised = media_type.split(";")[0].strip().lower()

    if normalised == "application/pdf":
        # Only the signature: a damaged PDF becomes a failed Job (UC-06).
        if b"%PDF-" not in content[:1024]:
            raise _unsupported("The file is not a PDF document.")
    elif normalised == "text/plain":
        try:
            content.decode("utf-8")
        except UnicodeDecodeError:
            raise _unsupported("The text file is not valid UTF-8.") from None
        if b"\x00" in content:
            raise _unsupported("The file is binary, not text.")
    else:
        raise _unsupported("Unsupported file format.")

    return normalised


def _snapshot(job: Job) -> JobSnapshot:
    return JobSnapshot(
        id=job.id,
        operation=job.operation,
        status=job.status,
        filename=job.filename,
        created_at=job.created_at,
        updated_at=job.updated_at,
        error=json_error(job.error),
        result=job.result,
    )


class JobService:
    def __init__(
        self,
        repository: JobRepositoryPort,
        storage: LocalDocumentStorage,
        enqueue: Callable[[Job], None],
        max_file_size: int = MAX_FILE_SIZE,
    ):
        self._repository = repository
        self._storage = storage
        self._enqueue = enqueue
        self._max_file_size = max_file_size

    def create_job(self, command: CreateJobCommand) -> CreateJobOutcome:
        media_type = self._validate(command)
        document_ref = self._storage.save(command.content)
        job = Job(
            operation=command.operation,
            document_ref=document_ref,
            filename=command.filename,
            media_type=media_type,
        )

        try:
            stored = self._repository.create_or_get(
                client_id=command.client_id,
                job=job,
                idempotency_key=command.idempotency_key,
                request_hash=request_hash(command.operation, command.content),
            )
        except IdempotencyConflictError:
            self._discard(document_ref)
            raise ServiceError(
                "IDEMPOTENCY_KEY_CONFLICT",
                "This Idempotency-Key was already used for a different request.",
            ) from None
        except Exception:
            self._discard(document_ref)
            raise

        if stored.replayed:
            # The existing Job keeps its own document and is not run again.
            self._discard(document_ref)
        else:
            self._submit(stored.job)

        return CreateJobOutcome(job=_snapshot(stored.job), replayed=stored.replayed)

    def get_job(self, *, client_id: str, job_id: str) -> JobSnapshot:
        job = self._repository.get(client_id=client_id, job_id=job_id)
        if job is None:
            raise ServiceError(
                "JOB_NOT_FOUND",
                "Job was not found.",
                (ErrorDetail("job_id", "No Job exists with this identifier."),),
            )
        return _snapshot(job)

    def list_jobs(
        self,
        *,
        client_id: str,
        status: JobStatus | None = None,
        operation: str | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> JobPage:
        if status is not None and status not in list(JobStatus):
            raise _invalid("status", "Unknown Job status.")
        if operation is not None:
            _check_operation(operation)
        if not 1 <= limit <= MAX_LIMIT:
            raise _invalid("limit", f"Value must be between 1 and {MAX_LIMIT}.")
        if offset < 0:
            raise _invalid("offset", "Value must not be negative.")

        page = self._repository.list_jobs(
            client_id=client_id,
            status=None if status is None else JobStatus(status),
            operation=operation,
            limit=limit,
            offset=offset,
        )
        return JobPage(
            items=tuple(_snapshot(job) for job in page.items),
            limit=limit,
            offset=offset,
            total=page.total,
        )

    def _validate(self, command: CreateJobCommand) -> str:
        if not command.client_id:
            raise _invalid("client_id", "Client is not identified.")
        _check_operation(command.operation)
        if not command.filename:
            raise _invalid("file", "The file must have a name.")
        key = command.idempotency_key
        if key is not None and not _IDEMPOTENCY_KEY.fullmatch(key):
            raise _invalid("Idempotency-Key", "Use 1-255 visible ASCII characters.")
        if len(command.content) > self._max_file_size:
            raise ServiceError(
                "FILE_TOO_LARGE",
                "The uploaded file exceeds the maximum allowed size.",
                (ErrorDetail("file", "Maximum file size is 10 MiB."),),
            )
        return _check_format(command.media_type, command.content)

    def _discard(self, document_ref: str) -> None:
        try:
            self._storage.delete(document_ref)
        except OSError:
            log_event(
                "document.cleanup_failed",
                level=logging.WARNING,
                outcome="not_deleted",
                error_code="STORAGE_ERROR",
            )

    def _submit(self, job: Job) -> None:
        # The Job is already committed: if queueing fails it stays
        # `created` and is picked up by recovery on the next start.
        try:
            self._enqueue(job)
        except Exception:
            log_event(
                "job.enqueue_failed",
                level=logging.ERROR,
                job_id=job.id,
                operation=job.operation,
                outcome="not_queued",
                error_code="QUEUE_ERROR",
            )
