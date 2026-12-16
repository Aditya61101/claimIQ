import os
import re
import stat
from dataclasses import dataclass
from enum import StrEnum
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import uuid4

from claimiq.core.config import Settings, get_settings
from claimiq.core.exceptions import ErrorCode, StorageError
from claimiq.core.filesystem import check_private_file

_CHUNK_SIZE = 1024 * 1024
_MAX_ID_ATTEMPTS = 8
_SAFE_SUFFIX = re.compile(r"\.[a-z0-9]{1,12}")
_STORAGE_ID = re.compile(r"[0-9a-f]{32}(?:\.[a-z0-9]{1,12})?")


def initialize_storage(settings: Settings | None = None) -> None:
    """Create the directories required by ClaimIQ."""

    if settings is None:
        settings = get_settings()

    directories = (
        settings.data_dir,
        settings.database_dir,
        settings.policy_documents_dir,
        settings.claim_documents_dir,
        settings.indexes_dir,
        settings.exports_dir,
        settings.logs_dir,
        settings.temp_dir,
    )

    for directory in directories:
        if (
            directory.is_symlink()
            or directory.is_junction()
            or directory.resolve() != directory
        ):
            raise StorageError(ErrorCode.INVALID_STORAGE_REFERENCE)
    for directory in directories:
        directory.mkdir(
            parents=True,
            exist_ok=True,
        )


class DocumentCategory(StrEnum):
    POLICY = "policy"
    CLAIM = "claim"


@dataclass(frozen=True, slots=True)
class ManagedFile:
    storage_id: str
    relative_path: Path
    original_filename: str
    size_bytes: int
    sha256: str


@dataclass(frozen=True, slots=True)
class SelectedSource:
    """A file and parent identity established by a restricted caller."""

    path: Path
    file_stat: os.stat_result
    parent_stat: os.stat_result

    def verify(self, file_stat: os.stat_result) -> None:
        try:
            parent = self.path.parent.lstat()
        except OSError as exc:
            raise StorageError(ErrorCode.INVALID_SOURCE) from exc
        if (
            not os.path.samestat(self.file_stat, file_stat)
            or file_stat.st_nlink != 1
            or not stat.S_ISREG(file_stat.st_mode)
            or getattr(file_stat, "st_file_attributes", 0)
            & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or (file_stat.st_size, file_stat.st_mtime_ns)
            != (self.file_stat.st_size, self.file_stat.st_mtime_ns)
            or not os.path.samestat(self.parent_stat, parent)
            or not stat.S_ISDIR(parent.st_mode)
            or getattr(parent, "st_file_attributes", 0)
            & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            raise StorageError(ErrorCode.INVALID_SOURCE)


class LocalStorage:
    """Manage individual files in the workspace's document directories."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def initialize(self) -> None:
        """Initialize the workspace and reject redirected document directories."""
        try:
            for category in DocumentCategory:
                self._directory(category)
            initialize_storage(self.settings)
        except OSError as exc:
            raise StorageError() from exc

    def _directory(self, category: DocumentCategory) -> Path:
        match category:
            case DocumentCategory.POLICY:
                directory = self.settings.policy_documents_dir
            case DocumentCategory.CLAIM:
                directory = self.settings.claim_documents_dir
            case _:
                raise StorageError(ErrorCode.INVALID_STORAGE_REFERENCE)

        # Check each component, including links that resolve back into the workspace.
        for path in (directory, self.settings.documents_dir, self.settings.data_dir):
            if path.is_symlink() or path.is_junction() or path.resolve() != path:
                raise StorageError(ErrorCode.INVALID_STORAGE_REFERENCE)
        return directory

    def import_file(
        self,
        source_path: str | Path | SelectedSource,
        category: DocumentCategory,
        *,
        expected_sha256: str | None = None,
    ) -> ManagedFile:
        """Copy a regular file, rejecting a symlink at the source filename."""
        selection = source_path if isinstance(source_path, SelectedSource) else None
        try:
            source = selection.path if selection else Path(source_path).expanduser()
            source_stat = source.lstat()
            if selection:
                selection.verify(source_stat)
        except (OSError, ValueError, RuntimeError) as exc:
            raise StorageError(ErrorCode.INVALID_SOURCE) from exc
        if not stat.S_ISREG(source_stat.st_mode):
            raise StorageError(ErrorCode.INVALID_SOURCE)

        limit = self.settings.max_file_size_bytes
        if source_stat.st_size > limit:
            raise StorageError(ErrorCode.FILE_TOO_LARGE)

        suffix = source.suffix.lower()
        if not _SAFE_SUFFIX.fullmatch(suffix):
            suffix = ""

        digest = sha256()
        size = 0
        staging_path = None
        try:
            directory = self._directory(category)
            with source.open("rb") as input_file:
                opened_stat = os.fstat(input_file.fileno())
                if not stat.S_ISREG(opened_stat.st_mode) or not os.path.samestat(
                    source_stat, opened_stat
                ):
                    raise StorageError(ErrorCode.INVALID_SOURCE)
                if selection:
                    selection.verify(opened_stat)
                with NamedTemporaryFile(
                    dir=directory, prefix=".import-", delete=False
                ) as output:
                    staging_path = Path(output.name)
                    while chunk := input_file.read(_CHUNK_SIZE):
                        size += len(chunk)
                        if size > limit:
                            raise StorageError(ErrorCode.FILE_TOO_LARGE)
                        output.write(chunk)
                        digest.update(chunk)
                if selection:
                    selection.verify(os.fstat(input_file.fileno()))

            checksum = digest.hexdigest()
            if expected_sha256 is not None and checksum != expected_sha256:
                raise StorageError(ErrorCode.SOURCE_CHECKSUM_MISMATCH)
            destination = self._publish(staging_path, directory, suffix)
        except BaseException as exc:
            if staging_path is not None:
                try:
                    staging_path.unlink(missing_ok=True)
                except OSError:
                    exc.add_note("The staging file also failed to clean up.")
            if isinstance(exc, OSError):
                raise StorageError() from exc
            raise

        try:
            staging_path.unlink(missing_ok=True)
        except OSError as exc:
            # A failed import should not leave a managed name behind.
            try:
                destination.unlink(missing_ok=True)
            except OSError:
                exc.add_note("The published file also failed to clean up.")
            raise StorageError() from exc

        return ManagedFile(
            storage_id=destination.name,
            relative_path=destination.relative_to(self.settings.data_dir),
            original_filename=source.name,
            size_bytes=size,
            sha256=checksum,
        )

    @staticmethod
    def _publish(staging_path: Path, directory: Path, suffix: str) -> Path:
        for _ in range(_MAX_ID_ATTEMPTS):
            destination = directory / f"{uuid4().hex}{suffix}"
            try:
                # Windows rename fails if the target exists. POSIX rename replaces
                # it, so publish with a no-replace hard link there.
                if os.name == "nt":
                    staging_path.rename(destination)
                else:
                    os.link(staging_path, destination)
            except FileExistsError:
                continue
            return destination

        raise FileExistsError("Could not allocate a managed file identifier.")

    def _managed_path(self, category: DocumentCategory, storage_id: str) -> Path:
        if not isinstance(storage_id, str) or not _STORAGE_ID.fullmatch(storage_id):
            raise StorageError(ErrorCode.INVALID_STORAGE_REFERENCE)
        return self._directory(category) / storage_id

    def lookup(self, category: DocumentCategory, storage_id: str) -> Path:
        """Locate an existing regular file by category and generated identifier."""
        try:
            path = self._managed_path(category, storage_id)
            try:
                info = check_private_file(path)
            except OSError as exc:
                raise StorageError(ErrorCode.INVALID_STORAGE_REFERENCE) from exc
            if info is None:
                raise StorageError(ErrorCode.MANAGED_FILE_NOT_FOUND)
        except FileNotFoundError as exc:
            raise StorageError(ErrorCode.MANAGED_FILE_NOT_FOUND) from exc
        except OSError as exc:
            raise StorageError() from exc
        return path

    def delete(self, category: DocumentCategory, storage_id: str) -> None:
        """Delete a managed file by identifier."""
        try:
            self.lookup(category, storage_id).unlink()
        except FileNotFoundError as exc:
            raise StorageError(ErrorCode.MANAGED_FILE_NOT_FOUND) from exc
        except OSError as exc:
            raise StorageError() from exc

    def verify(
        self, category: DocumentCategory, storage_id: str, *, size: int, checksum: str
    ) -> Path:
        path = self.lookup(category, storage_id)
        if size < 0:
            raise StorageError(ErrorCode.MANAGED_FILE_CHANGED)
        try:
            before = check_private_file(path)
            if before is None:
                raise StorageError(ErrorCode.MANAGED_FILE_NOT_FOUND)
            with path.open("rb") as stream:
                opened = os.fstat(stream.fileno())
                if not os.path.samestat(before, opened) or opened.st_size != size:
                    raise StorageError(ErrorCode.MANAGED_FILE_CHANGED)
                digest = sha256()
                remaining = size
                while remaining:
                    chunk = stream.read(min(remaining, _CHUNK_SIZE))
                    if not chunk:
                        raise StorageError(ErrorCode.MANAGED_FILE_CHANGED)
                    digest.update(chunk)
                    remaining -= len(chunk)
                after = os.fstat(stream.fileno())
                current = check_private_file(path)
                if (
                    stream.read(1)
                    or current is None
                    or not os.path.samestat(before, current)
                    or after.st_size != size
                    or after.st_mtime_ns != before.st_mtime_ns
                    or current.st_mtime_ns != before.st_mtime_ns
                    or digest.hexdigest() != checksum
                ):
                    raise StorageError(ErrorCode.MANAGED_FILE_CHANGED)
        except FileNotFoundError as exc:
            raise StorageError(ErrorCode.MANAGED_FILE_NOT_FOUND) from exc
        except OSError as exc:
            raise StorageError() from exc
        return path
