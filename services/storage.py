"""Persistent local storage for uploaded documents.

References have the form ``documents/<uuid>`` and are relative to ``root``,
so the same ``root`` must be given to ``LocalDocumentReader``. The client's
filename is never used to build a path.
"""

import os
from pathlib import Path
from uuid import uuid4

_FOLDER = "documents"


class LocalDocumentStorage:
    def __init__(self, root: str | Path):
        """``root`` must be a permanent directory (not a temporary one)."""
        self.root = Path(root).resolve()
        (self.root / _FOLDER).mkdir(parents=True, exist_ok=True)

    def save(self, content: bytes) -> str:
        """Durably write ``content`` and return its document reference."""
        document_ref = f"{_FOLDER}/{uuid4()}"
        path = self.root / document_ref
        partial = path.with_name(path.name + ".part")
        try:
            with open(partial, "wb") as file:
                file.write(content)
                file.flush()
                os.fsync(file.fileno())
            os.replace(partial, path)  # never leaves a half-written document
        finally:
            partial.unlink(missing_ok=True)
        return document_ref

    def delete(self, document_ref: str) -> None:
        """Remove a document that no Job refers to."""
        (self.root / document_ref).unlink(missing_ok=True)
