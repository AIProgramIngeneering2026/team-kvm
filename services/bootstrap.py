"""Wires JobService and JobRunner to the P3 core.

Usage by the API layer::

    service, runner = build_services(repository, storage_root)
    runner.start()   # on application startup, before serving requests
    runner.stop()    # on shutdown
"""

import os
from pathlib import Path

from core.dispatcher import Dispatcher
from core.registry import ToolRegistry
from core.tools.detect_language import DetectLanguageTool
from core.tools.document_reader import LocalDocumentReader
from core.tools.extract_text import ExtractTextTool
from core.tools.text_statistics import TextStatisticsTool
from integrations.language_adapter import LanguageDetectionAdapter
from integrations.libretranslate_client import LibreTranslateHttpClient
from repositories.contracts import JobRepositoryPort
from services.job_runner import DEFAULT_TIMEOUT, JobRunner
from services.job_service import JobService
from services.storage import LocalDocumentStorage


DEFAULT_LANGUAGE_DETECT_URL = "http://127.0.0.1:5000/detect"


def build_services(
    repository: JobRepositoryPort,
    storage_root: str | Path,
    timeout: float = DEFAULT_TIMEOUT,
) -> tuple[JobService, JobRunner]:
    storage = LocalDocumentStorage(storage_root)
    reader = LocalDocumentReader(storage.root)

    registry = ToolRegistry()
    registry.register(ExtractTextTool(reader))
    registry.register(TextStatisticsTool(reader))

    endpoint_url = os.getenv(
        "LANGUAGE_DETECT_URL",
        DEFAULT_LANGUAGE_DETECT_URL,
    )

    client = LibreTranslateHttpClient(
        endpoint_url=endpoint_url,
        api_key=os.getenv("LANGUAGE_DETECT_API_KEY"),
    )

    adapter = LanguageDetectionAdapter(client)
    registry.register(DetectLanguageTool(reader, adapter))

    runner = JobRunner(repository, Dispatcher(registry), timeout)
    service = JobService(repository, storage, runner.enqueue)

    return service, runner


def build_advice_service(
    job_service,
    advice_repository,
    agent=None,
) -> "AdviceService":
    """Wire AdviceService with the real agent adapter and repository (P8, 8.6).

    ``job_service`` is the existing JobService, ``advice_repository`` the
    SQLite or PostgreSQL implementation of AdviceRepositoryPort. The
    agent adapter is created here unless a test passes its own. Events are
    added by thin decorators.
    """
    from services.advice_agent import ToolAdviceAgent
    from services.advice_observability import (
        LoggingAdviceAgent,
        LoggingAdviceRepository,
    )
    from services.advice_service import AdviceService

    return AdviceService(
        jobs=job_service,
        repository=LoggingAdviceRepository(advice_repository),
        agent=LoggingAdviceAgent(agent if agent is not None else ToolAdviceAgent()),
    )
