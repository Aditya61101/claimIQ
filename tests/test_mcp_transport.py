import os
import subprocess
import sys
from io import BytesIO

import anyio
import pytest
from claimiq.mcp.transport import MAX_FRAME_BYTES, BoundedInput, FrameLimitError


def test_mcp_frames_are_bounded_before_decoding():
    source = BytesIO(b'{"x":1}\n' + b"\xff" * 20)
    reader = BoundedInput(source, limit=8)
    assert anyio.run(reader.__anext__) == '{"x":1}\n'
    with pytest.raises(FrameLimitError):
        anyio.run(reader.__anext__)
    assert source.tell() == 17


def test_mcp_frame_rejects_invalid_utf8_and_stops_at_eof():
    reader = BoundedInput(BytesIO(b"\xff\n"))
    with pytest.raises(UnicodeDecodeError):
        anyio.run(reader.__anext__)
    with pytest.raises(StopAsyncIteration):
        anyio.run(reader.__anext__)


def test_cli_rejects_oversized_frame_without_echoing_content(tmp_path):
    payload = b"private-frame-" + b"x" * MAX_FRAME_BYTES
    result = subprocess.run(
        [sys.executable, "-m", "claimiq.mcp.server"],
        input=payload,
        capture_output=True,
        env={**os.environ, "CLAIMIQ_DATA_DIR": str(tmp_path / "unused")},
        timeout=30,
    )
    assert result.returncode != 0
    assert b"private-frame" not in result.stdout + result.stderr
