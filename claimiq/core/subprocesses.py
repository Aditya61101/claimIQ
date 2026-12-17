"""Bound stdout from trusted local executables before accumulating it."""

import errno
import subprocess
from contextlib import suppress
from queue import Empty, Queue
from threading import Thread
from time import monotonic


class OutputLimitError(ValueError):
    """The subprocess exceeded its stdout allowance."""


def run_bounded(
    command: list[str], *, input: bytes, timeout: float, output_limit: int
) -> subprocess.CompletedProcess[bytes]:
    """Send input and drain stdout concurrently, with a deadline and byte ceiling.

    Only the direct child is managed; this is not a process-tree or OS sandbox.
    Neither stderr nor excess stdout is retained in an exception.
    """
    if timeout <= 0 or output_limit < 0:
        raise ValueError("Invalid subprocess limits.")
    deadline = monotonic() + timeout
    process = subprocess.Popen(
        command,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        bufsize=0,
        shell=False,
    )
    assert process.stdin is not None and process.stdout is not None
    stdin, stdout = process.stdin, process.stdout
    results: Queue[bytes | None | BaseException] = Queue()

    def send_input() -> None:
        try:
            with stdin:
                remaining = memoryview(input)
                while remaining:
                    written = stdin.write(remaining)
                    if not written:
                        raise OSError("Subprocess stdin write failed.")
                    remaining = remaining[written:]
        except BrokenPipeError:
            pass
        except OSError as exc:
            if exc.errno != errno.EINVAL:
                results.put(exc)
                return
        except BaseException as exc:
            results.put(exc)
            return
        results.put(None)

    def read_output() -> None:
        try:
            with stdout:
                output = bytearray()
                while True:
                    chunk = stdout.read(min(65536, output_limit - len(output) + 1))
                    if not chunk:
                        break
                    if len(output) + len(chunk) > output_limit:
                        results.put(
                            OutputLimitError("Subprocess stdout limit exceeded.")
                        )
                        return
                    output.extend(chunk)
            results.put(bytes(output))
        except BaseException as exc:
            results.put(exc)

    threads = [
        Thread(target=send_input, daemon=True),
        Thread(target=read_output, daemon=True),
    ]
    started = []
    try:
        for thread in threads:
            thread.start()
            started.append(thread)
        output = b""
        for _ in threads:
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(command, timeout)
            try:
                result = results.get(timeout=remaining)
            except Empty:
                raise subprocess.TimeoutExpired(command, timeout) from None
            if isinstance(result, BaseException):
                raise result
            if result is not None:
                output = result
        code = process.wait(timeout=max(0, deadline - monotonic()))
        return subprocess.CompletedProcess(command, code, stdout=output)
    finally:
        if process.poll() is None:
            with suppress(ProcessLookupError):
                process.kill()
            process.wait()
        for thread in started:
            thread.join(timeout=1)
        # The worker owns its pipe while active; close only unused or completed
        # endpoints. Direct children exit on kill, releasing their pipe handles.
        for thread, pipe in zip(threads, (stdin, stdout), strict=True):
            if not thread.is_alive():
                pipe.close()
