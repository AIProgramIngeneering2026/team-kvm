
import json
import logging
import sys
from datetime import datetime, timezone
from services.correlation import get_correlation_id
from contextlib import contextmanager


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


@contextmanager
def logging_scope():
    """Configure logging for the application lifespan."""
    previous_handlers = tuple(logger.handlers)
    previous_level = logger.level
    previous_propagate = logger.propagate

    try:
        configure_logging()
        yield
    finally:
        for handler in tuple(logger.handlers):
            if handler not in previous_handlers:
                logger.removeHandler(handler)
                handler.close()

        logger.setLevel(previous_level)
        logger.propagate = previous_propagate


def log_event(
    event: str,
    *,
    level: int = logging.INFO,
    correlation_id: str | None = None,
    job_id: str | None = None,
    operation: str | None = None,
    outcome: str | None = None,
    error_code: str | None = None,
    advice_id: str | None = None,
    reason: str | None = None,
) -> None:
    record = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "level": logging.getLevelName(level),
        "event": event,
        "correlation_id": (
            correlation_id
            if correlation_id is not None
            else get_correlation_id()
        ),
        "job_id": job_id,
        "operation": operation,
        "outcome": outcome,
        "error_code": error_code,
        "advice_id": advice_id,
        "reason": reason,
    }

    logger.log(
        level,
        json.dumps(record, ensure_ascii=False),
    )
