"""HTTP contract checks for the LibreTranslate `POST /detect` operation (P6, 6.2).

The external response is accepted only when it satisfies the agreed
contract: HTTP status 200 and media type `application/json`
(`application/json; charset=utf-8` is allowed). Any violation raises
`LanguageIntegrationError` with a safe, provider-independent code.
"""

from __future__ import annotations


class LanguageIntegrationError(Exception):
    """Error of the external language-detection integration.

    Attributes:
        code: safe error code for the Job (`EXTERNAL_UNAVAILABLE` or
            `EXTERNAL_CONTRACT_ERROR`).
        message: description safe to store and show (no internal URLs,
            keys, exceptions or document contents).
        retryable: whether the operation may be retried within the
            remaining time budget.
    """

    def __init__(self, code: str, message: str, retryable: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable


RETRYABLE_STATUSES = frozenset({502, 503, 504})

EXPECTED_MEDIA_TYPE = "application/json"


def require_detect_http_contract(status_code: int, content_type: str | None) -> None:
    """Validate status and Content-Type of a LibreTranslate response.

    Returns None when the response satisfies the contract, otherwise
    raises LanguageIntegrationError.

    The status is checked first, then Content-Type. Statuses 502/503/504
    yield EXTERNAL_UNAVAILABLE with retryable=True; any other non-200
    status yields EXTERNAL_UNAVAILABLE with retryable=False. A wrong
    Content-Type on a 200 response yields EXTERNAL_CONTRACT_ERROR with
    retryable=False.
    """
    if status_code != 200:
        retryable = status_code in RETRYABLE_STATUSES
        raise LanguageIntegrationError(
            "EXTERNAL_UNAVAILABLE",
            f"Language detection service returned HTTP status {status_code}.",
            retryable=retryable,
        )

    media_type = (content_type or "").split(";", 1)[0].strip().lower()
    if media_type != EXPECTED_MEDIA_TYPE:
        raise LanguageIntegrationError(
            "EXTERNAL_CONTRACT_ERROR",
            "Language detection service returned an unexpected Content-Type.",
            retryable=False,
        )
