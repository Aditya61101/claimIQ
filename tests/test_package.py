import os
import subprocess
import sys

import claimiq
import pytest


def test_package_version():
    assert claimiq.__version__ == "0.1.0"


@pytest.mark.parametrize(
    "module",
    [
        "claimiq.evaluation.checkpoints",
        "claimiq.evaluation.reconciliation",
        "claimiq.services.evaluation",
        "claimiq.application",
        "claimiq.mcp.server",
    ],
)
def test_independent_import_is_quiet_and_leaves_workspace_absent(tmp_path, module):
    workspace = tmp_path / "unused"
    result = subprocess.run(
        [sys.executable, "-c", f"import {module}"],
        env={**os.environ, "CLAIMIQ_DATA_DIR": str(workspace)},
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    assert result.stdout == result.stderr == ""
    assert not workspace.exists()
