
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, File, Form, Header, Response, UploadFile, Query
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from api.processing_errors import public_processing_error
from services.observability import log_event

from api.dependencies import get_client_id, get_job_service
from api.schemas import (
    JobResponse,
    JobHistoryResponse,
    ErrorResponse,
    JobResultResponse,
    ResultPendingResponse,
)
from api.errors import error_response
from services.contracts import (
    JobServicePort,
    CreateJobCommand,
    ServiceError,
)
from core.job import JobStatus


router = APIRouter(
    prefix="/jobs",
    tags=["Jobs"],
)


MAX_FILE_SIZE = 10 * 1024 * 1024



@router.post(
    "",
    response_model=JobResponse,
    status_code=202,
    operation_id="createJob",
    responses={
        200: {
            "model": JobResponse,
            "description": "Возвращено ранее созданное задание.",
            "headers": {
                "Idempotency-Replayed": {
                    "description": "True для повтора существующего задания.",
                    "schema": {"type": "boolean", "const": True},
                },
            },
        },
        400: {
            "model": ErrorResponse,
            "description": "Некорректные данные запроса.",
        },
        401: {
            "model": ErrorResponse,
            "description": "Отсутствует или неверен X-API-Key.",
        },
        409: {
            "model": ErrorResponse,
            "description": "Конфликт ключа идемпотентности.",
        },
        413: {
            "model": ErrorResponse,
            "description": "Размер файла превышает 10 МиБ.",
        },
        415: {
            "model": ErrorResponse,
            "description": "Неподдерживаемый формат документа.",
        },
    },
)
async def create_job(
    response: Response,
    file: UploadFile = File(...),
    operation: Literal["extract_text", "text_statistics", "detect_language"] = Form(...),
    idempotency_key: str | None = Header(
        default=None,
        alias="Idempotency-Key",
        min_length=1,
        max_length=255,
        pattern=r"^[\x21-\x7E]+$",
    ),
    client_id: str = Depends(get_client_id),
    job_service: JobServicePort = Depends(get_job_service),
) -> JobResponse:
    """Создать задание на обработку документа."""

    allowed_types = {"application/pdf", "text/plain"}

    if file.content_type not in allowed_types:
        raise ServiceError(
            code="UNSUPPORTED_FORMAT",
            message="Only PDF and UTF-8 TXT files are supported.",
        )

    content = await file.read(MAX_FILE_SIZE + 1)

    if len(content) > MAX_FILE_SIZE:
        raise ServiceError(
            code="FILE_TOO_LARGE",
            message="The uploaded file exceeds the maximum allowed size.",
        )

    command = CreateJobCommand(
        client_id=client_id,
        operation=operation,
        filename=file.filename or "document",
        media_type=file.content_type,
        content=content,
        idempotency_key=idempotency_key,
    )

    outcome = await run_in_threadpool(job_service.create_job, command)

    if outcome.replayed:
        response.status_code = 200
        response.headers["Idempotency-Replayed"] = "true"

    log_event(
        "job.replayed" if outcome.replayed else "job.created",
        job_id=outcome.job.id,
        operation=outcome.job.operation,
        outcome="replayed" if outcome.replayed else "created",
    )

    return JobResponse.model_validate(outcome.job)


@router.get(
    "",
    response_model=JobHistoryResponse,
    operation_id="listJobs",
    responses={
        400: {
            "model": ErrorResponse,
            "description": "Некорректные параметры фильтрации или пагинации.",
        },
        401: {
            "model": ErrorResponse,
            "description": "Отсутствует или неверен X-API-Key.",
        },
    },
)
def list_jobs(
    status: JobStatus | None = None,
    operation: Literal["extract_text", "text_statistics", "detect_language"] | None = None,
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    client_id: str = Depends(get_client_id),
    job_service: JobServicePort = Depends(get_job_service),
) -> JobHistoryResponse:
    """Получить историю заданий текущего клиента."""

    page = job_service.list_jobs(
        client_id=client_id,
        status=status,
        operation=operation,
        limit=limit,
        offset=offset,
    )

    return JobHistoryResponse(
        items=[
            JobResponse.model_validate(job)
            for job in page.items
        ],
        limit=page.limit,
        offset=page.offset,
        total=page.total,
    )


@router.get(
    "/{job_id}",
    response_model=JobResponse,
    operation_id="getJob",
    responses={
        400: {
            "model": ErrorResponse,
            "description": "Некорректный UUID задания.",
        },
        401: {
            "model": ErrorResponse,
            "description": "Отсутствует или неверен X-API-Key.",
        },
        404: {
            "model": ErrorResponse,
            "description": "Задание не найдено или принадлежит другому клиенту.",
        },
    },
)
def get_job(
    job_id: UUID,
    client_id: str = Depends(get_client_id),
    job_service: JobServicePort = Depends(get_job_service),
) -> JobResponse:
    """Получить состояние и информацию о задании."""

    job = job_service.get_job(
        client_id=client_id,
        job_id=str(job_id),
    )

    log_event(
        "job.status_requested",
        job_id=job.id,
        operation=job.operation,
        outcome=job.status.value,
    )

    return JobResponse.model_validate(job)


@router.get(
    "/{job_id}/result",
    response_model=JobResultResponse,
    operation_id="getJobResult",
    responses={
        202: {
            "model": ResultPendingResponse,
            "description": "Задание ещё не завершено.",
        },
        400: {
            "model": ErrorResponse,
            "description": "Некорректный UUID задания.",
        },
        401: {
            "model": ErrorResponse,
            "description": "Отсутствует или неверен X-API-Key.",
        },
        404: {
            "model": ErrorResponse,
            "description": "Задание не найдено или принадлежит другому клиенту.",
        },
        409: {
            "model": ErrorResponse,
            "description": "Обработка задания завершилась с ошибкой.",
        },
    },
)
def get_job_result(
    job_id: UUID,
    client_id: str = Depends(get_client_id),
    job_service: JobServicePort = Depends(get_job_service),
) -> JobResultResponse | JSONResponse:
    """Получить результат обработки задания."""

    job = job_service.get_job(
        client_id=client_id,
        job_id=str(job_id),
    )

    log_event(
        "job.result_requested",
        job_id=job.id,
        operation=job.operation,
        outcome=job.status.value,
    )

    if job.status == JobStatus.DONE:
        if job.result is None:
            raise ServiceError(
                "INTERNAL_ERROR",
                "Document processing result is unavailable.",
            )

        return JobResultResponse(
            job_id=job.id,
            status="done",
            operation=job.operation,
            result=job.result,
        )

    if job.status in (JobStatus.CREATED, JobStatus.RUNNING):
        pending = ResultPendingResponse(
            job_id=job.id,
            status=job.status.value,
            message="The Job has not completed yet. Try again later.",
        )

        return JSONResponse(
            status_code=202,
            content=pending.model_dump(mode="json"),
        )

    if job.status == JobStatus.FAILED:
        safe_error = public_processing_error(job.error)
        return error_response(
            status_code=409,
            code=safe_error["code"],
            message=safe_error["message"],
            details=safe_error["details"],
        )

    raise ServiceError(
        "INTERNAL_ERROR",
        "Unexpected Job status.",
    )