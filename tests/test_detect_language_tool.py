import pytest

from core.tools.contract import ToolInput
from core.tools.detect_language import DetectLanguageTool
from core.tools.document_reader import LocalDocumentReader
from integrations.language_contract import LanguageIntegrationError


class FakeLanguageDetector:
    def __init__(self, error=None):
        self.received_text = None
        self.error = error

    def detect(self, text: str) -> dict[str, str | float]:
        self.received_text = text

        if self.error is not None:
            raise self.error

        return {"language": "en", "confidence": 95.0}


def make_tool_input(filename: str) -> ToolInput:
    return ToolInput(
        job_id="test-job",
        document_ref=filename,
        filename=filename,
        media_type="text/plain",
        options={},
    )


def test_detect_language_tool_returns_result(tmp_path):
    document = tmp_path / "example.txt"
    document.write_text("Hello world", encoding="utf-8")

    reader = LocalDocumentReader(tmp_path)
    detector = FakeLanguageDetector()
    tool = DetectLanguageTool(reader, detector)

    result = tool.execute(make_tool_input("example.txt"))

    assert result.ok is True
    assert result.data == {
        "language": "en",
        "confidence": 95.0,
    }
    assert detector.received_text == "Hello world"


def test_detect_language_tool_limits_text_to_5000_chars(tmp_path):
    document = tmp_path / "long.txt"
    document.write_text("A" * 6000, encoding="utf-8")

    reader = LocalDocumentReader(tmp_path)
    detector = FakeLanguageDetector()
    tool = DetectLanguageTool(reader, detector)

    result = tool.execute(make_tool_input("long.txt"))

    assert result.ok is True
    assert detector.received_text == "A" * 5000


@pytest.mark.parametrize(
    "error_code",
    [
        "EXTERNAL_CONTRACT_ERROR",
        "EXTERNAL_TIMEOUT",
        "EXTERNAL_UNAVAILABLE",
    ],
)
def test_detect_language_tool_handles_integration_error(
    tmp_path,
    error_code,
):
    document = tmp_path / "example.txt"
    document.write_text("Hello world", encoding="utf-8")

    reader = LocalDocumentReader(tmp_path)

    detector = FakeLanguageDetector(
        error=LanguageIntegrationError(
            code=error_code,
            message="Language detection failed.",
            retryable=False,
        ),
    )

    tool = DetectLanguageTool(reader, detector)

    result = tool.execute(make_tool_input("example.txt"))

    assert result.ok is False
    assert result.data is None
    assert result.error is not None
    assert result.error.code == error_code
    assert result.error.message == "Language detection failed."
    assert detector.received_text == "Hello world"


def test_detect_language_tool_does_not_call_detector_on_empty_document(
    tmp_path,
):
    document = tmp_path / "empty.txt"
    document.write_text("", encoding="utf-8")

    reader = LocalDocumentReader(tmp_path)
    detector = FakeLanguageDetector()
    tool = DetectLanguageTool(reader, detector)

    result = tool.execute(make_tool_input("empty.txt"))

    assert result.ok is False
    assert result.data is None
    assert result.error is not None
    assert result.error.code == "TEXT_NOT_FOUND"
    assert detector.received_text is None