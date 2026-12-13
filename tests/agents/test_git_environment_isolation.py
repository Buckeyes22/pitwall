"""Agents tests must see the same git configuration on every machine."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

HERMETIC_VARIABLES = {
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_EDITOR": ":",
    "GIT_TERMINAL_PROMPT": "0",
}


def _init_repository(path: Path) -> Path:
    path.mkdir()
    subprocess.run(
        ["git", "init", "-q"],
        cwd=path,
        check=True,
        capture_output=True,
        text=True,
    )
    return path


def test_child_git_process_ignores_system_config(tmp_path: Path) -> None:
    """``git config --list --show-origin`` never reports the machine's /etc/gitconfig."""
    repo = _init_repository(tmp_path / "repo")

    listing = subprocess.run(
        ["git", "config", "--list", "--show-origin"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )

    origins = [line.split("\t", 1)[0] for line in listing.stdout.splitlines() if line.strip()]
    assert origins, "git reported no configuration at all"
    assert not [origin for origin in origins if origin.endswith("/etc/gitconfig")]

    dump = subprocess.run(
        [
            sys.executable,
            "-c",
            "import json, os; print(json.dumps({"
            + ", ".join(f"{name!r}: os.environ.get({name!r})" for name in HERMETIC_VARIABLES)
            + "}))",
        ],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    inherited = json.loads(dump.stdout)
    assert inherited == HERMETIC_VARIABLES


def test_git_config_system_layer_is_ignored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A system-level ``commit.gpgsign`` cannot leak into a test repository."""
    repo = _init_repository(tmp_path / "repo")
    system_config = tmp_path / "system-gitconfig"
    system_config.write_text("[commit]\n\tgpgsign = true\n")
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", str(system_config))

    result = subprocess.run(
        ["git", "config", "--get", "commit.gpgsign"],
        cwd=repo,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 1, result.stdout + result.stderr
    assert result.stdout.strip() == ""
