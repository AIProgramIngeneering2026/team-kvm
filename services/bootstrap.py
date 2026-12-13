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