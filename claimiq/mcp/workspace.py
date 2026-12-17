import os
import stat
from dataclasses import dataclass
from pathlib import Path

from claimiq.application import Application
from claimiq.core.config import Settings
from claimiq.core.exceptions import ErrorCode, IncompatibleSchemaError, StorageError
from claimiq.core.migrations import MigrationManager, SchemaStatus
from claimiq.mcp.contracts import WorkspaceStatus
from claimiq.services import Services
from claimiq.services.common import DomainError
from claimiq.storage.local import SelectedSource

_MARKER = ".claimiq-mcp-synthetic-v1"


def _plain(info: os.stat_result, kind) -> bool:
    return kind(info.st_mode) and not (
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _designated(root: Path) -> bool:
    try:
        marker = (root / _MARKER).lstat()
    except OSError:
        return False
    return _plain(marker, stat.S_ISREG) and marker.st_size == 0 and marker.st_nlink == 1


def designate_demo(root: Path) -> bool:
    """Only an empty workspace can be newly designated by this adapter."""
    root.mkdir(exist_ok=True, parents=True)
    if _designated(root):
        return True
    if not any(root.iterdir()):
        try:
            (root / _MARKER).touch(exist_ok=False)
        except FileExistsError:
            pass
    return _designated(root)


def _safe_entry(path: Path, *, directory: bool) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return True
    except OSError:
        return False
    if directory:
        return _plain(info, stat.S_ISDIR)
    return _plain(info, stat.S_ISREG) and info.st_nlink == 1


def isolated_workspace(settings: Settings) -> bool:
    # Check parents before any child lookups. SQLite also opens its sidecars.
    directories = (
        settings.data_dir,
        settings.database_dir,
        settings.database_dir / "evaluation-locks",
        settings.documents_dir,
        settings.policy_documents_dir,
        settings.claim_documents_dir,
        settings.logs_dir,
        settings.indexes_dir,
        settings.exports_dir,
        settings.temp_dir,
        settings.temp_dir / "extraction-slots",
    )
    log = settings.logs_dir / "claimiq.log"
    files = (
        *(
            path.with_name(path.name + suffix)
            for path in (settings.database_path, settings.checkpoint_path)
            for suffix in ("", "-wal", "-shm", "-journal")
        ),
        log,
        *(log.with_suffix(f".log.{index}") for index in range(1, 4)),
        *(
            settings.temp_dir / "extraction-slots" / f"{index}.lock"
            for index in range(2)
        ),
    )
    return (
        all(_safe_entry(path, directory=True) for path in directories)
        and _designated(settings.data_dir)
        and all(_safe_entry(path, directory=False) for path in files)
    )


@dataclass(frozen=True, slots=True)
class Workspace:
    settings: Settings
    sharing_enabled: bool
    application: Application | None

    def _can_share(self) -> bool:
        return self.sharing_enabled and isolated_workspace(self.settings)

    def require_sharing(self) -> None:
        if not self._can_share():
            raise DomainError(ErrorCode.CONFIGURATION_ERROR)

    @property
    def services(self) -> Services:
        self.require_sharing()
        if self.application is None:
            if self.status().schema_status != SchemaStatus.CURRENT:
                raise IncompatibleSchemaError()
            raise DomainError(ErrorCode.INITIALIZATION_ERROR)
        return self.application.services

    def status(self, *, initialize: bool = False) -> WorkspaceStatus:
        if not self._can_share():
            return WorkspaceStatus(
                sharing_enabled=False,
                schema_status=None,
                current_revision=None,
                target_revision=None,
            )
        manager = MigrationManager(self.settings)
        state = manager.upgrade_to_head() if initialize else manager.inspect()
        return WorkspaceStatus(
            sharing_enabled=True,
            schema_status=state.status,
            current_revision=state.current_revision,
            target_revision=state.target_revision,
        )

    def import_source(self, filename: str) -> SelectedSource:
        self.require_sharing()
        inbox = self.settings.data_dir / "inbox"
        source = inbox / filename
        try:
            if (
                filename in {".", ".."}
                or source.name != filename
                or (os.name == "nt" and os.path.isreserved(filename))
            ):
                raise StorageError(ErrorCode.INVALID_SOURCE)
            parent = inbox.lstat()
            if not _plain(parent, stat.S_ISDIR):
                raise StorageError(ErrorCode.INVALID_SOURCE)
            entry = source.lstat()
            if (
                not _plain(entry, stat.S_ISREG)
                or entry.st_nlink != 1
                or not os.path.samestat(parent, inbox.lstat())
            ):
                raise StorageError(ErrorCode.INVALID_SOURCE)
        except (OSError, ValueError) as exc:
            raise StorageError(ErrorCode.INVALID_SOURCE) from exc
        return SelectedSource(source, entry, parent)

    def prepare_inbox(self) -> Path:
        """Expose only the designated workspace's staging destination."""
        self.require_sharing()
        inbox = self.settings.data_dir / "inbox"
        try:
            inbox.mkdir(exist_ok=True)
            if not _plain(inbox.lstat(), stat.S_ISDIR):
                raise StorageError(ErrorCode.INVALID_SOURCE)
        except OSError as exc:
            raise StorageError(ErrorCode.INVALID_SOURCE) from exc
        return inbox
