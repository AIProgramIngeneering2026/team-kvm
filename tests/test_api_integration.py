"""End-to-end HTTP / Service / Runner / SQLite checks."""

import time

from fastapi.testclient import TestClient

from api.main import create_app
from repositories.migrations import apply_migrations


def test_http_job_replay_conflict_and_sqlite_restart(tmp_path, monkeypatch):
    db_path = tmp_path / "jobs.sqlite3"
    apply_migrations(db_path)

    monkeypatch.setenv("JOB_DB_PATH", str(db_path))
    monkeypatch.setenv("JOB_STORAGE_ROOT", str(tmp_path))
    monkeypatch.setenv(
        "API_CLIENT_KEYS_JSON",
        '{"api-key-a":"alice","api-key-b":"bob"}',
    )

    headers = {"X-API-Key": "api-key-a", "Idempotency-Key": "doc-one"}
    with TestClient(create_app()) as client:
        first = client.post(
            "/api/v1/jobs",
            headers=headers,
            data={"operation": "text_statistics"},
            files={"file": ("test.txt", b"one two", "text/plain")},
        )
        assert first.status_code == 202, first.text
        job_id = first.json()["id"]

        for _ in range(100):
            result = client.get(
                f"/api/v1/jobs/{job_id}/result",
                headers={"X-API-Key": "api-key-a"},
            )
            if result.status_code == 200:
                break
            assert result.status_code == 202, result.text
            time.sleep(0.01)

        assert result.status_code == 200, result.text
        assert result.json()["result"] == {
            "word_count": 2, "character_count": 7, "page_count": None,
        }

        replay = client.post(
            "/api/v1/jobs", headers=headers,
            data={"operation": "text_statistics"},
            files={"file": ("other-name.txt", b"one two", "text/plain")},
        )
        assert replay.status_code == 200, replay.text
        assert replay.headers["Idempotency-Replayed"] == "true"
        assert replay.json()["id"] == job_id

        conflict = client.post(
            "/api/v1/jobs", headers=headers,
            data={"operation": "text_statistics"},
            files={"file": ("test.txt", b"different", "text/plain")},
        )
        assert conflict.status_code == 409, conflict.text
        assert conflict.json()["error"]["code"] == "IDEMPOTENCY_KEY_CONFLICT"

        hidden = client.get(
            f"/api/v1/jobs/{job_id}", headers={"X-API-Key": "api-key-b"},
        )
        assert hidden.status_code == 404

    with TestClient(create_app()) as second_client:
        existing = second_client.get(
            f"/api/v1/jobs/{job_id}/result", headers={"X-API-Key": "api-key-a"},
        )
        assert existing.status_code == 200, existing.text
        assert existing.json()["result"]["word_count"] == 2
