
import math

import pytest

from integrations.language_payload import parse_detect_payload


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        (
            [{"language": "fr", "confidence": 90}],
            {"language": "fr", "confidence": 90.0},
        ),
        (
            [{"language": "en", "confidence": 0}],
            {"language": "en", "confidence": 0.0},
        ),
        (
            [{"language": "de", "confidence": 100}],
            {"language": "de", "confidence": 100.0},
        ),
        (
            [{"language": "ru", "confidence": 75.5, "extra": "ignored"}],
            {"language": "ru", "confidence": 75.5},
        ),
    ],
)
def test_valid_detect_payload(payload, expected):
    assert parse_detect_payload(payload) == expected


@pytest.mark.parametrize(
    "payload",
    [
        None,
        {},
        [],
        [None],
        ["invalid"],
        [{}],
        [{"language": "", "confidence": 90}],
        [{"language": " fr ", "confidence": 90}],
        [{"language": 123, "confidence": 90}],
        [{"language": "fr"}],
        [{"language": "fr", "confidence": None}],
        [{"language": "fr", "confidence": True}],
        [{"language": "fr", "confidence": "90"}],
        [{"language": "fr", "confidence": -1}],
        [{"language": "fr", "confidence": 150}],
        [{"language": "fr", "confidence": math.nan}],
        [{"language": "fr", "confidence": math.inf}],
    ],
)
def test_invalid_detect_payload(payload):
    from integrations.language_contract import LanguageIntegrationError

    with pytest.raises(LanguageIntegrationError) as exc_info:
        parse_detect_payload(payload)

    assert exc_info.value.code == "EXTERNAL_CONTRACT_ERROR"
    assert exc_info.value.retryable is False
