"""Regression tests for queue task launch environment policy scope derivation."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any

from pitwall.agents import policy
from pitwall.agents.queue_runner import _task_launch_env, run_queue
from pitwall.agents.queue_store import QueueStore, queue_directory
from pitwall.agents.registry import load_registry
from pitwall.agents.scheduler import AttemptOutcome, _ProductionRunner
from tests.agents.test_queue_runner import queue_task


def _init_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
    (repo / "seed.txt").write_text("seed\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "seed.txt"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "seed"], check=True)


def test_task_launch_env_sets_queue_id_and_derives_queue_scope(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    env = {
        "PITWALL_AGENTS_STATE_HOME": str(tmp_path / "state"),
        "HOME": str(tmp_path / "home"),
        "PATH": os.environ.get("PATH", ""),
    }
    queue_id = "q123456789ab"
    launch_env = _task_launch_env(env, queue_id=queue_id, task_id="T-001", queued_at=None)
    assert launch_env["PITWALL_AGENTS_QUEUE_ID"] == queue_id
    assert launch_env["PITWALL_AGENTS_QUEUE_TASK_ID"] == "T-001"

    runner = _ProductionRunner(load_registry(), env)
    task = {
        "route": {"provider": "opencode", "model": "test/model-1"},
        "mode": "read",
        "timeoutSeconds": 60,
        "policy": {"schemaVersion": 1, "providers": ["opencode"]},
    }
    child_env = runner._child_env(
        task,
        launch_env,
        "00000000-0000-4000-8000-000000000001",
        queue_id,
        "T-001",
        1,
        repo_root=repo,
    )
    assert child_env[policy.POLICY_ENV_VAR] == "queue/q123456789ab/T-001"


def test_run_queue_passes_queue_id_and_queue_task_id_to_task_env(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    env = {
        "PITWALL_AGENTS_STATE_HOME": str(tmp_path / "state"),
        "HOME": str(tmp_path / "home"),
        "PATH": os.environ.get("PATH", ""),
    }
    store = QueueStore(env, repo)
    store.add([queue_task(title="check queue env", mode="read")])
    seen_envs: list[dict[str, str]] = []

    class CaptureEnvRunner:
        def __call__(
            self,
            task_id: str,
            task_value: Any,
            prompt: bytes,
            attempt: int,
            dispatch_id: str,
            workflow_id: str,
            workflow_dir: Path,
            run_env: dict[str, str],
            repo_root: Path,
        ) -> AttemptOutcome:
            seen_envs.append(dict(run_env))
            return AttemptOutcome(dispatch_id, "succeeded", 0)

    result = run_queue(env, repo, runner=CaptureEnvRunner(), max_concurrency=1)
    assert result["tasks"]["T-001"]["state"] == "succeeded"
    expected_queue_id = queue_directory(env, repo).name[:12]
    assert len(seen_envs) == 1
    assert seen_envs[0].get("PITWALL_AGENTS_QUEUE_ID") == expected_queue_id
    assert seen_envs[0].get("PITWALL_AGENTS_QUEUE_TASK_ID") == "T-001"
