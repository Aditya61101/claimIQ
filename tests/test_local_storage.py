import os
import stat
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest
from claimiq.core.config import Settings
from claimiq.core.exceptions import ErrorCode, StorageError
from claimiq.storage import local
from claimiq.storage.local import DocumentCategory, LocalStorage

CLAIM = DocumentCategory.CLAIM
POLICY = DocumentCategory.POLICY


@pytest.fixture
def storage(tmp_path):
    storage = LocalStorage(Settings(data_dir=tmp_path / "workspace"))
    storage.initialize()
    return storage


def test_directory_initialization_is_idempotent_and_preserves_files(storage):
    settings = storage.settings
    directories = (
        settings.database_dir,
        settings.claim_documents_dir,
        settings.policy_documents_dir,
        settings.indexes_dir,
        settings.exports_dir,
        settings.logs_dir,
        settings.temp_dir,
    )
    assert all(directory.is_dir() for directory in directories)
    existing = settings.claim_documents_dir / "existing.txt"
    existing.write_bytes(b"keep")
    storage.initialize()
    assert existing.read_bytes() == b"keep"


def test_initialize_storage_uses_default_settings(tmp_path, monkeypatch):
    settings = Settings(data_dir=tmp_path / "workspace")
    monkeypatch.setattr(local, "get_settings", lambda: settings)
    local.initialize_storage()
    assert settings.policy_documents_dir.is_dir()
    assert settings.claim_documents_dir.is_dir()


@pytest.mark.parametrize("category", [CLAIM, POLICY])
def test_import_unicode_filename_streams_and_reports_metadata(
    storage, tmp_path, category
):
    source = tmp_path / "r\u00e9sum\u00e9-\u8cc7\u6599.TXT"
    payload = b"synthetic document\n" * 100_000
    source.write_bytes(payload)
    imported = storage.import_file(source, category)
    path = storage.lookup(category, imported.storage_id)

    assert imported.size_bytes == len(payload)
    assert imported.sha256 == sha256(payload).hexdigest()
    assert imported.original_filename == source.name
    assert UUID(path.stem).version == 4
    assert path.suffix == ".txt"
    category_directory = "claims" if category == CLAIM else "policies"
    assert imported.relative_path == Path("documents", category_directory, path.name)
    assert path == storage.settings.data_dir / imported.relative_path
    assert source.read_bytes() == path.read_bytes() == payload
    assert not list(path.parent.glob(".import-*"))


def test_repeated_imports_use_separate_names(storage, tmp_path):
    source = tmp_path / "document.txt"
    source.write_bytes(b"synthetic")
    first = storage.import_file(source, CLAIM)
    second = storage.import_file(source, CLAIM)
    assert first.storage_id != second.storage_id
    assert first.sha256 == second.sha256


def test_name_collision_never_overwrites_existing_file(storage, tmp_path, monkeypatch):
    existing_id = UUID(int=1)
    next_id = UUID(int=2)
    identifiers = iter((existing_id, next_id))
    monkeypatch.setattr(local, "uuid4", lambda: next(identifiers))

    existing = storage.settings.claim_documents_dir / f"{existing_id.hex}.txt"
    existing.write_bytes(b"keep")
    source = tmp_path / "document.txt"
    source.write_bytes(b"import")

    imported = storage.import_file(source, CLAIM)
    assert existing.read_bytes() == b"keep"
    assert imported.storage_id == f"{next_id.hex}.txt"


@pytest.mark.parametrize("source_kind", ["missing", "directory", "invalid"])
def test_invalid_sources_are_rejected(storage, tmp_path, source_kind):
    source = tmp_path / "source"
    if source_kind == "directory":
        source.mkdir()
    elif source_kind == "invalid":
        source = "\0invalid"
    with pytest.raises(StorageError) as error:
        storage.import_file(source, CLAIM)
    assert error.value.code is ErrorCode.INVALID_SOURCE
    assert str(tmp_path) not in str(error.value)
    assert not list(storage.settings.claim_documents_dir.iterdir())


def test_size_limit_rejects_oversized_files_and_accepts_exact_limit(tmp_path):
    storage = LocalStorage(
        Settings(data_dir=tmp_path / "workspace", max_file_size_bytes=4)
    )
    storage.initialize()
    source = tmp_path / "source.txt"
    source.write_bytes(b"1234")
    assert storage.import_file(source, CLAIM).size_bytes == 4

    source.write_bytes(b"12345")
    with pytest.raises(StorageError) as error:
        storage.import_file(source, CLAIM)
    assert error.value.code is ErrorCode.FILE_TOO_LARGE
    assert len(list(storage.settings.claim_documents_dir.iterdir())) == 1


@pytest.mark.parametrize("fail_to_clean_staging", [False, True])
def test_streaming_size_check_rejects_source_growth(
    tmp_path, monkeypatch, fail_to_clean_staging
):
    storage = LocalStorage(
        Settings(data_dir=tmp_path / "workspace", max_file_size_bytes=4)
    )
    storage.initialize()
    source = tmp_path / "growing.txt"
    source.write_bytes(b"1234")
    open_file = Path.open

    def grow_then_open(path, *args, **kwargs):
        if path == source and args == ("rb",):
            with open_file(path, "ab") as output:
                output.write(b"5")
        return open_file(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", grow_then_open)
    monkeypatch.setattr(local, "_CHUNK_SIZE", 2)
    if fail_to_clean_staging:
        original_unlink = Path.unlink

        def deny_unlink(path, *, missing_ok=False):
            if path.name.startswith(".import-"):
                raise PermissionError("staging cleanup failed")
            return original_unlink(path, missing_ok=missing_ok)

        monkeypatch.setattr(Path, "unlink", deny_unlink)
    with pytest.raises(StorageError) as error:
        storage.import_file(source, CLAIM)
    assert error.value.code is ErrorCode.FILE_TOO_LARGE
    files = list(storage.settings.claim_documents_dir.iterdir())
    if fail_to_clean_staging:
        assert len(files) == 1
        assert files[0].name.startswith(".import-")
        assert error.value.__notes__ == ["The staging file also failed to clean up."]
    else:
        assert not files


def test_import_rejects_file_replaced_after_lstat(storage, tmp_path, monkeypatch):
    source = tmp_path / "source.txt"
    source.write_bytes(b"original")
    replacement = tmp_path / "replacement.txt"
    replacement.write_bytes(b"replacement")
    original_open = Path.open

    def replace_then_open(path, *args, **kwargs):
        if path == source:
            replacement.replace(source)
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", replace_then_open)
    with pytest.raises(StorageError) as error:
        storage.import_file(source, CLAIM)
    assert error.value.code is ErrorCode.INVALID_SOURCE
    assert not list(storage.settings.claim_documents_dir.iterdir())


def test_cleanup_failure_after_publication_rolls_back_managed_name(
    storage, tmp_path, monkeypatch
):
    source = tmp_path / "source.txt"
    source.write_bytes(b"synthetic")
    original_unlink = Path.unlink
    failure = PermissionError("staging cleanup failed")

    def fail_staging_unlink(path, *args, **kwargs):
        if path.name.startswith(".import-"):
            raise failure
        return original_unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", fail_staging_unlink)
    with pytest.raises(StorageError) as error:
        storage.import_file(source, CLAIM)
    assert error.value.__cause__ is failure
    assert all(
        path.name.startswith(".import-")
        for path in storage.settings.claim_documents_dir.iterdir()
    )


@pytest.mark.parametrize(
    "reference", ["../outside.txt", r"..\outside.txt", "/outside", "other.txt", ""]
)
def test_lookup_and_delete_reject_arbitrary_paths(storage, reference):
    for operation in (storage.lookup, storage.delete):
        with pytest.raises(StorageError) as error:
            operation(CLAIM, reference)
        assert error.value.code is ErrorCode.INVALID_STORAGE_REFERENCE


def test_invalid_category_cannot_select_a_directory(storage, tmp_path):
    source = tmp_path / "source"
    source.touch()
    with pytest.raises(StorageError) as error:
        storage.import_file(source, "../outside")
    assert error.value.code is ErrorCode.INVALID_STORAGE_REFERENCE


def test_lookup_and_delete_are_scoped_to_category_and_identifier(storage, tmp_path):
    source = tmp_path / "source"
    source.write_bytes(b"managed")
    unmanaged = storage.settings.claim_documents_dir / "unmanaged.txt"
    unmanaged.write_bytes(b"keep")
    imported = storage.import_file(source, CLAIM)
    managed = storage.lookup(CLAIM, imported.storage_id)
    assert managed.read_bytes() == b"managed"

    with pytest.raises(StorageError) as wrong_category:
        storage.lookup(POLICY, imported.storage_id)
    assert wrong_category.value.code is ErrorCode.MANAGED_FILE_NOT_FOUND

    storage.delete(CLAIM, imported.storage_id)
    for operation in (storage.lookup, storage.delete):
        with pytest.raises(StorageError) as missing:
            operation(CLAIM, imported.storage_id)
        assert missing.value.code is ErrorCode.MANAGED_FILE_NOT_FOUND
    assert not managed.exists()
    assert unmanaged.read_bytes() == b"keep"
    assert source.read_bytes() == b"managed"


def make_symlink(link, target, *, directory=False):
    try:
        link.symlink_to(target, target_is_directory=directory)
    except (NotImplementedError, OSError) as exc:
        pytest.skip(f"Symlinks unavailable in this environment: {exc}")


def test_symlink_source_and_managed_leaf_are_rejected(storage, tmp_path):
    target = tmp_path / "target.txt"
    target.write_bytes(b"keep")
    link = storage.settings.claim_documents_dir / f"{UUID(int=1).hex}.txt"
    make_symlink(link, target)

    with pytest.raises(StorageError) as invalid_source:
        storage.import_file(link, CLAIM)
    assert invalid_source.value.code is ErrorCode.INVALID_SOURCE
    for operation in (storage.lookup, storage.delete):
        with pytest.raises(StorageError) as invalid_reference:
            operation(CLAIM, link.name)
        assert invalid_reference.value.code is ErrorCode.INVALID_STORAGE_REFERENCE
    assert target.read_bytes() == b"keep"
    assert link.is_symlink()


def test_redirected_managed_directory_is_rejected_before_initialization(tmp_path):
    settings = Settings(data_dir=tmp_path / "workspace")
    settings.data_dir.mkdir()
    target = tmp_path / "other-dir"
    target.mkdir()
    make_symlink(settings.documents_dir, target, directory=True)
    storage = LocalStorage(settings)

    with pytest.raises(StorageError) as invalid_directory:
        storage.initialize()
    assert invalid_directory.value.code is ErrorCode.INVALID_STORAGE_REFERENCE
    assert not list(target.iterdir())


def test_source_parent_symlink_is_allowed(storage, tmp_path):
    directory = tmp_path / "supplied-dir"
    directory.mkdir()
    (directory / "source.txt").write_bytes(b"synthetic")
    alias = tmp_path / "alias"
    make_symlink(alias, directory, directory=True)

    imported = storage.import_file(alias / "source.txt", CLAIM)
    assert storage.lookup(CLAIM, imported.storage_id).read_bytes() == b"synthetic"


def test_publication_failure_cleans_staging_and_preserves_other_files(
    storage, tmp_path, monkeypatch
):
    source = tmp_path / "source.txt"
    source.write_bytes(b"complete synthetic file")
    existing = storage.settings.claim_documents_dir / "existing.txt"
    existing.write_bytes(b"keep")

    def fail_to_publish(staging_path, destination):
        assert staging_path.read_bytes() == source.read_bytes()
        assert not destination.exists()
        raise PermissionError(str(destination))

    if os.name == "nt":
        monkeypatch.setattr(Path, "rename", fail_to_publish)
    else:
        monkeypatch.setattr(local.os, "link", fail_to_publish)
    with pytest.raises(StorageError) as error:
        storage.import_file(source, CLAIM)
    assert error.value.code is ErrorCode.STORAGE_ERROR
    assert isinstance(error.value.__cause__, PermissionError)
    assert str(tmp_path) not in str(error.value)
    assert list(storage.settings.claim_documents_dir.iterdir()) == [existing]
    assert existing.read_bytes() == b"keep"


def test_link_metadata_rejects_source_and_managed_leaf(storage, tmp_path, monkeypatch):
    identifier = f"{UUID(int=7).hex}.txt"
    managed_path = storage.settings.claim_documents_dir / identifier
    source = tmp_path / "source.txt"
    lstat = Path.lstat

    def simulate_symlink(path):
        if path in (source, managed_path):
            return SimpleNamespace(st_mode=stat.S_IFLNK)
        return lstat(path)

    monkeypatch.setattr(Path, "lstat", simulate_symlink)

    with pytest.raises(StorageError) as source_error:
        storage.import_file(source, CLAIM)
    assert source_error.value.code is ErrorCode.INVALID_SOURCE
    for operation in (storage.lookup, storage.delete):
        with pytest.raises(StorageError) as reference_error:
            operation(CLAIM, identifier)
        assert reference_error.value.code is ErrorCode.INVALID_STORAGE_REFERENCE


@pytest.mark.parametrize("link_check", ["is_symlink", "is_junction"])
def test_redirect_metadata_rejects_managed_ancestor(tmp_path, monkeypatch, link_check):
    settings = Settings(data_dir=tmp_path / "workspace")
    check = getattr(Path, link_check)

    def simulate_redirect(path):
        return path == settings.documents_dir or check(path)

    monkeypatch.setattr(Path, link_check, simulate_redirect)
    with pytest.raises(StorageError) as error:
        LocalStorage(settings).initialize()
    assert error.value.code is ErrorCode.INVALID_STORAGE_REFERENCE
    assert not settings.data_dir.exists()


def test_non_document_directory_redirect_is_rejected(tmp_path):
    settings = Settings(data_dir=tmp_path / "workspace")
    settings.data_dir.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    make_symlink(settings.temp_dir, outside, directory=True)
    with pytest.raises(StorageError) as error:
        LocalStorage(settings).initialize()
    assert error.value.code is ErrorCode.INVALID_STORAGE_REFERENCE
    assert not list(outside.iterdir())


def test_managed_hardlink_is_rejected(storage, tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"private")
    path = storage.settings.claim_documents_dir / f"{UUID(int=7).hex}.txt"
    try:
        os.link(outside, path)
    except OSError as exc:
        pytest.skip(f"Hard links unavailable: {exc}")
    with pytest.raises(StorageError) as error:
        storage.lookup(CLAIM, path.name)
    assert error.value.code is ErrorCode.INVALID_STORAGE_REFERENCE
    assert outside.read_bytes() == b"private"


def test_verify_rejects_replaced_file_with_identical_bytes(
    storage, tmp_path, monkeypatch
):
    source = tmp_path / "document.txt"
    source.write_bytes(b"synthetic")
    managed = storage.import_file(source, CLAIM)
    path = storage.lookup(CLAIM, managed.storage_id)
    replacement = tmp_path / "replacement.txt"
    replacement.write_bytes(source.read_bytes())
    original_open = Path.open

    def replace_then_open(candidate, *args, **kwargs):
        if candidate == path:
            replacement.replace(path)
        return original_open(candidate, *args, **kwargs)

    monkeypatch.setattr(Path, "open", replace_then_open)
    with pytest.raises(StorageError) as error:
        storage.verify(
            CLAIM, managed.storage_id, size=managed.size_bytes, checksum=managed.sha256
        )
    assert error.value.code is ErrorCode.MANAGED_FILE_CHANGED
