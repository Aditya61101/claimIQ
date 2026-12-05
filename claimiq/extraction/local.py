"""Run bounded managed extraction in a short-lived local process."""

import json
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from pydantic import Field, ValidationError

from claimiq.core.config import Settings
from claimiq.core.exceptions import ErrorCode, StorageError
from claimiq.extraction.ingestion import Position, SourceUnit
from claimiq.extraction.types import MAX_CONTENT_BYTES, MAX_UNITS, Origin, SourceLayout
from claimiq.models.document import DocumentRevision
from claimiq.services.contracts import Input
from claimiq.storage.local import LocalStorage

LOCAL_FILE_BYTES = 12 * 1024 * 1024
LOCAL_TIMEOUT_SECONDS = 45
PROBE_TIMEOUT_SECONDS = 10
MAX_IMAGE_PIXELS = 16_000_000
LOCAL_PROVIDER = "claimiq"
_LOCAL_BATCH_OVERHEAD = 256 * 1024


def canonical_bytes(payload: object) -> bytes:
    return json.dumps(
        payload,
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("ascii")


def unit_bytes(unit: SourceUnit, origin: Origin, provider: str | None) -> bytes:
    return canonical_bytes([origin, provider, unit.model_dump(mode="json")])


class LocalResult(Input):
    unit_count: Position | None = None
    units: tuple[SourceUnit, ...] = Field(default=(), max_length=MAX_UNITS)
    warnings: tuple[str, ...] = Field(default=(), max_length=16)


def layout_for(path: Path) -> SourceLayout:
    match path.suffix.lower():
        case ".pdf":
            return SourceLayout.PAGINATED
        case ".png" | ".jpg" | ".jpeg":
            return SourceLayout.IMAGE
        case ".txt" | ".docx":
            return SourceLayout.DOCUMENT
        case _:
            return SourceLayout.LOGICAL


def verify(storage: LocalStorage, revision: DocumentRevision) -> Path:
    return storage.verify(
        revision.document_category,
        revision.storage_id,
        size=revision.file_size_bytes,
        checksum=revision.sha256,
    )


def read_local(
    storage: LocalStorage, revision: DocumentRevision, path: Path, *, probe: bool
) -> LocalResult:
    layout = layout_for(path)
    if probe and layout in {SourceLayout.DOCUMENT, SourceLayout.IMAGE}:
        return LocalResult(unit_count=1)
    if layout is SourceLayout.LOGICAL:
        return LocalResult(warnings=("LOCAL_FORMAT_UNSUPPORTED",))
    if revision.file_size_bytes > LOCAL_FILE_BYTES:
        return LocalResult(warnings=("LOCAL_FILE_LIMIT",))

    # Parse a private copy of the exact verified bytes. The workspace original
    # is checked again by the caller immediately before the result is committed.
    with TemporaryDirectory(dir=storage.settings.temp_dir) as directory:
        root = Path(directory)
        snapshot = LocalStorage(
            Settings(data_dir=root, max_file_size_bytes=LOCAL_FILE_BYTES)
        )
        try:
            snapshot.initialize()
            managed = snapshot.import_file(path, revision.document_category)
        except StorageError as exc:
            if exc.code == ErrorCode.INVALID_SOURCE:
                raise StorageError(ErrorCode.MANAGED_FILE_CHANGED) from exc
            raise
        if (
            managed.size_bytes != revision.file_size_bytes
            or managed.sha256 != revision.sha256
        ):
            raise StorageError(ErrorCode.MANAGED_FILE_CHANGED)
        copied = snapshot.lookup(revision.document_category, managed.storage_id)
        request = {
            "path": str(copied),
            "settings": storage.settings.model_dump(mode="json"),
            "probe": probe,
        }
        try:
            process = subprocess.run(
                [sys.executable, "-m", "claimiq.extraction.local_worker"],
                input=canonical_bytes(request),
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=PROBE_TIMEOUT_SECONDS if probe else LOCAL_TIMEOUT_SECONDS,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return LocalResult(warnings=("LOCAL_PROCESS_TIMEOUT",))
        except OSError:
            return LocalResult(warnings=("LOCAL_PROCESS_UNAVAILABLE",))
        if (
            process.returncode
            or len(process.stdout) > MAX_CONTENT_BYTES + _LOCAL_BATCH_OVERHEAD
        ):
            return LocalResult(warnings=("LOCAL_PROCESS_FAILED",))
        try:
            return LocalResult.model_validate_json(process.stdout)
        except ValidationError:
            return LocalResult(warnings=("LOCAL_PROCESS_FAILED",))
