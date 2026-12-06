"""The first base pin warns when the local base is behind its upstream (C04).

The warning is advisory: the queue still builds on the local base and never
fetches or pushes. Pinning is driven through ``_attach_base``, the same code
path a foreground queue run uses.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from pitwall.agents.queue_runner import _attach_base
from pitwall.agents.queue_store import QueueStore, queue_directory

BASE_BRANCH = "main"
_WARNING_PREFIX = "pitwall agents: warning:"


def git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def make_env(tmp_path: Path) -> dict[str, str]:
    return {"PITWALL_AGENTS_STATE_HOME": str(tmp_path / "state")}


def make_repo(path: Path) -> Path:
    path.mkdir(parents=True)
    git(path, "init", "-q", "-b", BASE_BRANCH)
    git(path, "config", "user.email", "pin-warning-tests@example.invalid")
    git(path, "config", "user.name", "Pin Warning Tests")
    (path / "base.txt").write_text("base\n", encoding="utf-8")
    git(path, "add", "base.txt")
    git(path, "commit", "-q", "-m", "initial")
    return path


def make_remote(repo: Path, tmp_path: Path) -> Path:
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", "-q", str(bare)], check=True)
    git(repo, "remote", "add", "origin", str(bare))
    git(repo, "push", "-q", "-u", "origin", BASE_BRANCH)
    return bare


def advance_remote(bare: Path, tmp_path: Path) -> str:
    clone = tmp_path / "remote-clone"
    subprocess.run(["git", "clone", "-q", "-b", BASE_BRANCH, str(bare), str(clone)], check=True)
    git(clone, "config", "user.email", "remote-tests@example.invalid")
    git(clone, "config", "user.name", "Remote Tests")
    (clone / "remote.txt").write_text("remote\n", encoding="utf-8")
    git(clone, "add", "remote.txt")
    git(clone, "commit", "-q", "-m", "remote adds remote.txt")
    git(clone, "push", "-q", "origin", BASE_BRANCH)
    return git(clone, "rev-parse", "HEAD")


class RecordingController:
    def __init__(self) -> None:
        self.base_sha: str | None = None

    def set_base(self, base_sha: str) -> None:
        self.base_sha = base_sha


def attach_base(env: dict[str, str], repo: Path) -> None:
    """Drive one ``_attach_base`` pass exactly as a queue run does."""

    store = QueueStore(env, repo)
    queue_id = store.directory.name[:12]
    normalized: dict[str, Any] = {
        "tasks": {"T-001": {"mode": "write", "merge": True}},
    }
    _attach_base(RecordingController(), store, env, repo, normalized, queue_id)


def warning_lines(err: str) -> list[str]:
    return [line for line in err.splitlines() if line.startswith(_WARNING_PREFIX)]


def test_first_pin_warns_once_when_base_is_behind(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)
    bare = make_remote(repo, tmp_path)
    advance_remote(bare, tmp_path)
    git(repo, "fetch", "-q", "origin")

    attach_base(env, repo)

    captured = capsys.readouterr()
    warnings = warning_lines(captured.err)
    assert len(warnings) == 1, captured.err
    assert "1 commit(s) behind 'origin/main'" in warnings[0]
    assert "the queue will build on the local base" in warnings[0]
    assert captured.out == ""


def test_first_pin_warns_nothing_without_an_upstream(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)

    attach_base(env, repo)

    captured = capsys.readouterr()
    assert warning_lines(captured.err) == []
    # The pin was still written.
    assert git(repo, "rev-parse", "HEAD") in (queue_directory(env, repo) / "run.json").read_text(
        encoding="utf-8"
    )


def test_first_pin_warns_nothing_when_only_ahead(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)
    make_remote(repo, tmp_path)
    (repo / "local.txt").write_text("local\n", encoding="utf-8")
    git(repo, "add", "local.txt")
    git(repo, "commit", "-q", "-m", "local commit")

    attach_base(env, repo)

    captured = capsys.readouterr()
    assert warning_lines(captured.err) == []


def test_second_pin_does_not_warn(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)
    bare = make_remote(repo, tmp_path)
    advance_remote(bare, tmp_path)
    git(repo, "fetch", "-q", "origin")

    attach_base(env, repo)
    first = capsys.readouterr()
    assert len(warning_lines(first.err)) == 1

    attach_base(env, repo)
    second = capsys.readouterr()

    assert warning_lines(second.err) == []
