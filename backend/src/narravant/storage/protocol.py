"""Protocol defining script and metadata storage operations."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol


@dataclass(frozen=True)
class StoredObjectMetadata:
    uri: str | None
    generation: int
    sha256: str


class ScriptStorageClient(Protocol):
    """Read a structured document revision and its integrity metadata."""

    def read_structured_script(
        self,
        document_id: str,
        version_id: int,
    ) -> tuple[dict[str, Any], StoredObjectMetadata]: ...
