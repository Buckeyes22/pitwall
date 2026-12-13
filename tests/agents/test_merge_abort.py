"""`abort_merge` and `runs merge --abort` for a stale merge state (audit item C16).

A crash can leave ``merge-state-<task>.json`` behind without an operation still
running. Aborting may discard that record, but never while the integration
worktree is busy or its tip moved away from the recorded one.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

from pitwall.agents.merge import abort_merge, ensure_integration
from pitwall.agents.queue_store import queue_directory
from tests.agents.shim_test_support import PITWALL

QUEUE_ID = "queue-abort"
TASK_ID = "T-ABORT"


def git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=repo,
        check=check,
        capture_output=True,
        text=True,
    )


def make_repo(path: Path) -> Path:
    path.mkdir(parents=True)
    git(path, "init", "-q", "-b", "main")
    git(path, "config", "user.email", "abort-tests@example.invalid")
    git(path, "config", "user.name", "Abort Tests")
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
    }


def state_file(env: dict[str, str], repo: Path) -> Path:
    return queue_directory(env, repo) / f"merge-state-{TASK_ID}.json"


def write_state(env: dict[str, str], repo: Path, *, tip_sha: str) -> Path:
    path = state_file(env, repo)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "schemaVersion": 1,
                "queueId": QUEUE_ID,
                "taskId": TASK_ID,
                "steps": {},
                "status": "in_progress",
                "detail": "merge started",
                "tipSha": tip_sha,
            }
        ),
        encoding="utf-8",
    )
    return path


def make_integration(tmp_path: Path) -> tuple[Path, dict[str, str], Path, str]:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)
    base = git(repo, "rev-parse", "HEAD").stdout.strip()
    integration = ensure_integration(env, repo, queue_id=QUEUE_ID, base_sha=base)
    return repo, env, integration.path, base


def test_no_state_file_is_a_forgiving_no_op(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)

    outcome = abort_merge(env, repo, queue_id=QUEUE_ID, task_id=TASK_ID)

    assert outcome.status == "none"
    assert str(state_file(env, repo)) in outcome.detail
    assert not state_file(env, repo).exists()


def test_removes_state_when_tip_matches_and_worktree_is_clean(tmp_path: Path) -> None:
    repo, env, worktree, _ = make_integration(tmp_path)
    tip = git(worktree, "rev-parse", "HEAD").stdout.strip()
    path = write_state(env, repo, tip_sha=tip)

    outcome = abort_merge(env, repo, queue_id=QUEUE_ID, task_id=TASK_ID)

    assert outcome.status == "removed"
    assert not path.exists()
    assert str(path) in outcome.detail


def test_refuses_while_a_merge_is_in_progress_and_keeps_the_state(tmp_path: Path) -> None:
    repo, env, worktree, _ = make_integration(tmp_path)

    git(repo, "checkout", "-q", "-b", "conflict", "main")
    (repo / "file.txt").write_text("conflicting\n", encoding="utf-8")
    git(repo, "commit", "-qam", "conflicting work")
    git(repo, "checkout", "-q", "main")
    (worktree / "file.txt").write_text("ours\n", encoding="utf-8")
    git(worktree, "commit", "-qam", "integration work")
    tip = git(worktree, "rev-parse", "HEAD").stdout.strip()
    path = write_state(env, repo, tip_sha=tip)

    started = git(worktree, "merge", "--no-edit", "conflict", check=False)
    assert started.returncode != 0

    outcome = abort_merge(env, repo, queue_id=QUEUE_ID, task_id=TASK_ID)

    assert outcome.status == "refused"
    assert "merge" in outcome.detail.lower()
    assert path.exists()


def test_refuses_when_the_integration_tip_moved_since_the_state(tmp_path: Path) -> None:
    repo, env, worktree, _ = make_integration(tmp_path)
    recorded = git(worktree, "rev-parse", "HEAD").stdout.strip()
    path = write_state(env, repo, tip_sha=recorded)
    (worktree / "moved.txt").write_text("moved\n", encoding="utf-8")
    git(worktree, "add", "moved.txt")
    git(worktree, "commit", "-q", "-m", "move the tip")
    moved = git(worktree, "rev-parse", "HEAD").stdout.strip()

    outcome = abort_merge(env, repo, queue_id=QUEUE_ID, task_id=TASK_ID)

    assert outcome.status == "refused"
    assert recorded in outcome.detail
    assert moved in outcome.detail
    assert path.exists()


def test_refuses_a_corrupt_state_and_names_its_path(tmp_path: Path) -> None:
    repo, env, _worktree, _ = make_integration(tmp_path)
    path = state_file(env, repo)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not json", encoding="utf-8")

    outcome = abort_merge(env, repo, queue_id=QUEUE_ID, task_id=TASK_ID)

    assert outcome.status == "refused"
    assert str(path) in outcome.detail
    assert path.exists()


def test_refuses_when_the_recorded_tip_has_no_worktree(tmp_path: Path) -> None:
    repo, env, worktree, _ = make_integration(tmp_path)
    tip = git(worktree, "rev-parse", "HEAD").stdout.strip()
    path = write_state(env, repo, tip_sha=tip)
    git(repo, "worktree", "remove", "--force", str(worktree))

    outcome = abort_merge(env, repo, queue_id=QUEUE_ID, task_id=TASK_ID)

    assert outcome.status == "refused"
    assert "has no worktree" in outcome.detail
    assert path.exists()


def _cli(repo: Path, env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(PITWALL), "agents", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        env=env,
        check=False,
        timeout=120,
    )


def test_cli_abort_without_state_exits_zero(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)

    result = _cli(repo, env, "runs", "merge", TASK_ID, "--abort", "--queue-id", QUEUE_ID)

    assert result.returncode == 0, result.stdout + result.stderr
    first = result.stdout.splitlines()[0]
    assert first == "status=none"


def test_cli_abort_together_with_resume_is_a_usage_error(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)

    result = _cli(repo, env, "runs", "merge", TASK_ID, "--abort", "--resume")

    assert result.returncode == 2
    assert "not allowed with" in result.stderr


def test_cli_abort_refuses_a_moved_tip_with_exit_one(tmp_path: Path) -> None:
    repo, env, worktree, _ = make_integration(tmp_path)
    recorded = git(worktree, "rev-parse", "HEAD").stdout.strip()
    path = write_state(env, repo, tip_sha=recorded)
    (worktree / "moved.txt").write_text("moved\n", encoding="utf-8")
    git(worktree, "add", "moved.txt")
    git(worktree, "commit", "-q", "-m", "move the tip")
    moved = git(worktree, "rev-parse", "HEAD").stdout.strip()

    result = _cli(repo, env, "runs", "merge", TASK_ID, "--abort", "--queue-id", QUEUE_ID)

    assert result.returncode == 1, result.stdout + result.stderr
    assert result.stdout.splitlines()[0] == "status=refused"
    assert recorded in result.stderr
    assert moved in result.stderr
    assert path.exists()


def test_cli_abort_removes_a_matching_state_with_exit_zero(tmp_path: Path) -> None:
    repo, env, worktree, _ = make_integration(tmp_path)
    tip = git(worktree, "rev-parse", "HEAD").stdout.strip()
    path = write_state(env, repo, tip_sha=tip)

    result = _cli(repo, env, "runs", "merge", TASK_ID, "--abort", "--queue-id", QUEUE_ID)

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.splitlines()[0] == "status=removed"
    assert not path.exists()


def test_cli_abort_json_prints_one_object_with_status_and_detail(tmp_path: Path) -> None:
    repo, env, worktree, _ = make_integration(tmp_path)
    tip = git(worktree, "rev-parse", "HEAD").stdout.strip()
    write_state(env, repo, tip_sha=tip)

    result = _cli(
        repo,
        env,
        "runs",
        "merge",
        TASK_ID,
        "--abort",
        "--queue-id",
        QUEUE_ID,
        "--json",
    )

    assert result.returncode == 0, result.stdout + result.stderr
    lines = result.stdout.splitlines()
    assert len(lines) == 1
    payload = json.loads(lines[0])
    assert set(payload) == {"status", "detail"}
    assert payload["status"] == "removed"
