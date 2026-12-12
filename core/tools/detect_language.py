
"""DetectLanguageTool: detect document language via external adapter."""

from typing import Protocol

from core.tools.contract import ToolInput, ToolResult
from core.tools.document_reader import DocumentReader, read_for_tool
from integrations.language_contract import LanguageIntegrationError


MAX_DETECTION_CHARS = 5000


class LanguageDetector(Protocol):
    def detect(self, text: str) -> dict[str, str | float]:
        """Detect language and return normalized data."""
        ...


class DetectLanguageTool:
    name = "detect_language"

    def __init__(
        self,
        reader: DocumentReader,
        detector: LanguageDetector,
    ) -> None:
        self._reader = reader
        self._detector = detector

    def execute(self, input: ToolInput) -> ToolResult:
        document = read_for_tool(self._reader, input)

        if isinstance(document, ToolResult):
            return document

        text = document.text[:MAX_DETECTION_CHARS]

        try:
            result = self._detector.detect(text)
        except LanguageIntegrationError as exc:
            return ToolResult.failure(
                code=exc.code,
                message=exc.message,
            )

        return ToolResult.success(result)
