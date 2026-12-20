
from contextvars import ContextVar


correlation_id_var: ContextVar[str | None] = ContextVar(
    "correlation_id",
    default=None,
)


def get_correlation_id() -> str | None:
    """Return the correlation ID of the current execution context."""
    return correlation_id_var.get()
