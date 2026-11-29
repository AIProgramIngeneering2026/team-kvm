"""In-memory JobRepositoryPort for service tests (not for production)."""

from threading import RLock

from core.job import JobStatus
from repositories.contracts import (
    ConcurrentJobUpdateError,
    CreateStoredJobOutcome,
    IdempotencyConflictError,
    StoredJobPage,
)
from services.job_copy import copy_job


class FakeJobRepository:
    def __init__(self):
        self._lock = RLock()
        self._jobs = {}  # job id -> (client id, Job)
        self._keys = {}  # (client id, key) -> (request hash, job id)
        self.saved = []  # statuses in the order they were committed

    def create_or_get(self, *, client_id, job, idempotency_key, request_hash):
        with self._lock:
            if idempotency_key is not None:
                known = self._keys.get((client_id, idempotency_key))
                if known:
                    if known[0] != request_hash:
                        raise IdempotencyConflictError()
                    stored = self._jobs[known[1]][1]
                    return CreateStoredJobOutcome(copy_job(stored), True)
                self._keys[(client_id, idempotency_key)] = (request_hash, job.id)
            self._jobs[job.id] = (client_id, copy_job(job))
            return CreateStoredJobOutcome(copy_job(job), False)

    def get(self, *, client_id, job_id):
        with self._lock:
            owner, job = self._jobs.get(job_id, (None, None))
            return copy_job(job) if owner == client_id else None

    def list_jobs(self, *, client_id, status=None, operation=None, limit=20, offset=0):
        with self._lock:
            found = [
                job
                for owner, job in reversed(list(self._jobs.values()))
                if owner == client_id
                and status in (None, job.status)
                and operation in (None, job.operation)
            ]
            page = tuple(copy_job(job) for job in found[offset : offset + limit])
            return StoredJobPage(page, len(found))

    def save_transition(self, *, job, expected_status):
        with self._lock:
            owner, stored = self._jobs[job.id]
            if stored.status != expected_status:
                raise ConcurrentJobUpdateError(job.id)
            self._jobs[job.id] = (owner, copy_job(job))
            self.saved.append(job.status)

    def list_unfinished(self):
        with self._lock:
            return tuple(
                copy_job(job)
                for _, job in self._jobs.values()
                if job.status in (JobStatus.CREATED, JobStatus.RUNNING)
            )
