
import json
import logging
import sys
from datetime import datetime, timezone


logger = logging.getLogger("team_kvm.events")


def configure_logging() -> None:
    """Configure structured application events to be written to stdout."""
    logger.setLevel(logging.INFO)

    if not any(
        getattr(handler, "_team_kvm_json", False)
        for handler in logger.handlers
    ):
        handler = logging.StreamHandler(sys.stdout)
        handler.setLevel(logging.INFO)
        handler.setFormatter(logging.Formatter("%(message)s"))
        handler._team_kvm_json = True

        logger.addHandler(handler)

    logger.propagate = False


def log_event(
    event: str,
    *,
    level: int = logging.INFO,
    correlation_id: str | None = None,
    job_id: str | None = None,
    operation: str | None = None,
    outcome: str | None = None,
    error_code: str | None = None,
) -> None:
    record = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "level": logging.getLevelName(level),
        "event": event,
        "correlation_id": correlation_id,
        "job_id": job_id,
        "operation": operation,
        "outcome": outcome,
        "error_code": error_code,
    }

    logger.log(
        level,
        json.dumps(record, ensure_ascii=False),
    )
