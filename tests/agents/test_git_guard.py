"""Tests for the executor push-blocking environment (spec 5.6)."""

from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path

from pitwall.agents.git_guard import push_block_env


def _git(
    cwd: Path, *argv: str, env: dict[str, str] | None = None, check: bool = True
) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        ["git", *argv],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
    )
    if check:
        assert result.returncode == 0, result.stderr
    return result


def _repository(tmp_path: Path) -> tuple[Path, Path]:
    """A source repository and an empty bare remote it can push to."""
    remote = tmp_path / "remote.git"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(remote))
    source = tmp_path / "source"
    source.mkdir()
    _git(source, "init", "-q", "-b", "main")
    _git(source, "config", "user.email", "tests@example.com")
    _git(source, "config", "user.name", "Git Guard Tests")
    _git(source, "remote", "add", "origin", str(remote))
    (source / "file.txt").write_text("one\n", encoding="utf-8")
    _git(source, "add", "file.txt")
    _git(source, "commit", "-q", "-m", "one")
    return source, remote


def _remote_heads(remote: Path) -> str:
    return _git(remote.parent, "ls-remote", "--heads", str(remote)).stdout.strip()


def test_plain_push_is_refused(tmp_path: Path) -> None:
    source, remote = _repository(tmp_path)
    state = tmp_path / "state"
    env = {**os.environ, **push_block_env(os.environ, state_dir=state)}

    result = _git(source, "push", "origin", "HEAD:refs/heads/main", env=env, check=False)

    assert result.returncode != 0
    assert "pitwall" in (result.stdout + result.stderr).lower()
    assert _remote_heads(remote) == ""


def test_no_verify_push_is_not_blocked(tmp_path: Path) -> None:
    # The guard is not a boundary: --no-verify deliberately skips the pre-push hook.
    source, remote = _repository(tmp_path)
    state = tmp_path / "state"
    env = {**os.environ, **push_block_env(os.environ, state_dir=state)}

    result = _git(
        source,
        "push",
        "--no-verify",
        "origin",
        "HEAD:refs/heads/main",
        env=env,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    head = _git(source, "rev-parse", "HEAD").stdout.strip()
    assert _remote_heads(remote) == f"{head}\trefs/heads/main"


def test_existing_git_config_env_is_extended(tmp_path: Path) -> None:
    source, _ = _repository(tmp_path)
    state = tmp_path / "state"
    existing = {
        **os.environ,
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "user.name",
        "GIT_CONFIG_VALUE_0": "Existing Person",
    }

    additions = push_block_env(existing, state_dir=state)

    assert additions["GIT_CONFIG_COUNT"] == "2"
    assert additions["GIT_CONFIG_KEY_1"] == "core.hooksPath"
    assert additions["GIT_CONFIG_VALUE_1"] == str(state / "queue-hooks")

    env = {**existing, **additions}
    configured_name = _git(source, "config", "--get", "user.name", env=env).stdout.strip()
    configured_hooks = _git(source, "config", "--get", "core.hooksPath", env=env).stdout.strip()
    assert configured_name == "Existing Person"
    assert configured_hooks == str(state / "queue-hooks")


def test_hook_dir_is_private_and_script_executable(tmp_path: Path) -> None:
    state = tmp_path / "state"
    additions = push_block_env(os.environ, state_dir=state)

    hook_dir = state / "queue-hooks"
    script = hook_dir / "pre-push"
    assert hook_dir.is_dir()
    assert stat.S_IMODE(hook_dir.stat().st_mode) == 0o700
    assert script.is_file()
    assert os.access(script, os.X_OK)
    assert script.read_text(encoding="utf-8").startswith("#!")
    assert additions["GIT_CONFIG_VALUE_0"] == str(hook_dir)
