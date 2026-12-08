"""Queue runner parking integration and restart recovery (plan Task 17, part 2a).

The runner parks a task that cannot go on and holds its transitive dependents
through :mod:`pitwall.agents.decisions`; independent tasks keep running. The
fixture and runner helpers come from ``test_queue_runner`` so delivery, gates
and merges are the same real machinery there.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from pitwall.agents.decisions import answer
from pitwall.agents.gates import NoGatesConfigured
from pitwall.agents.landing import BaseHealth
from pitwall.agents.mailbox import Mailbox
from pitwall.agents.queue_runner import ready_task_ids, run_queue
from pitwall.agents.queue_store import queue_directory
from pitwall.agents.run_store import state_root
from pitwall.agents.scheduler import AttemptOutcome
from tests.agents.test_queue_runner import (
    QueueFixture,
    TrackedDeliveryRunner,
    green_config,
    queue_task,
)
from tests.agents.test_scheduler_delivery import (
    GREEN_GATE,
    OK_GATE,
    DeliveryRunner,
    git,
    write_change,
)

FAILING_GATE = (
    "import sys\nsys.stderr.write('error: QUEUE_GATE_FAILED_SENTINEL\\n')\nraise SystemExit(1)\n"
)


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


def task_gates(script: str) -> list[list[str]]:
    return [[sys.executable, "-c", script]]


def records(fx: QueueFixture) -> dict[str, dict[str, Any]]:
    return {record["id"]: record for record in fx.store.read()["tasks"]}


def wait_for_state(fx: QueueFixture, task_id: str, state: str, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if records(fx).get(task_id, {}).get("state") == state:
            return
        time.sleep(0.02)
    raise AssertionError(f"task {task_id} never reached {state}: {records(fx).get(task_id)}")


def test_runner_continues_independent_tasks_while_one_is_parked(fixture: QueueFixture) -> None:
    store = fixture.store
    green_config(store)
    store.add(
        [
            queue_task(title="bad", merge=True, maxFixRounds=0, gates=task_gates(FAILING_GATE)),
            queue_task(title="dependent", merge=True, dependsOn=["T-001"]),
            queue_task(title="independent", merge=True),
        ]
    )

    runner = TrackedDeliveryRunner(fixture.env, fixture.repo)
    result = run_queue(fixture.env, fixture.repo, runner=runner, max_concurrency=2)

    assert result["tasks"]["T-001"]["state"] == "parked", result
    assert result["tasks"]["T-001"]["parkReason"] == "fix_rounds_exhausted"
    assert result["tasks"]["T-002"]["state"] == "held", result
    assert result["tasks"]["T-003"]["state"] == "merged", result
    assert "T-002" not in runner.order
    assert "T-003" in runner.order


def test_runner_stops_only_when_nothing_runnable(fixture: QueueFixture) -> None:
    store = fixture.store
    green_config(store)
    store.add(
        [
            queue_task(title="bad", merge=True, maxFixRounds=0, gates=task_gates(FAILING_GATE)),
            queue_task(title="next", merge=True),
            queue_task(title="after-next", merge=True, dependsOn=["T-002"]),
        ]
    )

    runner = TrackedDeliveryRunner(fixture.env, fixture.repo)
    result = run_queue(fixture.env, fixture.repo, runner=runner, max_concurrency=1)

    assert runner.order == ["T-001", "T-002", "T-003"]
    assert result["tasks"]["T-001"]["state"] == "parked", result
    assert result["tasks"]["T-002"]["state"] == "merged", result
    assert result["tasks"]["T-003"]["state"] == "merged", result


def test_exhausted_fix_rounds_park_with_reason_and_failure_summary(
    fixture: QueueFixture,
) -> None:
    store = fixture.store
    green_config(store)
    store.add(
        [queue_task(title="always-red", merge=True, maxFixRounds=1, gates=task_gates(FAILING_GATE))]
    )

    runner = DeliveryRunner(fixture.env, fixture.repo)
    result = run_queue(fixture.env, fixture.repo, runner=runner)

    record = result["tasks"]["T-001"]
    assert record["state"] == "parked", result
    assert record["parkReason"] == "fix_rounds_exhausted"
    detail = record["parkDetail"]
    assert "QUEUE_GATE_FAILED_SENTINEL" in detail
    assert str(sys.executable) in detail
    assert len(record["gateRounds"]) == 2
    assert [round_["green"] for round_ in record["gateRounds"]] == [False, False]


def test_merge_conflict_past_rounds_parks_merge_conflict(fixture: QueueFixture) -> None:
    store = fixture.store
    green_config(store)
    store.add(
        [
            queue_task(title="first", merge=True),
            queue_task(title="conflicting", merge=True, maxFixRounds=0),
        ]
    )
    prepared = threading.Event()

    def first(runner, task_id, task_value, dispatch_id, worktree, workflow_id, index):
        assert prepared.wait(10), "the conflicting task never prepared its worktree"
        write_change(worktree, "shared.txt", "from-first\n")

    def conflicting(runner, task_id, task_value, dispatch_id, worktree, workflow_id, index):
        prepared.set()
        wait_for_state(fixture, "T-001", "merged")
        write_change(worktree, "shared.txt", "from-second\n")

    runner = DeliveryRunner(
        fixture.env,
        fixture.repo,
        {"T-001": [first], "T-002": [conflicting]},
    )
    result = run_queue(fixture.env, fixture.repo, runner=runner, max_concurrency=2)

    assert result["tasks"]["T-001"]["state"] == "merged", result
    record = result["tasks"]["T-002"]
    assert record["state"] == "parked", result
    assert record["parkReason"] == "merge_conflict"
    assert record.get("mergeState", {}).get("status") == "conflict"


class MissingGatesRunner:
    def __call__(
        self,
        task_id,
        task_value,
        prompt,
        attempt,
        dispatch_id,
        workflow_id,
        workflow_dir,
        env,
        repo_root,
    ):
        raise NoGatesConfigured("no quick gate commands are configured")


def test_missing_gates_parks_gate_command_needed_with_suggested_gates(
    fixture: QueueFixture,
) -> None:
    store = fixture.store
    green_config(store)
    suggested = {"quick": task_gates(GREEN_GATE)}
    store.add([queue_task(title="needs-gates", merge=True, suggestedGates=suggested)])

    runner = MissingGatesRunner()
    result = run_queue(fixture.env, fixture.repo, runner=runner)

    record = result["tasks"]["T-001"]
    assert record["state"] == "parked", result
    assert record["parkReason"] == "gate_command_needed"
    assert json.loads(record["parkDetail"]) == suggested


class DownRouteRunner:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def __call__(
        self,
        task_id,
        task_value,
        prompt,
        attempt,
        dispatch_id,
        workflow_id,
        workflow_dir,
        env,
        repo_root,
    ):
        self.calls.append(task_id)
        return AttemptOutcome(dispatch_id, "preflight_failed", 78, transport_error=True)


def test_route_down_parks_route_down(fixture: QueueFixture) -> None:
    store = fixture.store
    store.add([queue_task(title="down", mode="read")])

    runner = DownRouteRunner()
    result = run_queue(fixture.env, fixture.repo, runner=runner)

    record = result["tasks"]["T-001"]
    assert record["state"] == "parked", result
    assert record["parkReason"] == "route_down"
    assert "preflight_failed" in record["parkDetail"]
    assert runner.calls == ["T-001"]


class AskLoopRunner:
    """Every attempt pauses on an ask that is already answered, until maxAsks."""

    def __init__(self, env: dict[str, str]) -> None:
        self.env = env
        self.calls: list[str] = []
        self.resumes: list[str] = []

    def _ask(self, dispatch_id: str) -> None:
        box = Mailbox(state_root(self.env) / "runs" / dispatch_id, dispatch_id)
        box.ensure()
        ask = box.write_ask(
            blocked_on="schema",
            question="which one?",
            options=[{"id": "a", "text": "first"}, {"id": "b", "text": "second"}],
            default="a",
            deadline_s=600,
        )
        box.write_answer(ask["ask_id"], choice="a", answered_by="operator")

    def __call__(
        self,
        task_id,
        task_value,
        prompt,
        attempt,
        dispatch_id,
        workflow_id,
        workflow_dir,
        env,
        repo_root,
    ):
        self.calls.append(dispatch_id)
        self._ask(dispatch_id)
        return AttemptOutcome(dispatch_id, "paused", 75)

    def resume(
        self,
        task_id,
        task_value,
        attempt,
        dispatch_id,
        workflow_id,
        workflow_dir,
        env,
        repo_root,
    ):
        self.resumes.append(dispatch_id)
        self._ask(dispatch_id)
        return AttemptOutcome(dispatch_id, "paused", 75)


def test_ask_exhaustion_parks_ask_unanswered(fixture: QueueFixture) -> None:
    store = fixture.store
    store.add([queue_task(title="asking", mode="read", askSupport=True, maxAsks=1)])

    runner = AskLoopRunner(fixture.env)
    result = run_queue(fixture.env, fixture.repo, runner=runner)

    record = result["tasks"]["T-001"]
    assert record["state"] == "parked", result
    assert record["parkReason"] == "ask_unanswered"
    assert "maxAsks bound" in record["parkDetail"]
    assert len(runner.calls) == 1
    assert len(runner.resumes) == 1


class ResumingRunner:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.resumes: list[str] = []

    def __call__(
        self,
        task_id,
        task_value,
        prompt,
        attempt,
        dispatch_id,
        workflow_id,
        workflow_dir,
        env,
        repo_root,
    ):
        self.calls.append(dispatch_id)
        return AttemptOutcome(dispatch_id, "succeeded", 0)

    def resume(
        self,
        task_id,
        task_value,
        attempt,
        dispatch_id,
        workflow_id,
        workflow_dir,
        env,
        repo_root,
    ):
        self.resumes.append(dispatch_id)
        return AttemptOutcome(dispatch_id, "succeeded", 0)


def test_recover_resumes_paused_dispatch_of_dead_waiting_task(
    fixture: QueueFixture,
) -> None:
    store = fixture.store
    store.add([queue_task(title="was-waiting", mode="read")])
    dead_dispatch = "00000000-0000-4000-8000-0000000000a1"
    run_dir = state_root(fixture.env) / "runs" / dead_dispatch
    run_dir.mkdir(parents=True)
    (run_dir / "run.json").write_text(json.dumps({"state": "paused"}), encoding="utf-8")
    store.set(
        "T-001",
        state="waiting_for_answer",
        attempts=[
            {
                "attempt": 1,
                "dispatchId": dead_dispatch,
                "status": "paused",
                "exitCode": 75,
            }
        ],
    )

    runner = ResumingRunner()
    result = run_queue(fixture.env, fixture.repo, runner=runner)

    assert result["tasks"]["T-001"]["state"] == "succeeded", result
    assert runner.resumes == [dead_dispatch]
    assert runner.calls == []


def test_cancelled_dependency_blocks_dependents_as_failed(fixture: QueueFixture) -> None:
    store = fixture.store
    store.add(
        [
            queue_task(title="cancelled-root", state="cancelled"),
            queue_task(title="direct", dependsOn=["T-001"]),
            queue_task(title="transitive", dependsOn=["T-002"]),
            queue_task(title="held", dependsOn=["T-001"], state="held"),
        ]
    )

    runner = DeliveryRunner(fixture.env, fixture.repo)
    result = run_queue(fixture.env, fixture.repo, runner=runner)

    assert runner.calls == []
    for task_id in ("T-002", "T-003", "T-004"):
        assert result["tasks"][task_id]["state"] == "failed", result
        assert result["tasks"][task_id]["outcome"] == "blocked", result


def test_held_dependents_wait_while_ancestor_parked_and_stay_pending_free(
    fixture: QueueFixture,
) -> None:
    store = fixture.store
    store.add(
        [
            queue_task(title="parked-root", state="parked"),
            queue_task(title="held-child", dependsOn=["T-001"], state="held"),
            queue_task(title="independent", mode="read"),
        ]
    )

    runner = TrackedDeliveryRunner(fixture.env, fixture.repo)
    result = run_queue(fixture.env, fixture.repo, runner=runner)

    assert runner.order == ["T-003"]
    assert result["tasks"]["T-001"]["state"] == "parked", result
    assert result["tasks"]["T-002"]["state"] == "held", result
    assert result["tasks"]["T-003"]["state"] == "succeeded", result
    assert ready_task_ids(store.read()) == []


def test_retry_after_park_dispatches_fresh_attempt(fixture: QueueFixture) -> None:
    store = fixture.store
    store.set_config("gates", {"quick": task_gates(OK_GATE)})
    store.add(
        [
            queue_task(title="retriable", merge=True, maxFixRounds=0),
            queue_task(title="released", merge=True, dependsOn=["T-001"]),
        ]
    )

    def red(runner, task_id, task_value, dispatch_id, worktree, workflow_id, index):
        write_change(worktree, "changes.txt", "still red\n")

    def green(runner, task_id, task_value, dispatch_id, worktree, workflow_id, index):
        write_change(worktree, "ok.txt", "ok\n")

    def dependent(runner, task_id, task_value, dispatch_id, worktree, workflow_id, index):
        write_change(worktree, "dependent.txt", "ran\n")

    runner = DeliveryRunner(
        fixture.env,
        fixture.repo,
        {"T-001": [red, green], "T-002": [dependent]},
    )
    first = run_queue(fixture.env, fixture.repo, runner=runner)
    assert first["tasks"]["T-001"]["state"] == "parked", first
    assert first["tasks"]["T-002"]["state"] == "held", first
    first_dispatch = first["tasks"]["T-001"]["attempts"][0]["dispatchId"]

    answer(fixture.env, fixture.repo, "T-001", "retry")

    second = run_queue(fixture.env, fixture.repo, runner=runner)
    retried = [call for call in runner.calls if call["task"] == "T-001"]
    assert len(retried) == 2
    assert retried[-1]["dispatch"] != first_dispatch
    assert second["tasks"]["T-001"]["state"] == "merged", second
    assert second["tasks"]["T-002"]["state"] == "merged", second
    assert [call["task"] for call in runner.calls[-2:]] == ["T-001", "T-002"]


def test_base_red_merge_parks_base_red_with_merge_detail(fixture: QueueFixture) -> None:
    store = fixture.store
    green_config(store)
    store.add(
        [
            queue_task(title="blocked-by-base", merge=True, maxFixRounds=0),
            queue_task(title="dependent", merge=True, dependsOn=["T-001"]),
        ]
    )
    base_sha = git(fixture.repo, "rev-parse", "HEAD").stdout.decode("utf-8").strip()
    BaseHealth(store.directory).mark(base_sha, red=True)

    runner = TrackedDeliveryRunner(fixture.env, fixture.repo)
    result = run_queue(fixture.env, fixture.repo, runner=runner)

    record = result["tasks"]["T-001"]
    assert record["state"] == "parked", result
    assert record["parkReason"] == "base_red"
    assert record["mergeState"]["status"] == "base_red"
    detail = record["mergeState"]["detail"]
    assert record["parkDetail"] == detail.splitlines()[0]
    assert base_sha in record["parkDetail"]
    assert result["tasks"]["T-002"]["state"] == "held", result
    assert "T-002" not in runner.order


def test_refused_merge_stays_failed_and_blocks_dependents(fixture: QueueFixture) -> None:
    store = fixture.store
    green_config(store)
    store.add(
        [
            queue_task(title="refused", merge=True, maxFixRounds=0),
            queue_task(title="dependent", merge=True, dependsOn=["T-001"]),
        ]
    )
    state_path = queue_directory(fixture.env, fixture.repo) / "merge-state-T-001.json"
    stale_state = {
        "schemaVersion": 1,
        "queueId": "another-queue",
        "taskId": "T-001",
        "branch": "another-branch",
        "deliverySha": "0" * 40,
        "setupHash": "another-setup",
        "status": "in_progress",
        "steps": {"merge": "started"},
    }

    def stale_resume(runner, task_id, task_value, dispatch_id, worktree, workflow_id, index):
        write_change(worktree, "refused.txt", "refused\n")
        state_path.write_text(json.dumps(stale_state), encoding="utf-8")

    runner = DeliveryRunner(fixture.env, fixture.repo, {"T-001": [stale_resume]})
    result = run_queue(fixture.env, fixture.repo, runner=runner)

    record = result["tasks"]["T-001"]
    assert record["state"] == "failed", result
    assert not record.get("parkReason")
    assert record["mergeState"]["status"] == "refused"
    dependent = result["tasks"]["T-002"]
    assert dependent["state"] == "failed", result
    assert dependent["outcome"] == "blocked", result
    assert [call["task"] for call in runner.calls] == ["T-001"]


def test_base_red_retry_resumes_delivery_without_new_executor_dispatch(
    fixture: QueueFixture,
) -> None:
    store = fixture.store
    green_config(store)
    store.add([queue_task(title="waiting-for-base", merge=True, maxFixRounds=0)])
    base_sha = git(fixture.repo, "rev-parse", "HEAD").stdout.decode("utf-8").strip()
    health = BaseHealth(store.directory)
    health.mark(base_sha, red=True)

    first_runner = DeliveryRunner(fixture.env, fixture.repo)
    first = run_queue(fixture.env, fixture.repo, runner=first_runner)
    parked = first["tasks"]["T-001"]
    assert parked["state"] == "parked", first
    assert parked["parkReason"] == "base_red", first
    assert len(parked["attempts"]) == 1
    assert parked["attempts"][0]["status"] == "succeeded"
    assert parked["gateRounds"]
    assert parked["deliverySha"]

    answer(fixture.env, fixture.repo, "T-001", "retry")
    health.mark(base_sha, red=False)

    second_runner = TrackedDeliveryRunner(fixture.env, fixture.repo)
    second = run_queue(fixture.env, fixture.repo, runner=second_runner)

    record = second["tasks"]["T-001"]
    assert record["state"] == "merged", second
    assert len(record["attempts"]) == 1, record
    assert record["attempts"][0]["dispatchId"] == parked["attempts"][0]["dispatchId"]
    assert "T-001" not in second_runner.order
    assert record["mergeState"]["status"] == "merged"
    assert len(record["gateRounds"]) > len(parked["gateRounds"])
