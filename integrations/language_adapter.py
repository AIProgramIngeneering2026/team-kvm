
"""Adapter between LibreTranslate HTTP client and language detection tool."""

from typing import Protocol

from integrations.language_payload import parse_detect_payload


class LanguageDetectionClient(Protocol):
    """Contract for the external language detection client."""

    def detect_raw(self, text: str) -> object:
        """Return the raw decoded response payload."""
        ...


class LanguageDetectionAdapter:
    """Validate and normalize external language detection responses."""

    def __init__(self, client: LanguageDetectionClient) -> None:
        self._client = client

    def detect(self, text: str) -> dict[str, str | float]:
        payload = self._client.detect_raw(text)
        return parse_detect_payload(payload)
