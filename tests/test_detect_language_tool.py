
from core.tools.contract import ToolInput
from core.tools.detect_language import DetectLanguageTool


class FakeLanguageDetector:
    def __init__(self):
        self.received_text = None

    def detect(self, text: str) -> dict[str, str | float]:
        self.received_text = text
        return {"language": "en", "confidence": 95.0}


def test_detect_language_tool_returns_result(tmp_path):
    document = tmp_path / "example.txt"
    document.write_text("Hello world", encoding="utf-8")

    from core.tools.document_reader import LocalDocumentReader

    reader = LocalDocumentReader(tmp_path)
    detector = FakeLanguageDetector()
    tool = DetectLanguageTool(reader, detector)

    tool_input = ToolInput(
        job_id="test-job",
        document_ref="example.txt",
        filename="example.txt",
        media_type="text/plain",
        options={},
    )

    result = tool.execute(tool_input)

    assert result.ok is True
    assert result.data == {
        "language": "en",
        "confidence": 95.0,
    }
    assert detector.received_text == "Hello world"


def test_detect_language_tool_limits_text_to_5000_chars(tmp_path):
    document = tmp_path / "long.txt"
    document.write_text("A" * 6000, encoding="utf-8")

    from core.tools.document_reader import LocalDocumentReader

    reader = LocalDocumentReader(tmp_path)
    detector = FakeLanguageDetector()
    tool = DetectLanguageTool(reader, detector)

    tool_input = ToolInput(
        job_id="test-job",
        document_ref="long.txt",
        filename="long.txt",
        media_type="text/plain",
        options={},
    )

    result = tool.execute(tool_input)

    assert result.ok is True
    assert detector.received_text == "A" * 5000
