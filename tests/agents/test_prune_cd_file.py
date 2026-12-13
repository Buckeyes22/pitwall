"""``worktrees prune`` writes the repository root to ``PITWALL_AGENTS_CD_FILE`` (audit C20)."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

from pitwall.agents.queue_store import QueueStore
from pitwall.agents.workspace import prepare_isolated_worktree
from tests.agents.shim_test_support import PITWALL

BASE_BRANCH = "main"
CLEAN_ID = "11111111-1111-4111-8111-111111111111"


def git(repo: Path, *args: str) -> str:
    result = subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True)
    return result.stdout.strip()


def make_repo(path: Path) -> Path:
    path.mkdir(parents=True)
    git(path, "init", "-q", "-b", BASE_BRANCH)
    git(path, "config", "user.email", "prune-cd-tests@example.invalid")
    git(path, "config", "user.name", "Prune CD Tests")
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


def commit_in(worktree: Path, name: str, text: str, message: str) -> str:
    (worktree / name).write_text(text, encoding="utf-8")
    git(worktree, "add", name)
    git(worktree, "commit", "-q", "-m", message)
    return git(worktree, "rev-parse", "HEAD")


def add_task(store: QueueStore, dispatch_id: str, delivery_sha: str) -> None:
    (task_id,) = store.add([{"title": "clean"}])
    store.set(
        task_id,
        attempts=[{"attempt": 1, "dispatchId": dispatch_id, "status": "succeeded"}],
        deliverySha=delivery_sha,
    )


def run_cli(cwd: Path, env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(PITWALL), "agents", "worktrees", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        env=env,
        check=False,
        timeout=120,
    )


def prepare_removable(tmp_path: Path, env: dict[str, str]) -> tuple[Path, Path]:
    repo = make_repo(tmp_path / "repo")
    store = QueueStore(env, repo)
    tree = make_worktree(repo, env, CLEAN_ID)
    sha = commit_in(tree, "clean.txt", "clean\n", "clean work")
    git(repo, "merge", "-q", "--ff-only", sha)
    add_task(store, CLEAN_ID, sha)
    return repo, tree


def test_prune_writes_the_repository_root_to_the_cd_file(tmp_path: Path) -> None:
    target = tmp_path / "cd-target"
    env = make_env(tmp_path, PITWALL_AGENTS_CD_FILE=str(target))
    repo, tree = prepare_removable(tmp_path, env)

    result = run_cli(tree, env, "prune")

    assert result.returncode == 0, result.stderr
    assert not tree.exists()
    assert target.read_text(encoding="utf-8") == f"{repo.resolve()}\n"
    line = result.stdout.splitlines()[-1]
    assert line.startswith("now in a removed worktree; cd ")
    assert line.removeprefix("now in a removed worktree; cd ") == str(repo.resolve())


def test_prune_without_the_variable_writes_no_file(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    repo, tree = prepare_removable(tmp_path, env)

    result = run_cli(tree, env, "prune")

    assert result.returncode == 0, result.stderr
    assert not tree.exists()
    assert list(tmp_path.glob("cd-*")) == []
    line = result.stdout.splitlines()[-1]
    assert line == f"now in a removed worktree; cd {repo}"
