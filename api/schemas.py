
from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from core.job import JobStatus
from api.processing_errors import public_processing_error


class ErrorDetailResponse(BaseModel):
    field: str
    issue: str


class ProcessingErrorResponse(BaseModel):
    """Публичная ошибка обработки из ограниченного набора кодов P2."""

    model_config = ConfigDict(extra="forbid")

    code: Literal[
        "DOCUMENT_CORRUPTED",
        "TEXT_NOT_FOUND",
        "DOCUMENT_READ_FAILED",
        "WORKER_INTERRUPTED",
        "INTERNAL_ERROR",
        "PROCESSING_TIMEOUT",
        "EXTERNAL_CONTRACT_ERROR",
        "EXTERNAL_TIMEOUT",
        "EXTERNAL_UNAVAILABLE",
    ]
    message: str
    details: list[ErrorDetailResponse]


class JobResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    operation: Literal["extract_text", "text_statistics", "detect_language"]
    status: JobStatus
    filename: str
    created_at: datetime
    updated_at: datetime
    error: ProcessingErrorResponse | None

    @field_validator("error", mode="before")
    @classmethod
    def sanitize_error(cls, value):
        if value is None or isinstance(value, ProcessingErrorResponse):
            return value
        return public_processing_error(value)


class ErrorBody(BaseModel):
    code: str
    message: str
    details: list[ErrorDetailResponse]


class ErrorResponse(BaseModel):
    error: ErrorBody


class JobHistoryResponse(BaseModel):
    items: list[JobResponse]
    limit: int = Field(ge=1, le=100)
    offset: int = Field(ge=0)
    total: int = Field(ge=0)


class ExtractTextDataResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str
    page_count: int | None = Field(ge=1)
    format: Literal["pdf", "txt"]


class TextStatisticsDataResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    word_count: int = Field(ge=0)
    character_count: int = Field(ge=0)
    page_count: int | None = Field(ge=1)


class DetectLanguageDataResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    language: str = Field(min_length=1)
    confidence: float = Field(ge=0, le=100, allow_inf_nan=False)


class JobResultResponse(BaseModel):
    """Результат успешно выполненного задания."""

    job_id: UUID
    status: Literal["done"]
    operation: Literal["extract_text", "text_statistics", "detect_language"]
    result: (
        ExtractTextDataResponse
        | TextStatisticsDataResponse
        | DetectLanguageDataResponse
    )

    @model_validator(mode="after")
    def validate_result_operation(self):
        """Проверяет соответствие результата выбранной операции."""

        if self.operation == "extract_text":
            if not isinstance(self.result, ExtractTextDataResponse):
                raise ValueError(
                    "Operation extract_text requires ExtractTextDataResponse."
                )

        if self.operation == "text_statistics":
            if not isinstance(self.result, TextStatisticsDataResponse):
                raise ValueError(
                    "Operation text_statistics requires TextStatisticsDataResponse."
                )

        if self.operation == "detect_language":
            if not isinstance(self.result, DetectLanguageDataResponse):
                raise ValueError(
                    "Operation detect_language requires DetectLanguageDataResponse."
                )

        return self


class ResultPendingResponse(BaseModel):
    job_id: UUID
    status: Literal["created", "running"]
    message: str