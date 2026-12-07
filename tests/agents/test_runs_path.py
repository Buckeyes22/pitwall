"""``pitwall agents runs path`` and the ``PITWALL_AGENTS_CD_FILE`` channel (audit C20)."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

from pitwall.agents.workspace import prepare_isolated_worktree
from tests.agents.shim_test_support import PITWALL

BASE_BRANCH = "main"
DISPATCH_ID = "11111111-1111-4111-8111-111111111111"
SHARED_ID = "22222222-2222-4222-8222-222222222222"
TIP = 'tip: run  eval "$(pitwall agents shell-init bash)"  and use  pwcd <id>  to change directory'


def git(repo: Path, *args: str) -> str:
    result = subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True)
    return result.stdout.strip()


def make_repo(path: Path) -> Path:
    path.mkdir(parents=True)
    git(path, "init", "-q", "-b", BASE_BRANCH)
    git(path, "config", "user.email", "runs-path-tests@example.invalid")
    git(path, "config", "user.name", "Runs Path Tests")
    (path / "file.txt").write_text("base\n", encoding="utf-8")
    git(path, "add", "file.txt")
    git(path, "commit", "-q", "-m", "initial")
    return path


def make_env(tmp_path: Path, **extra: str) -> dict[str, str]:
    env = {
        "HOME": str(tmp_path / "home"),
        "PITWALL_AGENTS_STATE_HOME": str(tmp_path / "state" / "agents"),
        "PYTHONPYCACHEPREFIX": str(tmp_path / "pycache"),
        "PATH": os.environ.get("PATH", ""),
        "GIT_CONFIG_NOSYSTEM": "1",
    }
    env.update(extra)
    return env


def add_run_state(env: dict[str, str], dispatch_id: str) -> Path:
    run_dir = Path(env["PITWALL_AGENTS_STATE_HOME"]) / "runs" / dispatch_id
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "run.json").write_text(
        json.dumps({"schemaVersion": 1, "dispatchId": dispatch_id, "state": "succeeded"}),
        encoding="utf-8",
    )
    return run_dir


def make_worktree(repo: Path, env: dict[str, str], dispatch_id: str) -> Path:
    metadata = prepare_isolated_worktree(env, dispatch_id, repo)
    add_run_state(env, dispatch_id)
    return Path(metadata.path)


def run_cli(repo: Path, env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(PITWALL), "agents", "runs", "path", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        env=env,
        check=False,
        timeout=120,
    )


def test_path_prints_the_isolated_worktree(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)
    worktree = make_worktree(repo, env, DISPATCH_ID)

    result = run_cli(repo, env, DISPATCH_ID)

    assert result.returncode == 0, result.stderr
    assert result.stdout == f"{worktree}\n"
    assert result.stderr == ""


def test_path_accepts_a_unique_prefix(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)
    worktree = make_worktree(repo, env, DISPATCH_ID)

    result = run_cli(repo, env, DISPATCH_ID[:8])

    assert result.returncode == 0, result.stderr
    assert result.stdout == f"{worktree}\n"


def test_shared_workspace_run_exits_1_with_empty_stdout(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)
    add_run_state(env, SHARED_ID)

    result = run_cli(repo, env, SHARED_ID)

    assert result.returncode == 1
    assert result.stdout == ""
    assert "uses the shared workspace" in result.stderr


def test_cd_writes_nothing_when_the_lookup_fails(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    target = tmp_path / "cd-target"
    env = make_env(tmp_path, PITWALL_AGENTS_CD_FILE=str(target))
    add_run_state(env, SHARED_ID)

    result = run_cli(repo, env, SHARED_ID, "--cd")

    assert result.returncode == 1
    assert result.stdout == ""
    assert not target.exists()


def test_unknown_id_exits_1(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)

    result = run_cli(repo, env, "ffffffff")

    assert result.returncode == 1
    assert result.stdout == ""
    assert "not found" in result.stderr


def test_cd_writes_the_file_and_prints_nothing(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    target = tmp_path / "cd-target"
    env = make_env(tmp_path, PITWALL_AGENTS_CD_FILE=str(target))
    worktree = make_worktree(repo, env, DISPATCH_ID)

    result = run_cli(repo, env, DISPATCH_ID, "--cd")

    assert result.returncode == 0, result.stderr
    assert result.stdout == ""
    assert target.read_text(encoding="utf-8") == f"{worktree}\n"


def test_cd_write_failure_warns_and_prints_the_path(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    target = tmp_path / "missing-directory" / "cd-target"
    env = make_env(tmp_path, PITWALL_AGENTS_CD_FILE=str(target))
    worktree = make_worktree(repo, env, DISPATCH_ID)

    result = run_cli(repo, env, DISPATCH_ID, "--cd")

    assert result.returncode == 0
    assert result.stdout == f"{worktree}\n"
    assert f"pitwall agents: warning: cannot write {target}:" in result.stderr
    assert not target.exists()


def test_cd_without_the_variable_prints_the_path_and_the_tip(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)
    worktree = make_worktree(repo, env, DISPATCH_ID)

    result = run_cli(repo, env, DISPATCH_ID, "--cd")

    assert result.returncode == 0
    assert result.stdout == f"{worktree}\n"
    assert TIP in result.stderr


def test_the_variable_alone_writes_nothing(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    target = tmp_path / "cd-target"
    env = make_env(tmp_path, PITWALL_AGENTS_CD_FILE=str(target))
    worktree = make_worktree(repo, env, DISPATCH_ID)

    result = run_cli(repo, env, DISPATCH_ID)

    assert result.returncode == 0, result.stderr
    assert result.stdout == f"{worktree}\n"
    assert not target.exists()
