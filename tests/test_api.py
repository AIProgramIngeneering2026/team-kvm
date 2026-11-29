
from datetime import datetime, timezone
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from api.dependencies import get_job_service
from api.main import create_app
from api.schemas import TextStatisticsDataResponse, JobResultResponse
from core.job import JobStatus
from services.contracts import JobSnapshot, ServiceError, CreateJobOutcome, JobPage
from dataclasses import replace
from pydantic import ValidationError


class FakeJobService:
    """Поддельный сервис для проверки HTTP-слоя."""

    def __init__(self):
        now = datetime.now(timezone.utc)

        self.replayed = False
        self.create_error = None
        self.last_command = None

        self.job = JobSnapshot(
            id=str(uuid4()),
            operation="text_statistics",
            status=JobStatus.DONE,
            filename="report.txt",
            created_at=now,
            updated_at=now,
            error=None,
            result={
                "word_count": 10,
                "character_count": 50,
                "page_count": None,
            },
        )

    def get_job(self, *, client_id: str, job_id: str):
        if client_id != "client_a" or job_id != self.job.id:
            raise ServiceError(
                "JOB_NOT_FOUND",
                "Job was not found.",
            )

        return self.job

    def create_job(self, command):
        """Имитирует создание Job или ошибку сервиса."""

        self.last_command = command

        if self.create_error is not None:
            raise self.create_error

        created_job = replace(
            self.job,
            operation=command.operation,
            filename=command.filename,
            status=JobStatus.CREATED,
            result=None,
            error=None,
        )

        return CreateJobOutcome(
            job=created_job,
            replayed=self.replayed,
        )

    def list_jobs(
        self,
        *,
        client_id: str,
        status: JobStatus | None = None,
        operation: str | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> JobPage:
        """Имитирует получение заданий для тестирования API."""

        self.last_list_params = {
            "client_id": client_id,
            "status": status,
            "operation": operation,
            "limit": limit,
            "offset": offset,
        }

        jobs = []

        if client_id == "client_a":
            if status is None or status == self.job.status:
                if operation is None or operation == self.job.operation:
                    jobs.append(self.job)

        return JobPage(
            items=tuple(jobs[offset:offset + limit]),
            limit=limit,
            offset=offset,
            total=len(jobs),
        )



@pytest.fixture
def api_client(monkeypatch):
    monkeypatch.setenv(
        "API_CLIENT_KEYS_JSON",
        '{"test-key-a":"client_a","test-key-b":"client_b"}',
    )

    fake_service = FakeJobService()

    app = create_app(enable_services=False)
    app.dependency_overrides[get_job_service] = lambda: fake_service

    try:
        with TestClient(app) as client:
            yield client, fake_service
    finally:
        app.dependency_overrides.clear()


def test_get_job_success(api_client):
    client, service = api_client

    response = client.get(
        f"/api/v1/jobs/{service.job.id}",
        headers={"X-API-Key": "test-key-a"},
    )

    assert response.status_code == 200
    assert response.json()["status"] == "done"
    assert response.json()["filename"] == "report.txt"

    # Обычный GET не должен возвращать результат обработки.
    assert "result" not in response.json()


def test_get_job_without_api_key(api_client):
    client, service = api_client

    response = client.get(
        f"/api/v1/jobs/{service.job.id}"
    )

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "UNAUTHORIZED"


def test_get_another_clients_job(api_client):
    client, service = api_client

    response = client.get(
        f"/api/v1/jobs/{service.job.id}",
        headers={"X-API-Key": "test-key-b"},
    )

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "JOB_NOT_FOUND"


def test_invalid_job_id(api_client):
    client, _ = api_client

    response = client.get(
        "/api/v1/jobs/not-a-uuid",
        headers={"X-API-Key": "test-key-a"},
    )

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "VALIDATION_ERROR"


def test_create_job_success(api_client):
    client, service = api_client

    response = client.post(
        "/api/v1/jobs",
        headers={
            "X-API-Key": "test-key-a",
            "Idempotency-Key": "request-123",
        },
        data={
            "operation": "text_statistics",
        },
        files={
            "file": ("report.txt", b"Hello world", "text/plain"),
        },
    )

    assert response.status_code == 202
    assert response.json()["filename"] == "report.txt"

    command = service.last_command

    assert command.client_id == "client_a"
    assert command.operation == "text_statistics"
    assert command.filename == "report.txt"
    assert command.content == b"Hello world"
    assert command.idempotency_key == "request-123"


def test_create_job_invalid_format(api_client):
    client, _ = api_client

    response = client.post(
        "/api/v1/jobs",
        headers={"X-API-Key": "test-key-a"},
        data={"operation": "extract_text"},
        files={
            "file": ("program.exe", b"binary data", "application/octet-stream"),
        },
    )

    assert response.status_code == 415
    assert response.json()["error"]["code"] == "UNSUPPORTED_FORMAT"


def test_list_jobs_success(api_client):
    client, service = api_client

    response = client.get(
        "/api/v1/jobs",
        headers={"X-API-Key": "test-key-a"},
        params={
            "status": "done",
            "limit": 5,
            "offset": 0,
        },
    )

    assert response.status_code == 200

    data = response.json()

    assert data["total"] == 1
    assert len(data["items"]) == 1
    assert data["items"][0]["status"] == "done"

    assert service.last_list_params["client_id"] == "client_a"
    assert service.last_list_params["limit"] == 5


def test_list_jobs_invalid_limit(api_client):
    client, _ = api_client

    response = client.get(
        "/api/v1/jobs",
        headers={"X-API-Key": "test-key-a"},
        params={"limit": 101},
    )

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "VALIDATION_ERROR"


def test_get_result_done(api_client):
    client, service = api_client

    response = client.get(
        f"/api/v1/jobs/{service.job.id}/result",
        headers={"X-API-Key": "test-key-a"},
    )

    assert response.status_code == 200

    data = response.json()

    assert data["status"] == "done"
    assert data["result"]["word_count"] == 10
    assert data["result"]["character_count"] == 50


def test_get_result_running(api_client):
    client, service = api_client

    service.job = replace(
        service.job,
        status=JobStatus.RUNNING,
        result=None,
    )

    response = client.get(
        f"/api/v1/jobs/{service.job.id}/result",
        headers={"X-API-Key": "test-key-a"},
    )

    assert response.status_code == 202
    assert response.json()["status"] == "running"
    assert "result" not in response.json()


def test_get_result_failed(api_client):
    client, service = api_client

    service.job = replace(
        service.job,
        status=JobStatus.FAILED,
        result=None,
        error={
            "code": "TEXT_NOT_FOUND",
            "message": "The document contains no extractable text.",
            "details": [],
        },
    )

    response = client.get(
        f"/api/v1/jobs/{service.job.id}/result",
        headers={"X-API-Key": "test-key-a"},
    )

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "TEXT_NOT_FOUND"


def test_create_job_replayed(api_client):
    """Повторное создание возвращает 200 и специальный заголовок."""

    client, service = api_client
    service.replayed = True

    response = client.post(
        "/api/v1/jobs",
        headers={
            "X-API-Key": "test-key-a",
            "Idempotency-Key": "request-123",
        },
        data={"operation": "extract_text"},
        files={"file": ("test.txt", b"Hello", "text/plain")},
    )

    assert response.status_code == 200
    assert response.headers["Idempotency-Replayed"] == "true"
    assert response.json()["id"] == service.job.id


def test_create_job_idempotency_conflict(api_client):
    """Конфликт ключа идемпотентности возвращает HTTP 409."""

    client, service = api_client

    service.create_error = ServiceError(
        "IDEMPOTENCY_KEY_CONFLICT",
        "This Idempotency-Key was already used for a different request.",
    )

    response = client.post(
        "/api/v1/jobs",
        headers={
            "X-API-Key": "test-key-a",
            "Idempotency-Key": "request-123",
        },
        data={"operation": "extract_text"},
        files={"file": ("test.txt", b"Hello", "text/plain")},
    )

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "IDEMPOTENCY_KEY_CONFLICT"


def test_create_job_file_too_large(api_client):
    """Файл больше 10 МиБ должен быть отклонён."""

    client, service = api_client
    content = b"a" * (10 * 1024 * 1024 + 1)

    response = client.post(
        "/api/v1/jobs",
        headers={"X-API-Key": "test-key-a"},
        data={"operation": "extract_text"},
        files={"file": ("big.txt", content, "text/plain")},
    )

    assert response.status_code == 413
    assert response.json()["error"]["code"] == "FILE_TOO_LARGE"
    assert service.last_command is None


def test_create_job_invalid_operation(api_client):
    """Неизвестную операцию нельзя передать в сервис."""

    client, service = api_client

    response = client.post(
        "/api/v1/jobs",
        headers={"X-API-Key": "test-key-a"},
        data={"operation": "delete_database"},
        files={"file": ("test.txt", b"Hello", "text/plain")},
    )

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "VALIDATION_ERROR"
    assert service.last_command is None


def test_create_job_invalid_idempotency_key(api_client):
    """Ключ с пробелами не соответствует контракту P2."""

    client, service = api_client

    response = client.post(
        "/api/v1/jobs",
        headers={
            "X-API-Key": "test-key-a",
            "Idempotency-Key": "bad key",
        },
        data={"operation": "extract_text"},
        files={"file": ("test.txt", b"Hello", "text/plain")},
    )

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "VALIDATION_ERROR"
    assert service.last_command is None


def test_create_job_without_auth(api_client):
    """Создать Job без X-API-Key нельзя."""

    client, service = api_client

    response = client.post(
        "/api/v1/jobs",
        data={"operation": "extract_text"},
        files={"file": ("test.txt", b"Hello", "text/plain")},
    )

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "UNAUTHORIZED"
    assert service.last_command is None


def test_get_result_extract_text(api_client):
    """API возвращает правильную структуру извлечённого текста."""

    client, service = api_client

    service.job = replace(
        service.job,
        operation="extract_text",
        result={
            "text": "Привет, мир!",
            "page_count": None,
            "format": "txt",
        },
    )

    response = client.get(
        f"/api/v1/jobs/{service.job.id}/result",
        headers={"X-API-Key": "test-key-a"},
    )

    assert response.status_code == 200

    data = response.json()

    assert data["operation"] == "extract_text"
    assert data["result"]["text"] == "Привет, мир!"
    assert data["result"]["page_count"] is None
    assert data["result"]["format"] == "txt"


def test_statistics_schema_rejects_invalid_data():
    """Статистика не может содержать отрицательные значения."""

    with pytest.raises(ValidationError):
        TextStatisticsDataResponse(
            word_count=-10,
            character_count=50,
            page_count=None,
        )


def test_result_rejects_wrong_operation_data():
    """Нельзя вернуть извлечённый текст вместо статистики."""

    with pytest.raises(ValidationError):
        JobResultResponse(
            job_id=uuid4(),
            status="done",
            operation="text_statistics",
            result={
                "text": "Hello world",
                "page_count": None,
                "format": "txt",
            },
        )


def test_result_accepts_correct_operation_data():
    """Корректный результат статистики проходит проверку."""

    result = JobResultResponse(
        job_id=uuid4(),
        status="done",
        operation="text_statistics",
        result={
            "word_count": 2,
            "character_count": 11,
            "page_count": None,
        },
    )

    assert result.operation == "text_statistics"
    assert result.result.word_count == 2


def test_get_result_another_clients_job(api_client):
    """Клиент не должен получать результат чужого задания."""

    client, service = api_client

    response = client.get(
        f"/api/v1/jobs/{service.job.id}/result",
        headers={"X-API-Key": "test-key-b"},
    )

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "JOB_NOT_FOUND"


def test_get_result_invalid_uuid(api_client):
    """Некорректный UUID должен обрабатываться единым форматом ошибки."""

    client, _ = api_client

    response = client.get(
        "/api/v1/jobs/not-a-uuid/result",
        headers={"X-API-Key": "test-key-a"},
    )

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "VALIDATION_ERROR"


def test_internal_error_does_not_expose_details(api_client):
    """Внутренняя ошибка не должна раскрывать путь к базе данных."""

    client, service = api_client

    secret = "C:\\private\\database.sqlite"

    service.create_error = RuntimeError(secret)

    # Отключаем проброс исключений в сам pytest,
    # чтобы проверить реальный HTTP-ответ сервера.
    with TestClient(client.app, raise_server_exceptions=False) as internal_client:
        response = internal_client.post(
            "/api/v1/jobs",
            headers={"X-API-Key": "test-key-a"},
            data={"operation": "extract_text"},
            files={
                "file": ("test.txt", b"Hello", "text/plain"),
            },
        )

    assert response.status_code == 500
    assert response.json()["error"]["code"] == "INTERNAL_ERROR"
    assert secret not in response.text
    assert "Traceback" not in response.text


def test_failed_job_hides_internal_error_on_get_and_list(api_client):
    """Статус и история не раскрывают ошибки Dispatcher/SQL."""
    client, service = api_client
    secret = r"C:\private\db\jobs.sqlite"
    service.job = replace(
        service.job,
        status=JobStatus.FAILED,
        result=None,
        error={
            "code": "INTERNAL_ERROR",
            "message": f"Tool raised an unexpected exception: {secret}",
            "details": [{"field": "database", "issue": secret}],
            "debug_path": secret,
        },
    )

    for path in (f"/api/v1/jobs/{service.job.id}", "/api/v1/jobs"):
        response = client.get(path, headers={"X-API-Key": "test-key-a"})
        assert response.status_code == 200
        assert secret not in response.text
        data = response.json()
        item = data if "error" in data else data["items"][0]
        assert item["error"] == {
            "code": "INTERNAL_ERROR",
            "message": "Document processing failed.",
            "details": [],
        }


def test_failed_result_hides_internal_error(api_client):
    """Ручка результата не отдаёт внутренний путь из сохранённого сообщения."""
    client, service = api_client
    secret = "/private/storage/secret-document.pdf"
    service.job = replace(
        service.job,
        status=JobStatus.FAILED,
        result=None,
        error={
            "code": "DOCUMENT_READ_FAILED",
            "message": f"Cannot read {secret}",
            "details": [{"field": "path", "issue": secret}],
        },
    )
    response = client.get(
        f"/api/v1/jobs/{service.job.id}/result",
        headers={"X-API-Key": "test-key-a"},
    )
    assert response.status_code == 409
    assert response.json()["error"] == {
        "code": "DOCUMENT_READ_FAILED",
        "message": "The document could not be read.",
        "details": [],
    }
    assert secret not in response.text


def test_failed_result_preserves_approved_public_message_and_detail(api_client):
    """Публичные сведения не теряются, но произвольные детали отсекаются."""
    client, service = api_client
    service.job = replace(
        service.job,
        status=JobStatus.FAILED,
        result=None,
        error={
            "code": "DOCUMENT_CORRUPTED",
            "message": "The PDF document has no pages.",
            "details": [
                {
                    "field": "file",
                    "issue": "The PDF document is damaged or cannot be parsed.",
                },
                {"field": "storage", "issue": "/private/uploads"},
            ],
        },
    )
    response = client.get(
        f"/api/v1/jobs/{service.job.id}/result",
        headers={"X-API-Key": "test-key-a"},
    )
    assert response.status_code == 409
    assert response.json()["error"] == {
        "code": "DOCUMENT_CORRUPTED",
        "message": "The PDF document has no pages.",
        "details": [
            {
                "field": "file",
                "issue": "The PDF document is damaged or cannot be parsed.",
            }
        ],
    }


def test_failed_job_with_unknown_error_code_is_safe(api_client):
    client, service = api_client
    service.job = replace(
        service.job,
        status=JobStatus.FAILED,
        result=None,
        error={"code": "DATABASE_BROKEN", "message": "private-key-123"},
    )
    response = client.get(
        f"/api/v1/jobs/{service.job.id}",
        headers={"X-API-Key": "test-key-a"},
    )
    assert response.status_code == 200
    assert response.json()["error"]["code"] == "INTERNAL_ERROR"
    assert "private-key-123" not in response.text


def test_idempotency_key_has_length_limit(api_client):
    client, service = api_client
    response = client.post(
        "/api/v1/jobs",
        headers={
            "X-API-Key": "test-key-a",
            "Idempotency-Key": "x" * 256,
        },
        data={"operation": "extract_text"},
        files={"file": ("test.txt", b"Hello", "text/plain")},
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "VALIDATION_ERROR"
    assert service.last_command is None
