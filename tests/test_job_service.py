from concurrent.futures import ThreadPoolExecutor

import pytest

from core.job import JobStatus
from services.contracts import CreateJobCommand, ServiceError
from services.job_service import MAX_FILE_SIZE, JobService, request_hash
from services.storage import LocalDocumentStorage
from tests.fake_repository import FakeJobRepository


@pytest.fixture
def env(tmp_path):
    repository = FakeJobRepository()
    storage = LocalDocumentStorage(tmp_path)
    queued = []
    service = JobService(repository, storage, queued.append)
    return service, repository, queued, tmp_path / "documents"


def command(**changes):
    values = {
        "client_id": "alice",
        "operation": "extract_text",
        "filename": "a.txt",
        "media_type": "text/plain",
        "content": b"hello world",
        "idempotency_key": None,
    }
    values.update(changes)
    return CreateJobCommand(**values)


def test_create_stores_document_and_queues_job(env):
    service, _, queued, documents = env

    outcome = service.create_job(command())

    assert outcome.replayed is False
    assert outcome.job.status == JobStatus.CREATED
    assert [job.id for job in queued] == [outcome.job.id]
    [stored] = documents.iterdir()
    assert stored.read_bytes() == b"hello world"
    assert queued[0].document_ref == f"documents/{stored.name}"


def test_filename_is_never_used_as_path(env):
    service, _, queued, documents = env

    service.create_job(command(filename="../../etc/passwd"))

    assert queued[0].document_ref.startswith("documents/")
    assert len(list(documents.iterdir())) == 1


def test_repeat_returns_same_job_without_second_run_or_file(env):
    service, _, queued, documents = env

    first = service.create_job(command(idempotency_key="k"))
    second = service.create_job(command(idempotency_key="k", filename="other.txt"))

    assert second.replayed is True
    assert second.job.id == first.job.id
    assert len(queued) == 1
    assert len(list(documents.iterdir())) == 1


def test_repeat_returns_failed_job_too(env):
    service, repository, queued, _ = env
    first = service.create_job(command(idempotency_key="k"))
    job = queued[0]
    job.start()
    repository.save_transition(job=job, expected_status=JobStatus.CREATED)
    job.fail({"code": "WORKER_INTERRUPTED", "message": "m", "details": []})
    repository.save_transition(job=job, expected_status=JobStatus.RUNNING)

    second = service.create_job(command(idempotency_key="k"))

    assert second.replayed and second.job.id == first.job.id
    assert second.job.status == JobStatus.FAILED
    assert len(queued) == 1


@pytest.mark.parametrize(
    "changes", [{"content": b"other"}, {"operation": "text_statistics"}]
)
def test_same_key_with_other_request_conflicts(env, changes):
    service, _, queued, documents = env
    service.create_job(command(idempotency_key="k"))

    with pytest.raises(ServiceError) as error:
        service.create_job(command(idempotency_key="k", **changes))

    assert error.value.code == "IDEMPOTENCY_KEY_CONFLICT"
    assert len(queued) == 1
    assert len(list(documents.iterdir())) == 1


def test_keys_are_isolated_between_clients(env):
    service, _, queued, _ = env

    a = service.create_job(command(idempotency_key="k"))
    b = service.create_job(command(idempotency_key="k", client_id="bob"))

    assert a.job.id != b.job.id and not b.replayed
    assert len(queued) == 2


def test_concurrent_repeats_create_one_job(env):
    service, _, queued, documents = env

    with ThreadPoolExecutor(8) as pool:
        outcomes = list(
            pool.map(
                lambda _: service.create_job(command(idempotency_key="k")), range(16)
            )
        )

    assert len({o.job.id for o in outcomes}) == 1
    assert len(queued) == 1
    assert len(list(documents.iterdir())) == 1


def test_without_key_every_request_is_a_new_job(env):
    service, _, queued, _ = env

    assert service.create_job(command()).job.id != service.create_job(command()).job.id
    assert len(queued) == 2


def test_request_hash_separates_operation_and_content():
    assert request_hash("ab", b"c") != request_hash("a", b"bc")


@pytest.mark.parametrize(
    "changes, code, field",
    [
        ({"operation": "ocr"}, "VALIDATION_ERROR", "operation"),
        ({"filename": ""}, "VALIDATION_ERROR", "file"),
        ({"client_id": ""}, "VALIDATION_ERROR", "client_id"),
        ({"idempotency_key": ""}, "VALIDATION_ERROR", "Idempotency-Key"),
        ({"idempotency_key": "a b"}, "VALIDATION_ERROR", "Idempotency-Key"),
        ({"idempotency_key": "k" * 256}, "VALIDATION_ERROR", "Idempotency-Key"),
        ({"content": b"a" * (MAX_FILE_SIZE + 1)}, "FILE_TOO_LARGE", "file"),
        ({"media_type": "image/png"}, "UNSUPPORTED_FORMAT", "file"),
        ({"media_type": "application/pdf"}, "UNSUPPORTED_FORMAT", "file"),
        ({"content": b"\xff\xfe\x00"}, "UNSUPPORTED_FORMAT", "file"),
        ({"content": b"a\x00b"}, "UNSUPPORTED_FORMAT", "file"),
    ],
)
def test_invalid_input_creates_nothing(env, changes, code, field):
    service, _, queued, documents = env

    with pytest.raises(ServiceError) as error:
        service.create_job(command(**changes))

    assert error.value.code == code
    assert error.value.details[0].field == field
    assert queued == [] and list(documents.iterdir()) == []
    assert service.list_jobs(client_id="alice").total == 0


def test_file_of_exactly_maximum_size_is_accepted(env):
    service = env[0]

    assert service.create_job(command(content=b"a" * MAX_FILE_SIZE)).job.id


def test_media_type_parameters_are_ignored(env):
    service, _, queued, _ = env

    service.create_job(command(media_type="Text/Plain; charset=utf-8"))

    assert queued[0].media_type == "text/plain"


def test_repository_failure_removes_document(env):
    service, repository, queued, documents = env

    def broken(**_):
        raise RuntimeError("db is down")

    repository.create_or_get = broken

    with pytest.raises(RuntimeError):
        service.create_job(command())
    assert queued == [] and list(documents.iterdir()) == []


def test_queue_failure_keeps_committed_job(tmp_path):
    def broken(job):
        raise RuntimeError("queue")

    service = JobService(FakeJobRepository(), LocalDocumentStorage(tmp_path), broken)

    outcome = service.create_job(command())

    assert service.get_job(client_id="alice", job_id=outcome.job.id)


def test_foreign_and_missing_job_look_the_same(env):
    service = env[0]
    job_id = service.create_job(command()).job.id
    errors = []

    for client, wanted in [("bob", job_id), ("alice", "missing")]:
        with pytest.raises(ServiceError) as error:
            service.get_job(client_id=client, job_id=wanted)
        errors.append((error.value.code, error.value.message, error.value.details))

    assert errors[0] == errors[1]
    assert errors[0][0] == "JOB_NOT_FOUND"


def test_history_is_filtered_and_paginated(env):
    service = env[0]
    ids = [service.create_job(command()).job.id for _ in range(3)]
    service.create_job(command(operation="text_statistics"))
    service.create_job(command(client_id="bob"))

    page = service.list_jobs(
        client_id="alice", operation="extract_text", limit=2, offset=1
    )

    assert page.total == 3 and (page.limit, page.offset) == (2, 1)
    assert [job.id for job in page.items] == [ids[1], ids[0]]


@pytest.mark.parametrize(
    "arguments",
    [{"limit": 0}, {"limit": 101}, {"offset": -1}, {"operation": "x"}, {"status": "x"}],
)
def test_history_rejects_bad_arguments(env, arguments):
    with pytest.raises(ServiceError) as error:
        env[0].list_jobs(client_id="alice", **arguments)

    assert error.value.code == "VALIDATION_ERROR"
