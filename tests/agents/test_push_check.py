"""Push verdict for merged queue work (plan Task 19, spec 7.4).

Every test drives real Git repositories and, when a remote is needed, a local
bare repository on disk. Nothing fetches or pushes over a network: the remote
is a path, and the verdict reads the tracking ref as of the last fetch.
"""

from __future__ import annotations

import argparse
import itertools
import os
import shutil
import subprocess
from collections.abc import Mapping
from pathlib import Path

import pytest

from pitwall.agents.landing import BaseHealth
from pitwall.agents.merge import integration_branch_name
from pitwall.agents.push_check import push_verdict, register_push_check, run_push_check
from pitwall.agents.queue_store import QueueStore

BASE_BRANCH = "main"
_counter = itertools.count()


def git(repo: Path, *args: str, env: Mapping[str, str] | None = None) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
        env=dict(os.environ) if env is None else dict(env),
    )
    return result.stdout.strip()


def date_env(at: str | None) -> dict[str, str] | None:
    if at is None:
        return None
    env = dict(os.environ)
    env["GIT_AUTHOR_DATE"] = at
    env["GIT_COMMITTER_DATE"] = at
    return env


def make_env(tmp_path: Path) -> dict[str, str]:
    return {
        "PITWALL_AGENTS_STATE_HOME": str(tmp_path / "state"),
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(tmp_path / "home"),
    }


def make_repo(path: Path) -> Path:
    path.mkdir(parents=True)
    git(path, "init", "-q", "-b", BASE_BRANCH)
    git(path, "config", "user.email", "push-tests@example.invalid")
    git(path, "config", "user.name", "Push Tests")
    (path / "base.txt").write_text("base\n", encoding="utf-8")
    git(path, "add", "base.txt")
    git(path, "commit", "-q", "-m", "initial")
    return path


def make_remote(repo: Path, tmp_path: Path) -> Path:
    """Create a local bare remote, add it as origin, and push the base branch."""

    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", "-q", str(bare)], check=True)
    git(repo, "remote", "add", "origin", str(bare))
    git(repo, "push", "-q", "-u", "origin", BASE_BRANCH)
    return bare


def merge_task(
    repo: Path,
    task_id: str,
    *,
    at: str | None = None,
    filename: str | None = None,
) -> str:
    """Create one ``--no-ff`` merge commit whose subject names *task_id*."""

    branch = f"task-{task_id}-{next(_counter)}"
    name = filename or f"{branch}.txt"
    git(repo, "checkout", "-q", "-b", branch, BASE_BRANCH)
    (repo / name).write_text(f"{branch}\n", encoding="utf-8")
    git(repo, "add", name)
    env = date_env(at)
    git(repo, "commit", "-q", "-m", f"work {branch}", env=env)
    work_sha = git(repo, "rev-parse", "HEAD")
    git(repo, "checkout", "-q", BASE_BRANCH)
    git(
        repo,
        "merge",
        "--no-ff",
        "--no-edit",
        "-m",
        f"pitwall: merge {task_id} ({work_sha})",
        branch,
        env=env,
    )
    return git(repo, "rev-parse", "HEAD")


def merge_task_into_branch(repo: Path, task_id: str, target: str) -> str:
    """``--no-ff`` merge a task branch into *target*, leaving the base untouched."""

    branch = f"task-{task_id}-{next(_counter)}"
    git(repo, "checkout", "-q", "-b", branch, BASE_BRANCH)
    (repo / f"{branch}.txt").write_text(f"{branch}\n", encoding="utf-8")
    git(repo, "add", f"{branch}.txt")
    git(repo, "commit", "-q", "-m", f"work {branch}")
    work_sha = git(repo, "rev-parse", "HEAD")
    git(repo, "checkout", "-q", target)
    git(
        repo,
        "merge",
        "--no-ff",
        "--no-edit",
        "-m",
        f"pitwall: merge {task_id} ({work_sha})",
        branch,
    )
    sha = git(repo, "rev-parse", "HEAD")
    git(repo, "checkout", "-q", BASE_BRANCH)
    return sha


def set_push_config(env: Mapping[str, str], repo: Path, **values: object) -> None:
    QueueStore(env, repo).set_config("push", values)


def push_remote_ahead(repo: Path) -> str:
    """Point ``origin/main`` at a commit the local base does not contain."""

    branch = f"remote-ahead-{next(_counter)}"
    git(repo, "checkout", "-q", "-b", branch, BASE_BRANCH)
    (repo / f"{branch}.txt").write_text("remote\n", encoding="utf-8")
    git(repo, "add", f"{branch}.txt")
    git(repo, "commit", "-q", "-m", "remote work")
    sha = git(repo, "rev-parse", "HEAD")
    git(repo, "checkout", "-q", BASE_BRANCH)
    git(repo, "update-ref", "refs/remotes/origin/main", sha)
    return sha


def test_nothing_when_nothing_unpushed(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    repo = make_repo(tmp_path / "repo")
    make_remote(repo, tmp_path)

    result = push_verdict(env, repo, base_branch=BASE_BRANCH)

    assert result["verdict"] == "NOTHING"
    assert result["merged_tasks"] == 0
    assert result["commits"] == 0
    assert result["oldest_age_hours"] is None
    assert result["unlanded_merged_tasks"] == 0
    assert "nothing unpushed" in result["detail"]


def test_blocked_when_remote_has_commits_base_lacks(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    repo = make_repo(tmp_path / "repo")
    make_remote(repo, tmp_path)
    push_remote_ahead(repo)
    merge_task(repo, "T-001")

    result = push_verdict(env, repo, base_branch=BASE_BRANCH)

    assert result["verdict"] == "BLOCKED"
    assert "the base lacks" in result["detail"]


def test_large_when_at_or_above_warn_tasks(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    repo = make_repo(tmp_path / "repo")
    make_remote(repo, tmp_path)
    set_push_config(env, repo, minTasks=1, warnTasks=2)
    merge_task(repo, "T-001")
    merge_task(repo, "T-002")

    result = push_verdict(env, repo, base_branch=BASE_BRANCH)

    assert result["verdict"] == "LARGE"
    assert result["merged_tasks"] == 2
    assert result["commits"] == 2


def test_ready_when_at_or_above_min_tasks(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    repo = make_repo(tmp_path / "repo")
    make_remote(repo, tmp_path)
    set_push_config(env, repo, minTasks=2, warnTasks=50)
    merge_task(repo, "T-001")
    merge_task(repo, "T-002")

    result = push_verdict(env, repo, base_branch=BASE_BRANCH)

    assert result["verdict"] == "READY"
    assert result["merged_tasks"] == 2


def test_not_yet_below_min_tasks(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    repo = make_repo(tmp_path / "repo")
    make_remote(repo, tmp_path)
    merge_task(repo, "T-001")

    result = push_verdict(env, repo, base_branch=BASE_BRANCH)

    assert result["verdict"] == "NOT YET"
    assert result["merged_tasks"] == 1


def test_blocked_beats_ready(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    repo = make_repo(tmp_path / "repo")
    make_remote(repo, tmp_path)
    set_push_config(env, repo, minTasks=2, warnTasks=50)
    merge_task(repo, "T-001")
    merge_task(repo, "T-002")
    tip = git(repo, "rev-parse", "HEAD")
    BaseHealth(QueueStore(env, repo).directory).mark(tip, red=True)

    result = push_verdict(env, repo, base_branch=BASE_BRANCH)

    assert result["verdict"] == "BLOCKED"
    assert result["merged_tasks"] == 2


def test_nothing_beats_blocked(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    repo = make_repo(tmp_path / "repo")
    make_remote(repo, tmp_path)
    merge_task(repo, "T-001")
    git(repo, "push", "-q", "origin", BASE_BRANCH)
    tip = git(repo, "rev-parse", "HEAD")
    BaseHealth(QueueStore(env, repo).directory).mark(tip, red=True)

    result = push_verdict(env, repo, base_branch=BASE_BRANCH)

    assert result["verdict"] == "NOTHING"
    assert result["merged_tasks"] == 0


def test_blocked_when_red_record_names_integration_tip_not_base_tip(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    repo = make_repo(tmp_path / "repo")
    make_remote(repo, tmp_path)
    merge_task(repo, "T-001")
    integration_tip = "f" * 40
    assert integration_tip != git(repo, "rev-parse", BASE_BRANCH)
    BaseHealth(QueueStore(env, repo).directory).mark(integration_tip, red=True)

    result = push_verdict(env, repo, base_branch=BASE_BRANCH)

    assert result["verdict"] == "BLOCKED"
    assert "base health is red (recorded at ffffffffffff)" in result["detail"]


def test_nothing_when_only_remote_is_ahead(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    repo = make_repo(tmp_path / "repo")
    make_remote(repo, tmp_path)
    push_remote_ahead(repo)

    result = push_verdict(env, repo, base_branch=BASE_BRANCH)

    assert result["verdict"] == "NOTHING"
    assert "nothing unpushed" in result["detail"]
    assert "remote has 1 commit(s) the base lacks" in result["detail"]


def test_unlanded_merged_tasks_counts_integration_branch_only(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    repo = make_repo(tmp_path / "repo")
    make_remote(repo, tmp_path)
    merge_task(repo, "T-001")
    branch = integration_branch_name(QueueStore(env, repo).directory.name[:12])
    git(repo, "checkout", "-q", "-b", branch, BASE_BRANCH)
    merge_task_into_branch(repo, "T-101", branch)
    merge_task_into_branch(repo, "T-102", branch)

    result = push_verdict(env, repo, base_branch=BASE_BRANCH)

    assert result["merged_tasks"] == 1
    assert result["unlanded_merged_tasks"] == 2


def test_unlanded_is_zero_without_integration_branch(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    repo = make_repo(tmp_path / "repo")
    make_remote(repo, tmp_path)
    merge_task(repo, "T-001")

    result = push_verdict(env, repo, base_branch=BASE_BRANCH)

    assert result["unlanded_merged_tasks"] == 0


def test_large_beats_ready(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    repo = make_repo(tmp_path / "repo")
    make_remote(repo, tmp_path)
    set_push_config(env, repo, minTasks=2, warnTasks=3)
    merge_task(repo, "T-001")
    merge_task(repo, "T-002")
    merge_task(repo, "T-003")

    result = push_verdict(env, repo, base_branch=BASE_BRANCH)

    assert result["verdict"] == "LARGE"
    assert result["merged_tasks"] == 3


def test_task_merged_twice_counts_once(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    repo = make_repo(tmp_path / "repo")
    make_remote(repo, tmp_path)
    merge_task(repo, "T-001")
    merge_task(repo, "T-001")

    result = push_verdict(env, repo, base_branch=BASE_BRANCH)

    assert result["merged_tasks"] == 1
    assert result["commits"] == 2


def test_no_tracking_ref_counts_since_start_and_says_so(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    repo = make_repo(tmp_path / "repo")
    set_push_config(env, repo, minTasks=1, warnTasks=50)
    merge_task(repo, "T-001")

    result = push_verdict(env, repo, base_branch=BASE_BRANCH)

    assert result["verdict"] == "READY"
    assert result["merged_tasks"] == 1
    assert "no tracking ref; counted since start" in result["detail"]


def test_max_age_makes_ready_below_min_tasks(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    repo = make_repo(tmp_path / "repo")
    make_remote(repo, tmp_path)
    set_push_config(env, repo, minTasks=10, warnTasks=50, maxAgeHours=1)
    merge_task(repo, "T-001", at="2026-12-05T10:00:00+00:00")

    result = push_verdict(
        env,
        repo,
        base_branch=BASE_BRANCH,
        now="2026-12-05T12:00:00+00:00",
    )

    assert result["verdict"] == "READY"
    assert result["merged_tasks"] == 1
    assert result["oldest_age_hours"] == pytest.approx(2.0, abs=0.01)


def test_command_never_fetches_or_pushes(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    repo = make_repo(tmp_path / "repo")
    make_remote(repo, tmp_path)
    merge_task(repo, "T-001")

    real_git = shutil.which("git")
    assert real_git is not None
    bin_dir = tmp_path / "fakebin"
    bin_dir.mkdir()
    log = tmp_path / "git-argv.log"
    script = bin_dir / "git"
    script.write_text(
        f'#!/bin/sh\nprintf "%s\\n" "$*" >> "{log}"\nexec "{real_git}" "$@"\n',
        encoding="utf-8",
    )
    script.chmod(0o755)
    env["PATH"] = f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"
    env["GIT_LOG"] = str(log)

    args = argparse.Namespace(json_output=True)
    code = run_push_check(args, env, repo)

    assert code == 0
    recorded = log.read_text(encoding="utf-8").splitlines()
    assert recorded
    for line in recorded:
        tokens = line.split()
        assert "fetch" not in tokens
        assert "push" not in tokens


def test_run_push_check_always_exits_zero(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    repo = make_repo(tmp_path / "repo")
    make_remote(repo, tmp_path)

    assert run_push_check(argparse.Namespace(json_output=False), env, repo) == 0
    assert run_push_check(argparse.Namespace(json_output=True), env, repo) == 0

    not_a_repo = tmp_path / "not-a-repo"
    not_a_repo.mkdir()
    assert run_push_check(argparse.Namespace(json_output=False), env, not_a_repo) == 0


def test_register_push_check_adds_json_flag() -> None:
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    register_push_check(commands)

    parsed = parser.parse_args(["push-check", "--json"])

    assert parsed.command == "push-check"
    assert parsed.json_output is True
