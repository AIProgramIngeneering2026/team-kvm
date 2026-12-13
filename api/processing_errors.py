"""Безопасное публичное представление ошибок обработки документов.

Сообщения, сохранённые Job/Tool/Dispatcher, могут содержать текст
исключений и внутренние пути. Этот модуль НЕ возвращает их клиенту
без проверки по явному списку разрешённых значений.
"""

from collections.abc import Mapping
from typing import Any


PROCESSING_ERROR_MESSAGES = {
    "DOCUMENT_CORRUPTED": "The document is damaged or cannot be parsed.",
    "TEXT_NOT_FOUND": "The document contains no extractable text.",
    "DOCUMENT_READ_FAILED": "The document could not be read.",
    "WORKER_INTERRUPTED": "Document processing was interrupted.",
    "INTERNAL_ERROR": "Document processing failed.",
    "PROCESSING_TIMEOUT": "Document processing timed out.",
    "EXTERNAL_CONTRACT_ERROR": "External language service returned an invalid response.",
    "EXTERNAL_TIMEOUT": "External language service timed out.",
    "EXTERNAL_UNAVAILABLE": "External language service is unavailable.",
}

SAFE_STORED_MESSAGES = {
    "DOCUMENT_CORRUPTED": frozenset({
        "The PDF document has no pages.",
        "The PDF document is damaged or cannot be parsed.",
    }),
    "TEXT_NOT_FOUND": frozenset({
        "The document contains no extractable text.",
    }),
    "DOCUMENT_READ_FAILED": frozenset({
        "The PDF document is password-protected.",
    }),
    "WORKER_INTERRUPTED": frozenset({
        "Job execution was interrupted by a server restart.",
    }),
    "INTERNAL_ERROR": frozenset(),
    "PROCESSING_TIMEOUT": frozenset(),
}

SAFE_ERROR_DETAILS: dict[str, frozenset[tuple[str, str]]] = {
    "DOCUMENT_CORRUPTED": frozenset({
        ("file", "The PDF document is damaged or cannot be parsed."),
    }),
    "TEXT_NOT_FOUND": frozenset({
        ("file", "The document contains no extractable text."),
    }),
}


def public_processing_error(stored: Any) -> dict[str, Any]:
    """Очищает произвольную сохранённую ошибку перед отправкой по HTTP."""
    raw = stored if isinstance(stored, Mapping) else {}
    code = raw.get("code")
    if not isinstance(code, str) or code not in PROCESSING_ERROR_MESSAGES:
        code = "INTERNAL_ERROR"

    stored_message = raw.get("message")
    message = PROCESSING_ERROR_MESSAGES[code]
    if (
        isinstance(stored_message, str)
        and stored_message in SAFE_STORED_MESSAGES.get(code, frozenset())
    ):
        message = stored_message

    safe_pairs = SAFE_ERROR_DETAILS.get(code, frozenset())
    details: list[dict[str, str]] = []
    raw_details = raw.get("details")
    if isinstance(raw_details, (list, tuple)):
        for item in raw_details:
            if not isinstance(item, Mapping):
                continue
            field, issue = item.get("field"), item.get("issue")
            if (
                isinstance(field, str)
                and isinstance(issue, str)
                and (field, issue) in safe_pairs
            ):
                details.append({"field": field, "issue": issue})

    return {"code": code, "message": message, "details": details}
