"""Bound incoming stdio frames before the MCP SDK decodes JSON."""

import os
from collections.abc import Iterator
from contextlib import contextmanager
from typing import BinaryIO

import anyio
from mcp.os.win32.utilities import rebind_std_handle_to_fd

# A tool accepts at most 2 MiB encoded arguments. A larger raw-frame ceiling
# accommodates JSON escaping, protocol metadata and formatting by MCP clients.
MAX_FRAME_BYTES = 16 * 1024 * 1024


class FrameLimitError(ValueError):
    """A raw stdio frame exceeded the connection's byte budget."""


class BoundedInput:
    def __init__(self, source: BinaryIO, limit: int = MAX_FRAME_BYTES) -> None:
        self.source = source
        self.limit = limit

    def _readline(self) -> str:
        frame = self.source.readline(self.limit + 1)
        if len(frame) > self.limit:
            # Fail the connection rather than buffering/draining an unbounded
            # frame or attempting to resynchronize a malformed stream.
            raise FrameLimitError("MCP frame exceeds its byte budget.")
        return frame.decode("utf-8", errors="strict")

    def __aiter__(self):
        return self

    async def __anext__(self) -> str:
        line = await anyio.to_thread.run_sync(self._readline)
        if not line:
            raise StopAsyncIteration
        return line


@contextmanager
def bounded_stdin() -> Iterator[BoundedInput]:
    """Claim CLI stdin; only the transport may read its private duplicate.

    The SDK still owns stdout diversion and all MCP framing/dispatch. Explicit
    stdin skips the SDK's stdin claim, so divert the standard descriptor here.
    This is a single CLI process, not a library-level transport factory.
    """
    private_fd = os.dup(0)
    try:
        null_fd = os.open(os.devnull, os.O_RDONLY)
        try:
            os.dup2(null_fd, 0)
        finally:
            os.close(null_fd)
        rebind_std_handle_to_fd(0)
        with os.fdopen(private_fd, "rb", closefd=False) as source:
            yield BoundedInput(source)
    finally:
        try:
            os.dup2(private_fd, 0)
            rebind_std_handle_to_fd(0)
        finally:
            os.close(private_fd)
