"""Managed local HTTP fake of the LibreTranslate `POST /detect` service (P6, 6.6).

Runs a real HTTP server on 127.0.0.1 with an ephemeral port, fully
controlled from tests: queued responses (status, headers, JSON/raw body,
artificial delay) and request counting. Needs no internet access and no
API keys, so it works the same locally and in CI.

Typical use in tests:

    with FakeLibreTranslate().start() as fake:
        fake.queue_response(status=503)
        fake.queue_response(payload=[{"language": "fr", "confidence": 90.0}])
        # point the code under test at fake.url ...
        assert fake.request_count == 2
"""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class FakeLibreTranslate:
    """Controllable HTTP fake of LibreTranslate `POST /detect`."""

    DEFAULT_PAYLOAD = [{"language": "en", "confidence": 95.0}]

    def __init__(self) -> None:
        self._queue: list[dict] = []
        self.requests: list[dict] = []
        self._lock = threading.Lock()
        self._server = self._build_server()
        self._thread: threading.Thread | None = None

    # ------------------------------------------------------------------
    # Control API used by tests
    # ------------------------------------------------------------------

    def queue_response(
        self,
        *,
        status: int = 200,
        payload: object = None,
        raw_body: bytes | None = None,
        content_type: str = "application/json",
        delay_s: float = 0.0,
    ) -> None:
        """Queue one response for the next request(s).

        Responses are consumed in FIFO order; when the queue runs out,
        the last queued response is repeated (a single queued response
        therefore describes a persistent behaviour). `payload` is
        serialized to JSON; use `raw_body` to send malformed content.
        `delay_s` makes the server wait before answering (timeout tests).
        """
        if raw_body is None:
            payload = self.DEFAULT_PAYLOAD if payload is None else payload
            raw_body = json.dumps(payload).encode("utf-8")
        with self._lock:
            self._queue.append(
                {
                    "status": status,
                    "body": raw_body,
                    "content_type": content_type,
                    "delay_s": delay_s,
                }
            )

    @property
    def url(self) -> str:
        """Base URL of the fake `/detect` endpoint (fits LANGUAGE_DETECT_URL)."""
        port = self._server.server_address[1]
        return f"http://127.0.0.1:{port}/detect"

    @property
    def request_count(self) -> int:
        with self._lock:
            return len(self.requests)

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def start(self) -> "FakeLibreTranslate":
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()
        return self

    def _serve(self) -> None:
        try:
            self._server.serve_forever()
        except OSError:
            pass  # socket closed during teardown (Windows)

    def stop(self) -> None:
        self._server.shutdown()
        if self._thread is not None:
            self._thread.join(timeout=1.5)
            self._thread = None
        self._server.server_close()

    def __enter__(self) -> "FakeLibreTranslate":
        return self.start()

    def __exit__(self, *exc_info: object) -> None:
        self.stop()

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _next_response(self) -> dict:
        with self._lock:
            if not self._queue:
                return {
                    "status": 200,
                    "body": json.dumps(self.DEFAULT_PAYLOAD).encode("utf-8"),
                    "content_type": "application/json",
                    "delay_s": 0.0,
                }
            if len(self._queue) > 1:
                return self._queue.pop(0)
            return self._queue[0]

    def _record_request(self, path: str, body: bytes) -> None:
        with self._lock:
            self.requests.append({"path": path, "body": body})

    def _build_server(self) -> ThreadingHTTPServer:
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802 (stdlib naming)
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                fake._record_request(self.path, body)

                response = fake._next_response()
                if response["delay_s"] > 0:
                    time.sleep(response["delay_s"])

                self.send_response(response["status"])
                self.send_header("Content-Type", response["content_type"])
                self.send_header("Content-Length", str(len(response["body"])))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(response["body"])
                # Close after each response so no handler thread lingers
                # on a keep-alive connection during teardown.
                self.close_connection = True

            def log_message(self, *args: object) -> None:
                pass  # keep test output clean

        class Server(ThreadingHTTPServer):
            daemon_threads = True

        return Server(("127.0.0.1", 0), Handler)
