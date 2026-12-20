"""Liveness and readiness checks (P7, 7.3)."""

import sys
import types

import pytest
from fastapi.testclient import TestClient

from api.main import create_app
from repositories.migrations import apply_migrations

SECRET = "postgresql://user:s3cret-pass@db.internal:5432/docflow"


class SwitchableDatabase:
    """Probe whose database can be switched off and on during a test."""

    def __init__(self):
        self.available = True
        self.checks = 0

    def __call__(self):
        self.checks += 1
        if not self.available:
            raise ConnectionError(f"could not connect to {SECRET}")


@pytest.fixture
def database():
    return SwitchableDatabase()


@pytest.fixture
def client(database):
    app = create_app(enable_services=False)
    app.state.readiness_probe = database
    with TestClient(app) as test_client:
        yield test_client


def test_liveness_reports_alive(client):
    response = client.get("/health/live")

    assert response.status_code == 200
    assert response.json() == {"status": "alive"}
    assert response.headers["cache-control"] == "no-store"


def test_readiness_is_ready_when_database_answers(client):
    response = client.get("/health/ready")

    assert response.status_code == 200
    assert response.json() == {"status": "ready", "checks": {"database": "ok"}}


def test_database_outage_makes_readiness_red_but_not_liveness(client, database):
    database.available = False

    ready = client.get("/health/ready")
    live = client.get("/health/live")

    assert ready.status_code == 503
    assert ready.json() == {
        "status": "not_ready",
        "checks": {"database": "unavailable"},
    }
    assert live.status_code == 200
    assert database.checks == 1  # liveness did not touch the database


def test_readiness_recovers_without_restarting_the_application(client, database):
    statuses = []
    for available in (True, False, False, True):
        database.available = available
        statuses.append(client.get("/health/ready").status_code)

    assert statuses == [200, 503, 503, 200]


def test_readiness_does_not_leak_connection_details(client, database, caplog):
    database.available = False

    with caplog.at_level("DEBUG"):
        response = client.get("/health/ready")

    assert "s3cret" not in response.text
    assert "db.internal" not in response.text
    assert "s3cret" not in caplog.text
    assert "ConnectionError" in caplog.text  # the type is enough to diagnose


def test_health_checks_need_no_api_key(client):
    assert client.get("/health/live").status_code == 200
    assert client.get("/health/ready").status_code == 200


# ---- default probes: real SQLite and a PostgreSQL stand-in ----------------


def test_sqlite_readiness_follows_the_database_file(tmp_path, monkeypatch):
    db_path = tmp_path / "jobs.sqlite3"
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("JOB_DB_PATH", str(db_path))
    client = TestClient(create_app(enable_services=False))

    missing = client.get("/health/ready")
    apply_migrations(db_path)
    present = client.get("/health/ready")

    assert missing.status_code == 503
    assert present.status_code == 200


@pytest.mark.skipif(
    sys.platform == "win32", reason="Windows locks open SQLite files"
)
def test_full_application_stays_alive_while_database_is_unavailable(
    tmp_path, monkeypatch
):
    db_path = tmp_path / "jobs.sqlite3"
    apply_migrations(db_path)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("JOB_DB_PATH", str(db_path))
    monkeypatch.setenv("JOB_STORAGE_ROOT", str(tmp_path))

    with TestClient(create_app()) as client:
        assert client.get("/health/ready").status_code == 200

        db_path.rename(tmp_path / "moved.sqlite3")  # "stop the database"
        assert client.get("/health/ready").status_code == 503
        assert client.get("/health/live").status_code == 200

        (tmp_path / "moved.sqlite3").rename(db_path)  # "start it again"
        assert client.get("/health/ready").status_code == 200


def install_fake_psycopg(monkeypatch, *, fail):
    calls = []

    class Connection:
        def __enter__(self):
            return self

        def __exit__(self, *exc_info):
            calls.append("closed")

        def execute(self, sql):
            calls.append(sql)

    def connect(dsn, **kwargs):
        calls.append((dsn, kwargs))
        if fail["now"]:
            raise OSError(f"connection to {dsn} refused")
        return Connection()

    module = types.ModuleType("psycopg")
    module.connect = connect
    monkeypatch.setitem(sys.modules, "psycopg", module)
    return calls


def test_postgres_readiness_uses_a_fresh_short_lived_connection(monkeypatch):
    fail = {"now": False}
    calls = install_fake_psycopg(monkeypatch, fail=fail)
    monkeypatch.setenv("DATABASE_URL", SECRET)
    client = TestClient(create_app(enable_services=False))

    first = client.get("/health/ready")
    fail["now"] = True
    down = client.get("/health/ready")
    fail["now"] = False
    recovered = client.get("/health/ready")

    assert (first.status_code, down.status_code, recovered.status_code) == (
        200, 503, 200,
    )
    connects = [call for call in calls if isinstance(call, tuple)]
    assert len(connects) == 3  # one new connection per check
    assert connects[0] == (SECRET, {"connect_timeout": 2, "autocommit": True})
    assert calls.count("SELECT 1") == 2
    assert calls.count("closed") == 2  # connections are not left open
    assert "s3cret" not in down.text
