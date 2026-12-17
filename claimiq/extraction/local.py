"""Run bounded managed extraction in a short-lived local process."""

import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import BoundedSemaphore

import portalocker
from pydantic import Field, ValidationError

from claimiq.core.config import Settings
from claimiq.core.exceptions import ErrorCode, StorageError
from claimiq.core.filesystem import acquire_private_lock, check_directory
from claimiq.core.serialization import canonical_bytes as canonical_bytes
from claimiq.core.subprocesses import OutputLimitError, run_bounded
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
MAX_LOCAL_OUTPUT_BYTES = MAX_CONTENT_BYTES + 256 * 1024
LOCAL_PROCESS_LIMIT = 2
_LOCAL_PROCESS_SLOTS = BoundedSemaphore(LOCAL_PROCESS_LIMIT)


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


def _workspace_slot(settings: Settings) -> portalocker.Lock | None:
    """Coordinate cooperating processes sharing one workspace."""
    directory = settings.temp_dir / "extraction-slots"
    try:
        check_directory(directory)
        directory.mkdir(exist_ok=True)
        for index in range(LOCAL_PROCESS_LIMIT):
            try:
                return acquire_private_lock(directory / f"{index}.lock")
            except portalocker.exceptions.AlreadyLocked:
                continue
    except (OSError, portalocker.exceptions.LockException) as exc:
        raise StorageError(ErrorCode.INVALID_STORAGE_REFERENCE) from exc
    return None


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

    if not _LOCAL_PROCESS_SLOTS.acquire(blocking=False):
        return LocalResult(warnings=("LOCAL_PROCESS_BUSY",))
    try:
        lock = _workspace_slot(storage.settings)
        if lock is None:
            return LocalResult(warnings=("LOCAL_PROCESS_BUSY",))
        try:
            return _read_snapshot(storage, revision, path, probe=probe)
        finally:
            lock.release()
    finally:
        _LOCAL_PROCESS_SLOTS.release()


def _read_snapshot(
    storage: LocalStorage, revision: DocumentRevision, path: Path, *, probe: bool
) -> LocalResult:
    try:
        check_directory(storage.settings.temp_dir)
    except OSError as exc:
        raise StorageError(ErrorCode.INVALID_STORAGE_REFERENCE) from exc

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
            process = run_bounded(
                [sys.executable, "-m", "claimiq.extraction.local_worker"],
                input=canonical_bytes(request),
                timeout=PROBE_TIMEOUT_SECONDS if probe else LOCAL_TIMEOUT_SECONDS,
                output_limit=MAX_LOCAL_OUTPUT_BYTES,
            )
        except subprocess.TimeoutExpired:
            return LocalResult(warnings=("LOCAL_PROCESS_TIMEOUT",))
        except OSError:
            return LocalResult(warnings=("LOCAL_PROCESS_UNAVAILABLE",))
        except OutputLimitError:
            return LocalResult(warnings=("LOCAL_PROCESS_FAILED",))
        if process.returncode or len(process.stdout) > MAX_LOCAL_OUTPUT_BYTES:
            return LocalResult(warnings=("LOCAL_PROCESS_FAILED",))
        try:
            return LocalResult.model_validate_json(process.stdout)
        except ValidationError:
            return LocalResult(warnings=("LOCAL_PROCESS_FAILED",))
