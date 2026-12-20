"""Reproduce a failure of the external language service (P7, 7.6).

Starts the whole application on a temporary SQLite database, points
``detect_language`` at the local fake LibreTranslate, creates one Job, waits
for it to finish and returns the structured events of that one request.

Run it to see the events:

    python -m tests.reproduce_external_failure            # timeout (default)
    python -m tests.reproduce_external_failure unavailable
    python -m tests.reproduce_external_failure bad_payload

No internet access and no API keys are needed.
"""

from __future__ import annotations

import contextlib
import io
import json
import logging
import os
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

from fastapi.testclient import TestClient

from api.main import create_app
from repositories.migrations import apply_migrations
from tests.fakes.libretranslate_fake import FakeLibreTranslate

API_KEY = "reproduction-key"
DOCUMENT = b"Bonjour tout le monde, ceci est un texte de demonstration."

# name -> how the fake behaves (always, for every request)
SCENARIOS = {
    # Answers slower than the client waits: every attempt times out.
    "timeout": {"delay_s": 3.0},
    # Temporary server failure: retried, then given up.
    "unavailable": {"status": 503},
    # HTTP is fine, the content is not.
    "bad_payload": {"payload": [{"language": "fr", "confidence": 150}]},
}

ENV_NAMES = (
    "JOB_DB_PATH", "JOB_STORAGE_ROOT", "API_CLIENT_KEYS_JSON",
    "LANGUAGE_DETECT_URL", "DATABASE_URL",
)


class _Collector(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.INFO)
        self.events: list[dict] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.events.append(json.loads(record.getMessage()))


@dataclass
class Reproduction:
    scenario: str
    job_id: str
    create_correlation_id: str
    status_correlation_id: str
    job: dict
    provider_requests: int
    elapsed_s: float
    events: list[dict] = field(default_factory=list)

    def request_events(self, correlation_id: str) -> list[dict]:
        """Events of one HTTP request (and the background work it started)."""
        return [e for e in self.events if e["correlation_id"] == correlation_id]


def reproduce(scenario: str = "timeout") -> Reproduction:
    saved = {name: os.environ.get(name) for name in ENV_NAMES}
    collector = _Collector()
    try:
        with tempfile.TemporaryDirectory() as tmp, FakeLibreTranslate() as fake:
            root = Path(tmp)
            apply_migrations(root / "jobs.sqlite3")
            fake.queue_response(**SCENARIOS[scenario])
            os.environ.pop("DATABASE_URL", None)
            os.environ.update(
                JOB_DB_PATH=str(root / "jobs.sqlite3"),
                JOB_STORAGE_ROOT=str(root / "storage"),
                API_CLIENT_KEYS_JSON=json.dumps({API_KEY: "client-demo"}),
                LANGUAGE_DETECT_URL=fake.url,
            )
            headers = {"X-API-Key": API_KEY}
            started = time.monotonic()
            with TestClient(create_app()) as client:
                logger = logging.getLogger("team_kvm.events")
                logger.addHandler(collector)
                try:
                    created = client.post(
                        "/api/v1/jobs",
                        headers={**headers, "Idempotency-Key": "demo-1"},
                        data={"operation": "detect_language"},
                        files={"file": ("demo.txt", DOCUMENT, "text/plain")},
                    )
                    job_id = created.json()["id"]
                    job, status_response = {}, created
                    for _ in range(200):
                        status_response = client.get(
                            f"/api/v1/jobs/{job_id}", headers=headers
                        )
                        job = status_response.json()
                        if job["status"] in ("done", "failed"):
                            break
                        time.sleep(0.1)
                finally:
                    logger.removeHandler(collector)
            return Reproduction(
                scenario=scenario,
                job_id=job_id,
                create_correlation_id=created.headers["X-Correlation-ID"],
                status_correlation_id=status_response.headers["X-Correlation-ID"],
                job=job,
                provider_requests=fake.request_count,
                elapsed_s=time.monotonic() - started,
                events=collector.events,
            )
    finally:
        for name, value in saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def main(argv: list[str]) -> int:
    scenario = argv[1] if len(argv) > 1 else "timeout"
    if scenario not in SCENARIOS:
        print(f"Unknown scenario {scenario!r}; use one of: {', '.join(SCENARIOS)}")
        return 2
    # The application writes its own events to stdout and the fake prints a
    # traceback when the client abandons a slow request: both are hidden so
    # that only the events of the two requests below are shown.
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(
        io.StringIO()
    ):
        result = reproduce(scenario)
    print(f"# scenario: {scenario}")
    print(f"# request that created the Job: {result.create_correlation_id}")
    print(f"# later status request:          {result.status_correlation_id}")
    for correlation_id in (
        result.create_correlation_id,
        result.status_correlation_id,
    ):
        for event in result.request_events(correlation_id):
            print(json.dumps(event, ensure_ascii=False))
    print(f"# Job status: {result.job['status']}, error: {result.job.get('error')}")
    print(f"# requests seen by the provider fake: {result.provider_requests}")
    print(f"# elapsed: {result.elapsed_s:.1f} s")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
