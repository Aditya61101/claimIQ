import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from claimiq.core.config import Settings
from claimiq.core.exceptions import StorageError
from claimiq.extraction import local, local_worker
from claimiq.extraction.ingestion import Segment, SourceUnit
from claimiq.extraction.local import LocalResult
from claimiq.extraction.types import UnitState
from claimiq.storage.local import LocalStorage


def test_local_process_busy_is_retryable(monkeypatch, tmp_path):
    calls = []

    def snapshot(*args, **kwargs):
        calls.append(True)
        return LocalResult(unit_count=1)

    monkeypatch.setattr(local, "_read_snapshot", snapshot)
    storage = LocalStorage(Settings(data_dir=tmp_path))
    storage.initialize()
    revision = SimpleNamespace(file_size_bytes=1)
    slots = local._LOCAL_PROCESS_SLOTS
    assert slots.acquire(blocking=False)
    assert slots.acquire(blocking=False)
    try:
        result = local.read_local(storage, revision, Path("test.txt"), probe=False)
        assert result.warnings == ("LOCAL_PROCESS_BUSY",)
        assert not calls
    finally:
        slots.release()
        slots.release()
    result = local.read_local(storage, revision, Path("test.txt"), probe=False)
    assert result.unit_count == 1
    assert calls == [True]


def test_workspace_slots_coordinate_across_processes(tmp_path):
    storage = LocalStorage(Settings(data_dir=tmp_path / "workspace"))
    storage.initialize()
    first = local._workspace_slot(storage.settings)
    second = local._workspace_slot(storage.settings)
    assert first is not None and second is not None
    script = """
import sys
from pathlib import Path
from claimiq.core.config import Settings
from claimiq.extraction.local import _workspace_slot
slot = _workspace_slot(Settings(data_dir=Path(sys.argv[1])))
assert (slot is None) == (sys.argv[2] == 'busy')
if slot is not None:
    slot.release()
"""
    try:
        subprocess.run(
            [sys.executable, "-c", script, str(storage.settings.data_dir), "busy"],
            check=True,
            timeout=30,
        )
        result = local.read_local(
            storage, SimpleNamespace(file_size_bytes=1), Path("test.txt"), probe=False
        )
        assert result.warnings == ("LOCAL_PROCESS_BUSY",)
    finally:
        first.release()
        second.release()
    subprocess.run(
        [sys.executable, "-c", script, str(storage.settings.data_dir), "available"],
        check=True,
        timeout=30,
    )


def test_workspace_slot_rejects_redirected_directory(tmp_path):
    storage = LocalStorage(Settings(data_dir=tmp_path / "workspace"))
    storage.initialize()
    outside = tmp_path / "outside"
    outside.mkdir()
    try:
        (storage.settings.temp_dir / "extraction-slots").symlink_to(
            outside, target_is_directory=True
        )
    except OSError as exc:
        pytest.skip(f"Directory symlinks unavailable: {exc}")
    with pytest.raises(StorageError):
        local._workspace_slot(storage.settings)
    assert not list(outside.iterdir())


def test_local_worker_does_not_publish_oversized_result(monkeypatch):
    monkeypatch.setattr(local_worker, "MAX_LOCAL_OUTPUT_BYTES", 1024)
    result = LocalResult(
        unit_count=1,
        units=(
            SourceUnit(
                position=1,
                key="document",
                state=UnitState.EXTRACTED,
                segments=(Segment(text="x" * 2048),),
            ),
        ),
    )
    encoded = local_worker._encode_result(result)
    assert len(encoded) <= 1024
    decoded = LocalResult.model_validate_json(encoded)
    assert decoded.warnings == ("LOCAL_PROCESS_FAILED",)
