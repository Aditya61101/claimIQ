import subprocess
import sys

import pytest
from claimiq.core.subprocesses import OutputLimitError, run_bounded


def test_bounded_process_drains_full_duplex_at_exact_limit():
    # A child writing more than a pipe buffer before reading stdin would
    # deadlock a sequential writer/reader.
    payload = b"x" * (256 * 1024)
    script = (
        "import sys; sys.stdout.buffer.write(b'y' * 262144); "
        "sys.stdout.buffer.flush(); "
        "assert sys.stdin.buffer.read() == b'x' * 262144"
    )
    result = run_bounded(
        [sys.executable, "-c", script],
        input=payload,
        timeout=10,
        output_limit=len(payload),
    )
    assert result.returncode == 0
    assert result.stdout == b"y" * len(payload)


def test_bounded_process_kills_overflow_before_waiting_for_exit():
    script = (
        "import sys,time; sys.stdout.buffer.write(b'x'*65536); "
        "sys.stdout.flush(); time.sleep(30)"
    )
    with pytest.raises(OutputLimitError, match="stdout limit"):
        run_bounded(
            [sys.executable, "-c", script],
            input=b"",
            timeout=10,
            output_limit=1024,
        )


def test_bounded_process_times_out_even_when_stdout_closes():
    script = "import os,time; os.close(1); time.sleep(30)"
    with pytest.raises(subprocess.TimeoutExpired) as error:
        run_bounded(
            [sys.executable, "-c", script],
            input=b"",
            timeout=0.5,
            output_limit=1024,
        )
    assert error.value.output is None


def test_bounded_process_discards_stderr_and_preserves_exit_code():
    result = run_bounded(
        [sys.executable, "-c", "import sys; sys.stderr.write('private'); sys.exit(4)"],
        input=b"",
        timeout=10,
        output_limit=0,
    )
    assert result.returncode == 4
    assert result.stdout == b""
    assert result.stderr is None
