
"""Tests for LanguageDetectionAdapter."""

from integrations.language_adapter import LanguageDetectionAdapter


class FakeLanguageClient:
    def __init__(self, payload: object) -> None:
        self.payload = payload
        self.received_text: str | None = None

    def detect_raw(self, text: str) -> object:
        self.received_text = text
        return self.payload


def test_adapter_returns_normalized_result():
    client = FakeLanguageClient(
        [{"language": "en", "confidence": 95}]
    )
    adapter = LanguageDetectionAdapter(client)

    result = adapter.detect("Hello world")

    assert result == {
        "language": "en",
        "confidence": 95.0,
    }
    assert client.received_text == "Hello world"
