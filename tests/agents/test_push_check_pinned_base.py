"""``push-check`` counts against the pinned base branch (audit item C03)."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
from pathlib import Path

import pytest

from pitwall.agents.push_check import push_verdict, run_push_check
from pitwall.agents.queue_store import queue_directory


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
    return {
        "PITWALL_AGENTS_STATE_HOME": str(tmp_path / "state"),
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(tmp_path / "home"),
    }


def make_repo(path: Path) -> Path:
    path.mkdir(parents=True)
    git(path, "init", "-q", "-b", "main")
    git(path, "config", "user.email", "pin-tests@example.invalid")
    git(path, "config", "user.name", "Pin Tests")
    (path / "base.txt").write_text("base\n", encoding="utf-8")
    git(path, "add", "base.txt")
    git(path, "commit", "-q", "-m", "initial")
    return path


def merge_task(repo: Path, task_id: str) -> str:
    """Create one ``--no-ff`` merge commit naming *task_id* on the base branch."""

    branch = f"task-{task_id}"
    git(repo, "checkout", "-q", "-b", branch)
    (repo / f"{branch}.txt").write_text(f"{task_id}\n", encoding="utf-8")
    git(repo, "add", f"{branch}.txt")
    git(repo, "commit", "-q", "-m", f"work {task_id}")
    git(repo, "checkout", "-q", "develop")
    git(repo, "merge", "-q", "--no-ff", "-m", f"Merge {task_id}", branch)
    return git(repo, "rev-parse", "HEAD")


@pytest.fixture
def pinned_develop_repo(tmp_path: Path) -> tuple[Path, dict[str, str]]:
    repo = make_repo(tmp_path / "repo")
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", "-q", str(bare)], check=True)
    git(repo, "remote", "add", "origin", str(bare))
    git(repo, "push", "-q", "-u", "origin", "main")

    git(repo, "checkout", "-q", "-b", "develop")
    merge_task(repo, "T-001")
    git(repo, "push", "-q", "-u", "origin", "develop")
    merge_task(repo, "T-002")
    merge_task(repo, "T-003")
    git(repo, "checkout", "-q", "main")

    env = make_env(tmp_path)
    directory = queue_directory(env, repo)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "run.json").write_text(
        json.dumps({"queueId": "queue-1", "baseBranch": "develop"}), encoding="utf-8"
    )
    return repo, env


def test_verdict_counts_the_pinned_develop_not_the_checkout(
    pinned_develop_repo: tuple[Path, dict[str, str]], capsys: pytest.CaptureFixture[str]
) -> None:
    repo, env = pinned_develop_repo
    assert git(repo, "rev-parse", "--abbrev-ref", "HEAD") == "main"

    code = run_push_check(argparse.Namespace(json_output=False), env, repo)

    self_out = capsys.readouterr()
    assert code == 0
    assert "2 merge commit(s)" in self_out.out, self_out.out
    assert "0 merge commit(s)" not in self_out.out

    pinned = push_verdict(env, repo, base_branch="develop")
    checkout = push_verdict(env, repo, base_branch="main")
    assert pinned["commits"] == 2
    assert checkout["commits"] == 0


def test_a_corrupt_run_record_still_exits_zero_with_one_line(
    pinned_develop_repo: tuple[Path, dict[str, str]], capsys: pytest.CaptureFixture[str]
) -> None:
    repo, env = pinned_develop_repo
    path = queue_directory(env, repo) / "run.json"
    path.write_text("{not json", encoding="utf-8")

    code = run_push_check(argparse.Namespace(json_output=False), env, repo)

    captured = capsys.readouterr()
    assert code == 0
    lines = [line for line in captured.err.splitlines() if line.startswith("pitwall agents:")]
    assert len(lines) == 1, captured.err
    assert str(path) in lines[0]
    assert captured.out == ""
