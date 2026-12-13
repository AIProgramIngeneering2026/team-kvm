
"""Validation of LibreTranslate language detection responses."""

import math


def parse_detect_payload(payload: object) -> dict[str, str | float]:
    """Validate and normalize the response from LibreTranslate /detect."""

    # Local import avoids duplicating the shared integration error class.
    from integrations.language_contract import LanguageIntegrationError

    def invalid(message: str) -> LanguageIntegrationError:
        return LanguageIntegrationError(
            code="EXTERNAL_CONTRACT_ERROR",
            message=message,
            retryable=False,
        )

    if not isinstance(payload, list) or not payload:
        raise invalid("Language detection response must be a non-empty array.")

    first = payload[0]

    if not isinstance(first, dict):
        raise invalid("Language detection result must be an object.")

    language = first.get("language")
    confidence = first.get("confidence")

    if (
        not isinstance(language, str)
        or not language
        or language != language.strip()
    ):
        raise invalid("Invalid language value.")

    if (
        isinstance(confidence, bool)
        or not isinstance(confidence, (int, float))
        or not math.isfinite(confidence)
        or not 0 <= confidence <= 100
    ):
        raise invalid("Confidence must be a finite number between 0 and 100.")

    return {
        "language": language,
        "confidence": float(confidence),
    }
