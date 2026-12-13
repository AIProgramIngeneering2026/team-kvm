"""HTTP client of the LibreTranslate `POST /detect` operation (P6, 6.4 and 6.5).

Time limits:
    * one attempt is limited by ``attempt_timeout_s`` (connect, send and read
      together, so a slowly trickling response cannot outlive it);
    * the whole operation, pauses included, is limited by ``total_timeout_s``.

Retries: only temporary failures are repeated (attempt timeout, network
error, HTTP 502/503/504), at most ``max_attempts`` attempts and only while
the pause still fits in the remaining time. Other statuses and contract
violations are never repeated. Detection changes nothing on the provider
side, so repeating it is safe.
"""

from __future__ import annotations

import asyncio
import time

import httpx

from integrations.language_contract import (
    LanguageIntegrationError,
    require_detect_http_contract,
)

def _unavailable(message: str, *, retryable: bool) -> LanguageIntegrationError:
    return LanguageIntegrationError("EXTERNAL_UNAVAILABLE", message, retryable)


def _timeout(*, retryable: bool) -> LanguageIntegrationError:
    return LanguageIntegrationError(
        "EXTERNAL_TIMEOUT",
        "Language detection service did not answer in time.",
        retryable,
    )


class LibreTranslateHttpClient:
    """Synchronous client; ``detect_raw`` returns the decoded JSON body."""

    def __init__(
        self,
        endpoint_url: str,
        *,
        api_key: str | None = None,
        attempt_timeout_s: float = 1.0,
        total_timeout_s: float = 4.0,
        max_attempts: int = 3,
        retry_delay_s: float = 0.1,
    ) -> None:
        self._endpoint_url = endpoint_url
        self._api_key = api_key
        self._attempt_timeout_s = attempt_timeout_s
        self._total_timeout_s = total_timeout_s
        self._max_attempts = max_attempts
        self._retry_delay_s = retry_delay_s

    def detect_raw(self, text: str) -> object:
        """Return the decoded response or raise ``LanguageIntegrationError``.

        The payload itself is not validated here (see language_payload).
        Must not be called from a running event loop.
        """
        return asyncio.run(self._detect(text))

    async def _detect(self, text: str) -> object:
        deadline = time.monotonic() + self._total_timeout_s
        body = {"q": text}
        if self._api_key:
            body["api_key"] = self._api_key

        async with httpx.AsyncClient(timeout=None) as client:
            attempt = 1
            while True:
                try:
                    return await self._attempt(client, body, deadline)
                except LanguageIntegrationError as error:
                    if not error.retryable or attempt >= self._max_attempts:
                        raise
                    if self._retry_delay_s >= deadline - time.monotonic():
                        raise
                    await asyncio.sleep(self._retry_delay_s)
                    attempt += 1

    async def _attempt(
        self, client: httpx.AsyncClient, body: dict[str, str], deadline: float
    ) -> object:
        # Messages are stored in the Job: no URLs, keys or exception texts.
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise _timeout(retryable=False)
        try:
            response = await asyncio.wait_for(
                client.post(
                    self._endpoint_url,
                    json=body,
                    headers={"Accept": "application/json"},
                ),
                timeout=min(self._attempt_timeout_s, remaining),
            )
        except (TimeoutError, httpx.TimeoutException):
            raise _timeout(retryable=time.monotonic() < deadline) from None
        except (httpx.UnsupportedProtocol, httpx.InvalidURL):
            raise _unavailable(
                "Language detection service is not configured correctly.",
                retryable=False,
            ) from None
        except httpx.TransportError:
            raise _unavailable(
                "Language detection service could not be reached.",
                retryable=True,
            ) from None

        if time.monotonic() > deadline:
            raise _timeout(retryable=False)
        require_detect_http_contract(
            response.status_code, response.headers.get("content-type")
        )
        try:
            return response.json()
        except ValueError:
            raise LanguageIntegrationError(
                "EXTERNAL_CONTRACT_ERROR",
                "Language detection service returned invalid JSON.",
            ) from None
