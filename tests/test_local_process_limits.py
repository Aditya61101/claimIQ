from pathlib import Path
from types import SimpleNamespace

from claimiq.extraction import local, local_worker
from claimiq.extraction.ingestion import Segment, SourceUnit
from claimiq.extraction.local import LocalResult
from claimiq.extraction.types import UnitState


def test_local_process_busy_is_retryable(monkeypatch):
    calls = []

    def snapshot(*args, **kwargs):
        calls.append(True)
        return LocalResult(unit_count=1)

    monkeypatch.setattr(local, "_read_snapshot", snapshot)
    revision = SimpleNamespace(file_size_bytes=1)
    slots = local._LOCAL_PROCESS_SLOTS
    assert slots.acquire(blocking=False)
    assert slots.acquire(blocking=False)
    try:
        result = local.read_local(None, revision, Path("test.txt"), probe=False)
        assert result.warnings == ("LOCAL_PROCESS_BUSY",)
        assert not calls
    finally:
        slots.release()
        slots.release()
    result = local.read_local(None, revision, Path("test.txt"), probe=False)
    assert result.unit_count == 1
    assert calls == [True]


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
