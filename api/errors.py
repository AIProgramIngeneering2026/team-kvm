
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException

from services.contracts import ServiceError


ERROR_STATUSES = {
    "ADVICE_UNAVAILABLE": 503,
    "ADVICE_NOT_FOUND": 404,
    "JOB_NOT_FINISHED": 409,
    "ADVICE_UNSUPPORTED_OPERATION": 409,
    "ADVICE_DECISION_CONFLICT": 409,
    "ADVICE_INVALID_RESPONSE": 502,
    "ADVICE_TIMEOUT": 504,
    "UNAUTHORIZED": 401,
    "JOB_NOT_FOUND": 404,
    "VALIDATION_ERROR": 400,
    "UNKNOWN_OPERATION": 400,
    "IDEMPOTENCY_KEY_CONFLICT": 409,
    "FILE_TOO_LARGE": 413,
    "UNSUPPORTED_FORMAT": 415,
}


def error_response(
    status_code: int,
    code: str,
    message: str,
    details: list[dict] | None = None,
) -> JSONResponse:
    """Формирует единый JSON-ответ об ошибке."""

    return JSONResponse(
        status_code=status_code,
        content={
            "error": {
                "code": code,
                "message": message,
                "details": details if details is not None else [],
            }
        },
    )


def register_exception_handlers(app: FastAPI) -> None:
    """Регистрирует обработчики ошибок приложения."""

    @app.exception_handler(ServiceError)
    async def service_error_handler(
        request: Request,
        exc: ServiceError,
    ):
        status = ERROR_STATUSES.get(exc.code, 500)

        if status == 500:
            return error_response(
                500,
                "INTERNAL_ERROR",
                "Internal server error.",
            )

        return error_response(
            status,
            exc.code,
            exc.message,
            [
                {"field": detail.field, "issue": detail.issue}
                for detail in exc.details
            ],
        )

    @app.exception_handler(RequestValidationError)
    async def validation_error_handler(
        request: Request,
        exc: RequestValidationError,
    ):
        details = []

        for error in exc.errors():
            field = ".".join(
                str(part)
                for part in error["loc"]
                if part not in ("body", "query", "path", "header")
            )

            details.append({
                "field": field or "request",
                "issue": error["msg"],
            })

        return error_response(
            400,
            "VALIDATION_ERROR",
            "The request contains invalid fields.",
            details,
        )

    @app.exception_handler(HTTPException)
    async def http_error_handler(
        request: Request,
        exc: HTTPException,
    ):
        return error_response(
            exc.status_code,
            "HTTP_ERROR",
            "The requested operation is unavailable.",
        )

    @app.exception_handler(Exception)
    async def unexpected_error_handler(
        request: Request,
        exc: Exception,
    ):
        return error_response(
            500,
            "INTERNAL_ERROR",
            "Internal server error.",
        )
