"""Queue runner tests (plan Task 15).

The runner reuses the scheduler's ``_execute_task`` path through a small queue
adapter. The real ``DeliveryRunner`` from the scheduler delivery tests prepares
genuine worktrees, so delivery, gates and merges run for real here too.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from pitwall.agents.landing import BaseHealth
from pitwall.agents.queue_runner import (
    _prepare_prompt_snapshots,
    ready_task_ids,
    run_queue,
    wait_for_attention,
)
from pitwall.agents.queue_store import QueueStore, queue_directory
from pitwall.agents.run_store import state_root
from pitwall.agents.scheduler import WorkflowRunError, _WorkflowFileLock
from tests.agents.test_scheduler_delivery import (
    GREEN_GATE,
    DeliveryRunner,
    git,
    write_change,
)


@dataclass
class QueueFixture:
    root: Path
    repo: Path
    env: dict[str, str]
    _state: dict[str, Any] = field(default_factory=dict)

    @property
    def store(self) -> QueueStore:
        return QueueStore(self.env, self.repo)


@pytest.fixture
def fixture(tmp_path: Path) -> QueueFixture:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
    (repo / "seed.txt").write_text("seed\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "seed.txt"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "seed"], check=True)
    env = {
        "PITWALL_AGENTS_STATE_HOME": str(tmp_path / "state"),
        "HOME": str(tmp_path / "home"),
        "PATH": os.environ.get("PATH", ""),
    }
    return QueueFixture(tmp_path, repo, env)


def queue_task(**overrides: Any) -> dict[str, Any]:
    value: dict[str, Any] = {
        "title": "queue task",
        "brief": "Do the task.",
        "route": {"provider": "opencode", "model": "test/model-1"},
        "mode": "write",
    }
    value.update(overrides)
    return value


def green_config(store: QueueStore) -> None:
    store.set_config("gates", {"quick": [[sys.executable, "-c", GREEN_GATE]]})


class TrackedDeliveryRunner(DeliveryRunner):
    """DeliveryRunner plus concurrency and order observations."""

    def __init__(
        self,
        env: dict[str, str],
        repo: Path,
        behaviors: dict[str, list[Any]] | None = None,
        *,
        delay: float = 0.0,
    ) -> None:
        super().__init__(env, repo, behaviors)
        self.delay = delay
        self._track_lock = threading.Lock()
        self.active = 0
        self.max_active = 0
        self.max_active_by_provider: dict[str, int] = {}
        self.active_by_provider: dict[str, int] = {}
        self.order: list[str] = []
        self.started: dict[str, float] = {}
        self.finished: dict[str, float] = {}

    def __call__(self, task_id, task_value, prompt, attempt, dispatch_id, *args):
        provider = task_value["route"]["provider"]
        with self._track_lock:
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            active = self.active_by_provider.get(provider, 0) + 1
            self.active_by_provider[provider] = active
            self.max_active_by_provider[provider] = max(
                self.max_active_by_provider.get(provider, 0), active
            )
            self.order.append(task_id)
            self.started[task_id] = time.monotonic()
        try:
            if self.delay:
                time.sleep(self.delay)
            return super().__call__(task_id, task_value, prompt, attempt, dispatch_id, *args)
        finally:
            with self._track_lock:
                self.active -= 1
                self.active_by_provider[provider] -= 1
                self.finished[task_id] = time.monotonic()


def integration_path(fx: QueueFixture) -> Path:
    return state_root(fx.env) / "integration" / queue_directory(fx.env, fx.repo).name[:12]


def test_priority_then_id_order(fixture: QueueFixture) -> None:
    store = fixture.store
    store.add(
        [
            queue_task(title="low", priority=0),
            queue_task(title="high-a", priority=5),
            queue_task(title="high-b", priority=5),
        ]
    )

    expected = ["T-002", "T-003", "T-001"]
    assert ready_task_ids(store.read()) == expected

    runner = TrackedDeliveryRunner(fixture.env, fixture.repo, delay=0.01)
    result = run_queue(fixture.env, fixture.repo, runner=runner, max_concurrency=1)

    assert runner.order == expected
    assert {task_id: record["state"] for task_id, record in result["tasks"].items()} == {
        "T-001": "succeeded",
        "T-002": "succeeded",
        "T-003": "succeeded",
    }


def test_dependent_starts_only_after_dependency_merged_and_sees_its_files(
    fixture: QueueFixture,
) -> None:
    store = fixture.store
    green_config(store)
    store.add(
        [
            queue_task(title="writer", merge=True),
            queue_task(title="dependent", merge=True, dependsOn=["T-001"]),
        ]
    )
    seen: list[tuple[str, bool]] = []

    def writer(runner, task_id, task_value, dispatch_id, worktree, workflow_id, index):
        write_change(worktree, "dep.txt", "from-a\n")

    def dependent(runner, task_id, task_value, dispatch_id, worktree, workflow_id, index):
        seen.append(
            (
                (worktree / "dep.txt").read_text(encoding="utf-8"),
                bool(task_value.get("base")),
            )
        )
        write_change(worktree, "dependent.txt", "from-b\n")

    runner = DeliveryRunner(fixture.env, fixture.repo, {"T-001": [writer], "T-002": [dependent]})
    result = run_queue(fixture.env, fixture.repo, runner=runner, max_concurrency=2)

    assert result["tasks"]["T-001"]["state"] == "merged", result
    assert result["tasks"]["T-002"]["state"] == "merged", result
    assert [text for text, _has_base in seen] == ["from-a\n"]
    assert seen[0][1] is True
    integration = integration_path(fixture)
    assert (integration / "dep.txt").read_text(encoding="utf-8") == "from-a\n"
    assert (integration / "dependent.txt").read_text(encoding="utf-8") == "from-b\n"

    run_document = json.loads((store.directory / "run.json").read_text(encoding="utf-8"))
    assert run_document["queueId"] == queue_directory(fixture.env, fixture.repo).name[:12]
    assert run_document["baseSha"]


def test_dependent_of_write_task_with_no_changes_becomes_ready(
    fixture: QueueFixture,
) -> None:
    store = fixture.store
    green_config(store)
    store.add(
        [
            queue_task(title="no-changes", merge=True),
            queue_task(title="dependent", merge=True, dependsOn=["T-001"]),
        ]
    )

    def no_changes(runner, task_id, task_value, dispatch_id, worktree, workflow_id, index):
        return None

    def dependent(runner, task_id, task_value, dispatch_id, worktree, workflow_id, index):
        write_change(worktree, "dependent.txt", "from-b\n")

    runner = DeliveryRunner(
        fixture.env,
        fixture.repo,
        {"T-001": [no_changes], "T-002": [dependent]},
    )
    result = run_queue(fixture.env, fixture.repo, runner=runner, max_concurrency=2)

    assert result["tasks"]["T-001"]["state"] == "succeeded", result
    assert result["tasks"]["T-002"]["state"] == "merged", result
    assert [call["task"] for call in runner.calls] == ["T-001", "T-002"]


def test_prompt_snapshot_not_rewritten_when_unchanged(fixture: QueueFixture) -> None:
    store = fixture.store
    store.add([queue_task()])
    document = store.read()

    first = _prepare_prompt_snapshots(store, fixture.repo, document)
    path = store.directory / first["T-001"]
    before = path.stat()

    second = _prepare_prompt_snapshots(store, fixture.repo, document)
    after = path.stat()

    assert second == first
    assert after.st_mtime_ns == before.st_mtime_ns
    assert after.st_ino == before.st_ino


def test_read_dependency_ready_on_succeeded(fixture: QueueFixture) -> None:
    state = {
        "tasks": {
            "T-001": {"id": "T-001", "state": "pending", "mode": "read", "priority": 0},
            "T-002": {
                "id": "T-002",
                "state": "pending",
                "mode": "write",
                "dependsOn": ["T-001"],
                "priority": 0,
            },
        }
    }
    assert ready_task_ids(state) == ["T-001"]
    state["tasks"]["T-001"]["state"] = "running"
    assert ready_task_ids(state) == []
    state["tasks"]["T-001"]["state"] = "succeeded"
    assert ready_task_ids(state) == ["T-002"]

    store = fixture.store
    store.add(
        [
            queue_task(title="reader", mode="read"),
            queue_task(title="after-reader", mode="read", dependsOn=["T-001"]),
        ]
    )
    runner = TrackedDeliveryRunner(fixture.env, fixture.repo, delay=0.01)
    result = run_queue(fixture.env, fixture.repo, runner=runner, max_concurrency=2)

    assert result["tasks"]["T-001"]["state"] == "succeeded", result
    assert result["tasks"]["T-002"]["state"] == "succeeded", result
    assert runner.order == ["T-001", "T-002"]
    assert runner.started["T-002"] >= runner.finished["T-001"]


def test_max_concurrency_and_provider_limits_respected(fixture: QueueFixture) -> None:
    store = fixture.store
    store.add([queue_task(title=f"task-{index}") for index in range(3)])

    runner = TrackedDeliveryRunner(fixture.env, fixture.repo, delay=0.06)
    run_queue(fixture.env, fixture.repo, runner=runner, max_concurrency=2)
    assert runner.max_active == 2

    store.add([queue_task(title="same-provider-a"), queue_task(title="same-provider-b")])
    store.set_config("concurrency", {"providerConcurrency": {"opencode": 1, "qwen": 1}})
    limited = TrackedDeliveryRunner(fixture.env, fixture.repo, delay=0.05)
    run_queue(fixture.env, fixture.repo, runner=limited, max_concurrency=2)

    assert limited.max_active_by_provider["opencode"] == 1
    assert limited.max_active == 1

    store.add(
        [
            queue_task(
                title="mixed-opencode",
                route={"provider": "opencode", "model": "test/model-1"},
            ),
            queue_task(
                title="mixed-qwen",
                route={"provider": "qwen", "model": "test/qwen-model"},
            ),
        ]
    )
    mixed = TrackedDeliveryRunner(fixture.env, fixture.repo, delay=0.05)
    run_queue(fixture.env, fixture.repo, runner=mixed, max_concurrency=2)
    assert mixed.max_active_by_provider["opencode"] == 1
    assert mixed.max_active_by_provider["qwen"] == 1
    assert mixed.max_active == 2


def test_second_runner_refused_while_first_alive(fixture: QueueFixture) -> None:
    store = fixture.store
    store.add([queue_task()])
    lease = _WorkflowFileLock(store.directory, "runner.lock", nonblocking=True)
    assert lease.acquire()
    try:
        with pytest.raises(WorkflowRunError, match="runner|scheduler|active"):
            run_queue(
                fixture.env,
                fixture.repo,
                runner=DeliveryRunner(fixture.env, fixture.repo),
            )
    finally:
        lease.release()


def test_restart_reenters_running_task_with_dead_runner(fixture: QueueFixture) -> None:
    store = fixture.store
    green_config(store)
    store.add([queue_task(title="interrupted", merge=True)])
    dead_dispatch = str(uuid.uuid4())
    store.set(
        "T-001",
        state="running",
        attempts=[
            {
                "attempt": 1,
                "dispatchId": dead_dispatch,
                "status": "failed",
                "exitCode": 1,
            }
        ],
    )

    runner = DeliveryRunner(fixture.env, fixture.repo)
    result = run_queue(fixture.env, fixture.repo, runner=runner)

    assert result["tasks"]["T-001"]["state"] == "merged", result
    calls = [call for call in runner.calls if call["task"] == "T-001"]
    assert len(calls) == 1
    assert calls[0]["dispatch"] != dead_dispatch
    assert calls[0]["attempt"] == 2


def test_maintainer_edits_to_source_checkout_do_not_leak_in(fixture: QueueFixture) -> None:
    store = fixture.store
    green_config(store)
    store.add([queue_task(title="isolated", merge=True)])
    (fixture.repo / "seed.txt").write_text("dirty maintainer edit\n", encoding="utf-8")
    (fixture.repo / "leak.txt").write_text("untracked leak\n", encoding="utf-8")

    observed: dict[str, Any] = {}

    def behavior(runner, task_id, task_value, dispatch_id, worktree, workflow_id, index):
        observed["seed"] = (worktree / "seed.txt").read_text(encoding="utf-8")
        observed["leak"] = (worktree / "leak.txt").exists()
        write_change(worktree, "task.txt", "delivered\n")

    runner = DeliveryRunner(fixture.env, fixture.repo, {"T-001": [behavior]})
    result = run_queue(fixture.env, fixture.repo, runner=runner)

    assert result["tasks"]["T-001"]["state"] == "merged", result
    assert observed == {"seed": "seed\n", "leak": False}
    integration = integration_path(fixture)
    assert (integration / "seed.txt").read_text(encoding="utf-8") == "seed\n"
    assert (integration / "task.txt").read_text(encoding="utf-8") == "delivered\n"
    assert not (integration / "leak.txt").exists()
    status = git(fixture.repo, "status", "--porcelain")
    assert b"seed.txt" in status.stdout
    assert b"leak.txt" in status.stdout
    assert (fixture.repo / "seed.txt").read_text(encoding="utf-8") == "dirty maintainer edit\n"


def test_workflow_runner_behavior_unchanged() -> None:
    root = Path(__file__).resolve().parents[2]
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "tests/agents/test_scheduler.py",
            "tests/agents/test_scheduler_delivery.py",
            "-q",
        ],
        cwd=root,
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert result.returncode == 0, result.stdout[-4000:] + result.stderr[-4000:]


def test_wait_for_attention_outcomes(fixture: QueueFixture) -> None:
    store = fixture.store

    assert wait_for_attention(fixture.env, fixture.repo) == "idle"

    store.add([queue_task(title="parked", state="parked")])
    assert wait_for_attention(fixture.env, fixture.repo) == "decision"

    store.set("T-001", state="pending")
    store.add([queue_task(title="waiting", state="waiting_for_answer")])
    assert wait_for_attention(fixture.env, fixture.repo) == "decision"

    store.set("T-002", state="cancelled")
    assert wait_for_attention(fixture.env, fixture.repo, timeout_seconds=0.15) == "timeout"

    BaseHealth(store.directory).mark("deadbeef", red=True)
    assert wait_for_attention(fixture.env, fixture.repo) == "base_red"

    BaseHealth(store.directory).mark("deadbeef", red=False)
    store.set("T-001", state="cancelled")
    assert wait_for_attention(fixture.env, fixture.repo) == "idle"


def test_runner_lock_records_pid_while_running_and_clears_on_exit(
    fixture: QueueFixture,
) -> None:
    store = fixture.store
    store.add([queue_task(title="records the lock", mode="read")])
    seen: list[str] = []

    def behavior(runner, task_id, task_value, dispatch_id, worktree, workflow_id, index):
        seen.append((store.directory / "runner.lock").read_text(encoding="utf-8"))

    runner = DeliveryRunner(fixture.env, fixture.repo, {"T-001": [behavior]})
    result = run_queue(fixture.env, fixture.repo, runner=runner)

    assert result["tasks"]["T-001"]["state"] == "succeeded", result
    assert seen == [str(os.getpid())]
    assert (store.directory / "runner.lock").read_text(encoding="utf-8") == ""
