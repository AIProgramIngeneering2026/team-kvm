"""Whole-application stand for the advice flow (P8, 8.6).

Real FastAPI app, real SQLite, real JobService/JobRunner, the real
``detect_language`` Tool and the real agent adapter. Only the external
language service is replaced by the local fake, so no internet access and no
API keys are needed.

Used by tests/test_advice_integration.py and as a demonstration:

    python -m tests.advice_demo            # provider unavailable (default)
    python -m tests.advice_demo ok         # successful detection
    python -m tests.advice_demo bad_payload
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
from pathlib import Path

from fastapi.testclient import TestClient

from api.main import create_app
from repositories.migrations import apply_migrations
from tests.fakes.libretranslate_fake import FakeLibreTranslate

API_KEY = "demo-key-alice"
OTHER_API_KEY = "demo-key-bob"
DOCUMENT = b"Bonjour tout le monde, ceci est un texte de demonstration."

# scenario -> how the fake language service behaves
SCENARIOS = {
    "ok": {"payload": [{"language": "fr", "confidence": 90.0}]},
    "low_confidence": {"payload": [{"language": "fr", "confidence": 40.0}]},
    "unavailable": {"status": 503},
    "bad_payload": {"payload": [{"language": "fr", "confidence": 150}]},
}


def environment(root: Path, language_url: str) -> dict[str, str]:
    return {
        "JOB_DB_PATH": str(root / "jobs.sqlite3"),
        "JOB_STORAGE_ROOT": str(root / "storage"),
        "API_CLIENT_KEYS_JSON": json.dumps(
            {API_KEY: "client-alice", OTHER_API_KEY: "client-bob"}
        ),
        "LANGUAGE_DETECT_URL": language_url,
    }


class EventCollector(logging.Handler):
    """Collects the JSON events written by the application."""

    def __init__(self) -> None:
        super().__init__(logging.INFO)
        self.events: list[dict] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.events.append(json.loads(record.getMessage()))

    def named(self, prefix: str) -> list[dict]:
        return [e for e in self.events if e["event"].startswith(prefix)]


@contextlib.contextmanager
def application(root: Path):
    """Start the app on ``root`` (migrated on first use); yield client and events."""
    if not (root / "jobs.sqlite3").exists():
        apply_migrations(root / "jobs.sqlite3")
    collector = EventCollector()
    logger = logging.getLogger("team_kvm.events")
    with TestClient(create_app()) as client:
        logger.addHandler(collector)
        try:
            yield client, collector
        finally:
            logger.removeHandler(collector)


def headers(api_key: str = API_KEY, **extra: str) -> dict[str, str]:
    return {"X-API-Key": api_key, **extra}


def finished_job(client: TestClient, *, key: str = "demo-1", api_key: str = API_KEY) -> dict:
    """Create a ``detect_language`` Job and wait until it is done or failed."""
    created = client.post(
        "/api/v1/jobs",
        headers=headers(api_key, **{"Idempotency-Key": key}),
        data={"operation": "detect_language"},
        files={"file": ("demo.txt", DOCUMENT, "text/plain")},
    )
    job_id = created.json()["id"]
    for _ in range(300):
        job = client.get(f"/api/v1/jobs/{job_id}", headers=headers(api_key)).json()
        if job["status"] in ("done", "failed"):
            return job
        time.sleep(0.1)
    raise TimeoutError("The Job did not finish")


def request_advice(client: TestClient, job_id: str, api_key: str = API_KEY):
    return client.post(f"/api/v1/jobs/{job_id}/advice", headers=headers(api_key))


def decide(client, advice_id, decision="accepted", comment="Проверю сервис.", api_key=API_KEY):
    return client.post(
        f"/api/v1/advice/{advice_id}/decision",
        headers=headers(api_key),
        json={"decision": decision, "comment": comment},
    )


def main(argv: list[str]) -> int:
    scenario = argv[1] if len(argv) > 1 else "unavailable"
    if scenario not in SCENARIOS:
        print(f"Unknown scenario {scenario!r}; use one of: {', '.join(SCENARIOS)}")
        return 2

    saved = {name: os.environ.get(name) for name in environment(Path("."), "")}
    steps: list[str] = []
    try:
        # The application writes its own events to stdout and the fake prints
        # a note when a client closes a connection: hide both, show a summary.
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(
            io.StringIO()
        ), tempfile.TemporaryDirectory() as tmp, FakeLibreTranslate() as fake:
            fake.queue_response(**SCENARIOS[scenario])
            os.environ.update(environment(Path(tmp), fake.url))
            with application(Path(tmp)) as (client, collector):
                job = finished_job(client)
                before = (fake.request_count, client.get(
                    f"/api/v1/jobs/{job['id']}", headers=headers()).json())
                created = request_advice(client, job["id"])
                advice = created.json()
                again = request_advice(client, job["id"])
                decided = decide(client, advice["advice_id"])
                after = (fake.request_count, client.get(
                    f"/api/v1/jobs/{job['id']}", headers=headers()).json())
                events = [e for e in collector.events if e["event"].startswith("advice.")]
        steps += [
            f"1. Job detect_language: {job['status']}"
            + (f", error {job['error']['code']}" if job.get("error") else ""),
            f"2. POST /jobs/{{id}}/advice -> {created.status_code}: "
            f"{advice['proposal']['action']} (confidence {advice['proposal']['confidence']}), "
            f"status {advice['status']}",
            f"3. Same request again -> {again.status_code}, same advice_id: "
            f"{again.json()['advice_id'] == advice['advice_id']}",
            f"4. POST /advice/{{id}}/decision accepted -> {decided.status_code}, "
            f"status {decided.json()['status']}",
            f"5. Job unchanged: {before[1] == after[1]}; "
            f"calls to the language service before/after advice: {before[0]}/{after[0]}",
            "6. Events:",
        ]
        steps += [
            "   " + json.dumps(
                {k: e[k] for k in ("event", "correlation_id", "job_id", "advice_id", "outcome", "error_code", "reason") if e.get(k) is not None},
                ensure_ascii=False,
            )
            for e in events
        ]
    finally:
        for name, value in saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
    print(f"# scenario: {scenario}")
    print("\n".join(steps))
    healthy = (
        (created.status_code, again.status_code, decided.status_code) == (201, 200, 200)
        and before == after
        and [e["event"] for e in events] == ["advice.created", "advice.decided"]
    )
    print("# result:", "OK" if healthy else "FAILED")
    return 0 if healthy else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
