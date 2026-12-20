"""Liveness and readiness checks (P7, 7.3).

``GET /health/live``  - the process is running and can answer HTTP. It never
touches the database, so a temporary database outage does not make an
orchestrator restart a healthy process.

``GET /health/ready`` - the service can accept work: the database that
stores Jobs answers a trivial query. Otherwise HTTP 503.

Every readiness check opens its own short-lived connection instead of
reusing the repository connection. A connection that was opened before a
database restart stays broken, which would keep readiness red forever;
a fresh connection reports the real state, so readiness recovers as soon as
the database is back, without restarting the application.

Responses contain fixed words only: no database address, credentials or
exception text.
"""

from __future__ import annotations

import logging
import os
import sqlite3
from pathlib import Path
from typing import Callable

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

logger = logging.getLogger("team_kvm.health")

CONNECT_TIMEOUT_S = 2

# A probe returns None when the database answers and raises otherwise.
ReadinessProbe = Callable[[], None]

router = APIRouter(prefix="/health", tags=["Health"], include_in_schema=False)


def _probe_postgres(dsn: str) -> None:
    import psycopg

    with psycopg.connect(
        dsn, connect_timeout=CONNECT_TIMEOUT_S, autocommit=True
    ) as connection:
        connection.execute("SELECT 1")


def _probe_sqlite(path: Path) -> None:
    if not path.is_file():
        raise FileNotFoundError("database file is missing")
    connection = sqlite3.connect(path, timeout=CONNECT_TIMEOUT_S)
    try:
        connection.execute("SELECT 1")
    finally:
        connection.close()


def default_probe() -> ReadinessProbe:
    """Probe of the database selected by the environment (as in api.main)."""
    dsn = os.getenv("DATABASE_URL")
    if dsn:
        return lambda: _probe_postgres(dsn)
    path = Path(os.getenv("JOB_DB_PATH", "storage/jobs.sqlite3"))
    return lambda: _probe_sqlite(path)


def _response(status_code: int, status: str, database: str | None = None):
    body: dict[str, object] = {"status": status}
    if database is not None:
        body["checks"] = {"database": database}
    return JSONResponse(
        body, status_code=status_code, headers={"Cache-Control": "no-store"}
    )


@router.get("/live")
async def liveness() -> JSONResponse:
    return _response(200, "alive")


@router.get("/ready")
async def readiness(request: Request) -> JSONResponse:
    probe = getattr(request.app.state, "readiness_probe", None) or default_probe()
    try:
        await run_in_threadpool(probe)
    except Exception as exc:
        # Only the exception type is logged: messages may hold a DSN.
        logger.warning("readiness check failed: %s", type(exc).__name__)
        return _response(503, "not_ready", "unavailable")
    return _response(200, "ready", "ok")
