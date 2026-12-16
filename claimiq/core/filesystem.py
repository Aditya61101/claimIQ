"""Preflight workspace-owned paths without following a redirected leaf."""

import os
import stat
from pathlib import Path


def _plain(info: os.stat_result, kind) -> bool:
    return kind(info.st_mode) and not (
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def check_directory(path: Path) -> None:
    # Paths are absolute, normalized workspace paths. Missing directories are
    # allowed before initialization, but existing ancestors must not redirect.
    try:
        redirected = path.is_symlink() or path.is_junction() or path.resolve() != path
    except RuntimeError as exc:
        raise OSError("A workspace directory cannot be resolved.") from exc
    if redirected:
        raise OSError("A workspace directory is redirected.")
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    if not _plain(info, stat.S_ISDIR):
        raise OSError("A workspace directory is not a plain directory.")


def check_private_file(path: Path) -> os.stat_result | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not _plain(info, stat.S_ISREG) or info.st_nlink != 1:
        raise OSError("A workspace file is not a private regular file.")
    return info


def check_sqlite_paths(path: Path) -> None:
    check_directory(path.parent)
    for suffix in ("", "-wal", "-shm", "-journal"):
        check_private_file(path.with_name(path.name + suffix))
