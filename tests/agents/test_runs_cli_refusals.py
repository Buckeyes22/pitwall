"""``pitwall agents runs`` refuses cleanly outside a Git repository.

Each handler resolves the queue directory through Git before it can do any work, so a
directory that is not a repository must produce the same one-line ``pitwall agents:``
refusal as ``runs list`` rather than an uncaught ``WorkspaceError`` traceback.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

RUNS_COMMANDS = (
    pytest.param(["runs", "deliver", "X"], id="deliver"),
    pytest.param(["runs", "merge", "X"], id="merge"),
    pytest.param(["runs", "land"], id="land"),
    pytest.param(["runs", "evidence", "ABC"], id="evidence"),
)


@pytest.mark.parametrize("argv", RUNS_COMMANDS)
def test_runs_command_refuses_outside_git(argv: list[str], tmp_path: Path) -> None:
    workdir = tmp_path / "not-a-repo"
    workdir.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    env = {
        **os.environ,
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "XDG_STATE_HOME": str(home / ".local" / "state"),
        "XDG_DATA_HOME": str(home / ".local" / "share"),
        "XDG_CACHE_HOME": str(home / ".cache"),
    }
    # The worktree itself may live inside a repository; the test directory must not.
    assert (
        subprocess.run(
            ["git", "rev-parse", "--git-dir"], cwd=workdir, capture_output=True
        ).returncode
        != 0
    )

    result = subprocess.run(
        [sys.executable, "-m", "pitwall.agents", *argv],
        cwd=workdir,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )

    assert result.returncode == 1, result.stderr[-800:]
    assert result.stderr.startswith("pitwall agents:"), result.stderr[-800:]
    assert "not a git repository" in result.stderr, result.stderr[-800:]
    assert "Traceback" not in result.stderr, result.stderr[-800:]
