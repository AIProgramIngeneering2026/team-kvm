
import json
import os

from fastapi import Depends, Request
from fastapi.security import APIKeyHeader

from services.contracts import (
    ErrorDetail,
    JobServicePort,
    ServiceError,
)


api_key_header = APIKeyHeader(
    name="X-API-Key",
    scheme_name="ApiKeyAuth",
    auto_error=False,
)


def get_client_id(
    api_key: str | None = Depends(api_key_header),
) -> str:
    """Проверяет API-ключ и возвращает идентификатор клиента."""

    if not api_key:
        raise ServiceError(
            code="UNAUTHORIZED",
            message="A valid X-API-Key header is required.",
            details=(
                ErrorDetail("X-API-Key", "Header is missing or invalid."),
            ),
        )

    # В учебном MVP ключи задаются через переменную окружения.
    # Формат: {"секретный-ключ": "client_id"}.
    try:
        clients = json.loads(
            os.environ.get("API_CLIENT_KEYS_JSON", "{}")
        )
    except json.JSONDecodeError as exc:
        raise RuntimeError("Invalid API_CLIENT_KEYS_JSON configuration") from exc

    if not isinstance(clients, dict):
        raise RuntimeError("API_CLIENT_KEYS_JSON must contain an object")

    client_id = clients.get(api_key)

    if not isinstance(client_id, str) or not client_id:
        raise ServiceError(
            code="UNAUTHORIZED",
            message="A valid X-API-Key header is required.",
            details=(
                ErrorDetail("X-API-Key", "Header is missing or invalid."),
            ),
        )

    return client_id


def get_job_service(request: Request) -> JobServicePort:
    """Get real JobService built at FastAPI startup."""
    service = getattr(request.app.state, "job_service", None)
    if service is None:
        raise RuntimeError("JobService is not configured")
    return service
