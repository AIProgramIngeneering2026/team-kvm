
import logging
from uuid import uuid4

from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from api.errors import error_response
from services.correlation import correlation_id_var
from services.observability import log_event


class CorrelationMiddleware:
    """Assign an independent correlation ID to every HTTP request."""

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(
        self,
        scope: Scope,
        receive: Receive,
        send: Send,
    ) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        correlation_id = str(uuid4())
        token = correlation_id_var.set(correlation_id)

        status_code = None

        async def send_with_correlation(message: Message) -> None:
            nonlocal status_code

            if message["type"] == "http.response.start":
                status_code = message["status"]

                headers = MutableHeaders(scope=message)
                headers["X-Correlation-ID"] = correlation_id

            await send(message)

        try:
            log_event("http.request.started")

            await self.app(
                scope,
                receive,
                send_with_correlation,
            )

        except Exception:
            log_event(
                "http.request.error",
                level=logging.ERROR,
                outcome="failed",
                error_code="INTERNAL_ERROR",
            )

            if status_code is not None:
                raise

            response = error_response(
                status_code=500,
                code="INTERNAL_ERROR",
                message="Internal server error.",
            )

            await response(
                scope,
                receive,
                send_with_correlation,
            )

        finally:
            try:
                log_event(
                    "http.request.finished",
                    level=(
                        logging.ERROR
                        if status_code is None or status_code >= 500
                        else logging.INFO
                    ),
                    outcome=(
                        str(status_code)
                        if status_code is not None
                        else "interrupted"
                    ),
                )
            finally:
                correlation_id_var.reset(token)
