import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.openapi.utils import get_openapi

from api.errors import register_exception_handlers
from api.health import router as health_router
from api.middleware import CorrelationMiddleware
from api.routes.advice import router as advice_router
from api.routes.jobs import router as jobs_router
from repositories.migrations import current_version
from repositories.sqlite_advice_repository import SQLiteAdviceRepository
from repositories.sqlite_job_repository import SQLiteJobRepository
from services.bootstrap import build_advice_service, build_services
from services.observability import logging_scope


# Migrations up to 0002 (advice tables) must be applied before start.
SCHEMA_VERSION = 2


@asynccontextmanager
async def services_lifespan(app: FastAPI):
    with logging_scope():
        storage_root = Path(os.getenv("JOB_STORAGE_ROOT", "storage"))
        database_url = os.getenv("DATABASE_URL")

        if database_url:
            from repositories.migrations_pg import current_version as pg_version
            from repositories.postgres_job_repository import PostgresJobRepository

            from repositories.postgres_advice_repository import (
                PostgresAdviceRepository,
            )

            if pg_version(database_url) < SCHEMA_VERSION:
                raise RuntimeError(
                    "PostgreSQL database is not migrated. "
                    "Run: python -m repositories.migrations_pg <DATABASE_URL>"
                )
            repository = PostgresJobRepository(database_url)
            advice_repository = PostgresAdviceRepository(database_url)
        else:
            db_path = Path(os.getenv("JOB_DB_PATH", "storage/jobs.sqlite3"))

            if not db_path.is_file() or current_version(db_path) < SCHEMA_VERSION:
                raise RuntimeError(
                    f"Database is not migrated: {db_path}. "
                    f"Run: python -m repositories.migrations {db_path}"
                )

            repository = SQLiteJobRepository(db_path)
            advice_repository = SQLiteAdviceRepository(db_path)

        runner = None

        try:
            service, runner = build_services(repository, storage_root)
            app.state.job_service = service
            app.state.advice_service = build_advice_service(
                service, advice_repository
            )

            runner.start()
            yield
        finally:
            if runner is not None:
                runner.stop()

            if hasattr(app.state, "advice_service"):
                del app.state.advice_service
            if hasattr(app.state, "job_service"):
                del app.state.job_service

            advice_repository.close()
            repository.close()


def create_app(*, enable_services: bool = True) -> FastAPI:
    app = FastAPI(
        title="Document Processing Service API",
        version="1.0.0",
        description="API для обработки PDF и TXT документов",
        lifespan=services_lifespan if enable_services else None,
    )

    app.include_router(jobs_router, prefix="/api/v1")
    app.include_router(advice_router, prefix="/api/v1")
    app.include_router(health_router)
    register_exception_handlers(app)

    app.add_middleware(CorrelationMiddleware)

    def custom_openapi() -> dict:
        if app.openapi_schema is not None:
            return app.openapi_schema

        schema = get_openapi(
            title=app.title,
            version=app.version,
            description=app.description,
            routes=app.routes,
        )

        for path_data in schema["paths"].values():
            for method, operation in path_data.items():
                if method not in {"get", "post", "put", "patch", "delete"}:
                    continue
                responses = operation.get("responses", {})
                auto_validation = responses.get("422", {})
                validation_schema = (
                    auto_validation.get("content", {})
                    .get("application/json", {})
                    .get("schema", {})
                )
                if validation_schema.get("$ref") == (
                    "#/components/schemas/HTTPValidationError"
                ):
                    responses.pop("422", None)

        app.openapi_schema = schema
        return schema

    app.openapi = custom_openapi
    return app


app = create_app()
