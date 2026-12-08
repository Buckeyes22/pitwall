"""C19: `runs show/diff/apply/discard` infer the dispatch from the worktree branch."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from pitwall.agents.workspace import prepare_isolated_worktree
from tests.agents.shim_test_support import PITWALL

DISPATCH_ID = "11111111-1111-4111-8111-111111111111"
BRANCH = f"pitwall-agents/{DISPATCH_ID}"


def git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, check=False)


def make_repo(path: Path) -> Path:
    path.mkdir(parents=True)
    git(path, "init", "-q", "-b", "main")
    git(path, "config", "user.email", "infer-tests@example.invalid")
    git(path, "config", "user.name", "Infer Tests")
    (path / "file.txt").write_text("base\n", encoding="utf-8")
    git(path, "add", "file.txt")
    git(path, "commit", "-q", "-m", "initial")
    return path


def make_env(tmp_path: Path) -> dict[str, str]:
    return {
        "HOME": str(tmp_path / "home"),
        "PITWALL_AGENTS_STATE_HOME": str(tmp_path / "state" / "agents"),
        "PYTHONPYCACHEPREFIX": str(tmp_path / "pycache"),
        "PATH": os.environ.get("PATH", ""),
        "GIT_CONFIG_NOSYSTEM": "1",
    }


def cli(repo: Path, env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(PITWALL), "agents", "runs", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        env=env,
        stdin=subprocess.DEVNULL,
        check=False,
        timeout=120,
    )


def run_dir(env: dict[str, str]) -> Path:
    return Path(env["PITWALL_AGENTS_STATE_HOME"]) / "runs" / DISPATCH_ID


def prepare(tmp_path: Path) -> tuple[Path, dict[str, str], Path]:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)
    metadata = prepare_isolated_worktree(env, DISPATCH_ID, repo)
    worktree = Path(metadata.path)
    directory = run_dir(env)
    (directory / "run.json").write_text(
        json.dumps({"schemaVersion": 1, "dispatchId": DISPATCH_ID, "state": "succeeded"}),
        encoding="utf-8",
    )
    (directory / "changes.patch").write_text("diff --git a/file.txt b/file.txt\n", encoding="utf-8")
    return repo, env, worktree


def test_show_infers_dispatch_from_worktree_branch(tmp_path: Path) -> None:
    _repo, env, worktree = prepare(tmp_path)
    result = cli(worktree, env, "show")
    assert result.returncode == 0, result.stderr
    assert f"using dispatch {DISPATCH_ID} (from branch {BRANCH})" in result.stderr
    document = json.loads(result.stdout)
    assert document["dispatchId"] == DISPATCH_ID


def test_diff_infers_dispatch_from_worktree_branch(tmp_path: Path) -> None:
    _repo, env, worktree = prepare(tmp_path)
    result = cli(worktree, env, "diff")
    assert result.returncode == 0, result.stderr
    assert f"using dispatch {DISPATCH_ID} (from branch {BRANCH})" in result.stderr
    assert result.stdout == "diff --git a/file.txt b/file.txt\n"


def test_non_pitwall_branch_prints_usage_and_exits_two(tmp_path: Path) -> None:
    repo, env, _worktree = prepare(tmp_path)
    result = cli(repo, env, "show")
    assert result.returncode == 2
    assert result.stdout == ""
    assert "usage:" in result.stderr
    assert "runs show" in result.stderr
    assert (
        "pitwall agents: no dispatch id given and the current branch is not a "
        "pitwall-agents/ branch" in result.stderr
    )
    assert "not found" not in result.stderr


@pytest.mark.parametrize("command", ["diff", "apply", "discard"])
def test_non_pitwall_branch_usage_for_every_run_command(tmp_path: Path, command: str) -> None:
    repo, env, _worktree = prepare(tmp_path)
    result = cli(repo, env, command)
    assert result.returncode == 2
    assert result.stdout == ""
    assert "usage:" in result.stderr
    assert f"runs {command}" in result.stderr
    assert (
        "pitwall agents: no dispatch id given and the current branch is not a "
        "pitwall-agents/ branch" in result.stderr
    )


def test_detached_head_prints_usage_and_exits_two(tmp_path: Path) -> None:
    _repo, env, worktree = prepare(tmp_path)
    git(worktree, "checkout", "-q", "--detach")
    result = cli(worktree, env, "show")
    assert result.returncode == 2
    assert "usage:" in result.stderr
    assert "not a pitwall-agents/ branch" in result.stderr


def test_explicit_id_from_another_checkout_prints_no_using_line(tmp_path: Path) -> None:
    repo, env, _worktree = prepare(tmp_path)
    result = cli(repo, env, "show", DISPATCH_ID)
    assert result.returncode == 0, result.stderr
    assert "using dispatch" not in result.stderr
    assert json.loads(result.stdout)["dispatchId"] == DISPATCH_ID


def test_discard_inferred_without_yes_still_refuses(tmp_path: Path) -> None:
    _repo, env, worktree = prepare(tmp_path)
    result = cli(worktree, env, "discard")
    assert result.returncode == 2
    assert f"using dispatch {DISPATCH_ID} (from branch {BRANCH})" in result.stderr
    assert "discard cancelled" in result.stderr
    assert worktree.is_dir()
