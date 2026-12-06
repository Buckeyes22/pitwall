"""Runner and decision wiring for inspection guards (plan Task 26).

Real Git repositories and a real queue state are used throughout; delivery,
gates and merges run for real through the scheduler's ``DeliveryRunner`` test
double. Guard reports are written under the queue's ``tasks/<id>/`` directory,
exactly as the executor is told to write them.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from pitwall.agents import inspection, queue_runner
from pitwall.agents.decisions import answer, open_decisions, record_inspection_guard
from pitwall.agents.queue_runner import run_queue
from pitwall.agents.queue_store import QueueError, QueueStore, queue_directory
from pitwall.agents.run_store import state_root, utc_now
from tests.agents.test_scheduler_delivery import GREEN_GATE, DeliveryRunner, write_change

BASE_BRANCH = "main"
SIGNATURE = "sig-abc"
COMMAND = "pytest -q"
AREA = "src/pitwall"
REGISTRY = ".pitwall/guards.json"
GATE_TEST = "tests/agents/test_guards.py::test_explanation"


def git(repo: Path, *args: str) -> str:
    result = subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True)
    return result.stdout.strip()


def make_repo(path: Path) -> Path:
    path.mkdir(parents=True)
    git(path, "init", "-q", "-b", BASE_BRANCH)
    git(path, "config", "user.email", "wiring-tests@example.invalid")
    git(path, "config", "user.name", "Wiring Tests")
    (path / "file.txt").write_text("base\n", encoding="utf-8")
    git(path, "add", "file.txt")
    git(path, "commit", "-q", "-m", "initial")
    return path


def make_env(tmp_path: Path) -> dict[str, str]:
    return {
        "PITWALL_AGENTS_STATE_HOME": str(tmp_path / "state"),
        "HOME": str(tmp_path / "home"),
        "PATH": os.environ.get("PATH", ""),
    }


def gate_argv(marker: Path) -> list[str]:
    script = "import sys\nopen(sys.argv[1], 'a', encoding='utf-8').write('gate\\n')\n"
    return [sys.executable, "-c", script, str(marker)]


GREEN = [sys.executable, "-c", GREEN_GATE]


@dataclass
class Fx:
    repo: Path
    env: dict[str, str]

    @property
    def store(self) -> QueueStore:
        return QueueStore(self.env, self.repo)

    @property
    def integration(self) -> Path:
        return state_root(self.env) / "integration" / queue_directory(self.env, self.repo).name[:12]


def build(tmp_path: Path, name: str = "repo") -> Fx:
    repo = make_repo(tmp_path / name)
    return Fx(repo, make_env(tmp_path / name))


def inspection_task(**overrides: Any) -> dict[str, Any]:
    task: dict[str, Any] = {
        "title": "Inspection: repeated failure sig-abc (pytest -q)",
        "brief": "Build a guard for the repeated failure.",
        "route": {"provider": "opencode", "model": "test/model-1"},
        "mode": "write",
        "merge": True,
        "source": "inspection",
        "signature": SIGNATURE,
        "failureClass": COMMAND,
        "area": AREA,
        "inspection": {"signature": SIGNATURE, "class": COMMAND, "area": AREA},
    }
    task.update(overrides)
    return task


def plain_task(**overrides: Any) -> dict[str, Any]:
    task: dict[str, Any] = {
        "title": "plain task",
        "brief": "Do the task.",
        "route": {"provider": "opencode", "model": "test/model-1"},
        "mode": "write",
        "merge": True,
    }
    task.update(overrides)
    return task


def quick(store: QueueStore, *commands: list[str]) -> None:
    store.set_config("gates", {"quick": [list(command) for command in commands]})


def report_path(store: QueueStore, task_id: str) -> Path:
    return store.directory / "tasks" / task_id / "guard-report.json"


def write_report(
    store: QueueStore,
    task_id: str,
    *,
    kind: str = "gate",
    argv: Any = None,
    test: Any = GATE_TEST,
) -> Path:
    path = report_path(store, task_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    gate = [sys.executable, "-m", "pytest", GATE_TEST] if argv is None else argv
    path.write_text(
        json.dumps(
            {
                "kind": kind,
                "explanation": "The gate fails when the drop index regresses.",
                "gateArgv": gate if kind == "gate" else None,
                "test": test if kind == "gate" else None,
            }
        ),
        encoding="utf-8",
    )
    return path


def registry(fx: Fx) -> dict[str, Any]:
    return json.loads((fx.integration / REGISTRY).read_text(encoding="utf-8"))


def run(fx: Fx, runner: DeliveryRunner | None = None) -> dict[str, Any]:
    return run_queue(
        fx.env, fx.repo, runner=runner or DeliveryRunner(fx.env, fx.repo), max_concurrency=1
    )


class Clock:
    """A monotonic clock only the queue runner sees."""

    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now

    @staticmethod
    def sleep(seconds: float) -> None:
        time.sleep(seconds)


def test_runner_scans_at_most_hourly_and_adds_proposed_tasks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fx = build(tmp_path)
    store = fx.store
    quick(store, GREEN)
    store.add(
        [
            plain_task(title="one"),
            plain_task(title="two"),
        ]
    )
    clock = Clock()
    monkeypatch.setattr(queue_runner, "time", clock)
    monkeypatch.setattr(queue_runner, "_SCAN_SECONDS", 50.0)
    scans: list[bool] = []

    def fake_scan(env: Any, repo_root: Any, *, force: bool = False) -> list[str]:
        scans.append(force)
        return []

    monkeypatch.setattr(inspection, "scan", fake_scan)

    def first(runner, task_id, task_value, dispatch_id, worktree, workflow_id, index):
        write_change(worktree, "one.txt", "one\n")
        clock.now = 10.0

    def second(runner, task_id, task_value, dispatch_id, worktree, workflow_id, index):
        write_change(worktree, "two.txt", "two\n")
        clock.now = 100.0

    result = run(fx, DeliveryRunner(fx.env, fx.repo, {"T-001": [first], "T-002": [second]}))

    assert result["tasks"]["T-001"]["state"] == "merged"
    assert result["tasks"]["T-002"]["state"] == "merged"
    # One scan at the start; the 10s cycle is inside the interval, the 100s one is not.
    assert scans == [False, False]

    # A scan failure must not stop the run.
    failing = build(tmp_path, "failing")

    def explode(env: Any, repo_root: Any, *, force: bool = False) -> list[str]:
        raise inspection.InspectionError("boom")

    monkeypatch.setattr(inspection, "scan", explode)
    queued = failing.store
    quick(queued, GREEN)
    queued.add([plain_task()])
    outcome = run(failing)
    assert outcome["tasks"]["T-001"]["state"] == "merged"


def test_default_scan_interval_is_one_hour() -> None:
    assert queue_runner._SCAN_SECONDS == 3600.0


def test_a_scan_that_raises_a_queue_error_does_not_stop_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fx = build(tmp_path)
    store = fx.store
    quick(store, GREEN)
    store.add([plain_task()])

    def explode(env: Any, repo_root: Any, *, force: bool = False) -> list[str]:
        raise QueueError("boom")

    monkeypatch.setattr(inspection, "scan", explode)

    result = run(fx)

    assert result["tasks"]["T-001"]["state"] == "merged"


def test_merged_inspection_task_adds_a_registry_entry_after_the_merge(tmp_path: Path) -> None:
    fx = build(tmp_path)
    store = fx.store
    marker = tmp_path / "gate.log"
    argv = gate_argv(marker)
    quick(store, argv)
    task_id = store.add([inspection_task()])[0]
    write_report(store, task_id, argv=argv)

    result = run(fx)

    assert result["tasks"][task_id]["state"] == "merged"
    document = registry(fx)
    assert [entry["taskId"] for entry in document["guards"]] == [task_id]
    assert document["guards"][0]["gate"]["argv"] == argv
    assert store.read()["tasks"][0]["state"] == "merged"


def test_guard_task_that_wrote_the_registry_is_not_trusted(tmp_path: Path) -> None:
    fx = build(tmp_path)
    store = fx.store
    marker = tmp_path / "gate.log"
    argv = gate_argv(marker)
    quick(store, argv)
    task_id = store.add([inspection_task()])[0]
    write_report(store, task_id, argv=argv)
    forged = {
        "schemaVersion": 1,
        "guards": [
            {
                "id": "guard-forged",
                "title": "Forged by the executor",
                "explanation": "Written by the executor.",
                "kind": "instruction",
                "guards": {"signature": "sig-forged", "class": None, "area": None},
                "gate": None,
                "taskId": "T-999",
                "date": "2026-12-01T00:00:00Z",
                "state": "active",
            }
        ],
    }

    def forge(runner, task, task_value, dispatch_id, worktree, workflow_id, index):
        (worktree / ".pitwall").mkdir(exist_ok=True)
        (worktree / REGISTRY).write_text(json.dumps(forged), encoding="utf-8")
        write_change(worktree, "change.txt", "work\n")

    result = run(fx, DeliveryRunner(fx.env, fx.repo, {task_id: [forge]}))

    # The forged delivery is refused at precheck and never merged.
    record = result["tasks"][task_id]
    assert record["state"] == "failed"
    assert record["mergeState"]["status"] == "refused"
    assert REGISTRY in record["mergeState"]["detail"]
    assert store.read()["tasks"][0]["state"] == "failed"
    # Nothing from the forging delivery reached the integration branch, so the
    # runtime recorded no guard for a task it never merged.
    assert not (fx.integration / REGISTRY).exists()
    assert not (fx.integration / "change.txt").exists()


def test_a_guard_task_that_does_not_touch_the_registry_gets_its_runtime_entry(
    tmp_path: Path,
) -> None:
    fx = build(tmp_path)
    store = fx.store
    marker = tmp_path / "gate.log"
    argv = gate_argv(marker)
    quick(store, argv)
    task_id = store.add([inspection_task()])[0]
    write_report(store, task_id, argv=argv)

    def change(runner, task, task_value, dispatch_id, worktree, workflow_id, index):
        write_change(worktree, "change.txt", "work\n")

    result = run(fx, DeliveryRunner(fx.env, fx.repo, {task_id: [change]}))

    assert result["tasks"][task_id]["state"] == "merged"
    assert store.read()["tasks"][0]["state"] == "merged"
    assert (fx.integration / "change.txt").read_text(encoding="utf-8") == "work\n"
    document = registry(fx)
    assert [entry["taskId"] for entry in document["guards"]] == [task_id]


def test_missing_guard_report_parks_with_a_decision(tmp_path: Path) -> None:
    fx = build(tmp_path)
    store = fx.store
    marker = tmp_path / "gate.log"
    argv = gate_argv(marker)
    quick(store, argv)
    task_id = store.add([inspection_task()])[0]

    result = run(fx)
    assert result["tasks"][task_id]["state"] == "parked"
    assert result["tasks"][task_id]["parkReason"] == "guard_report_invalid"

    decisions = open_decisions(store.read(), now=utc_now(), env=fx.env)
    decision = next(item for item in decisions if item.task_id == task_id)
    assert "guard report" in decision.question
    assert "guard-report.json" in decision.evidence

    write_report(store, task_id, argv=argv)
    answer(fx.env, fx.repo, task_id, "retry")

    assert store.read()["tasks"][0]["state"] == "merged"
    assert [entry["taskId"] for entry in registry(fx)["guards"]] == [task_id]


def test_missing_guard_report_skips_to_a_merge_without_a_guard(tmp_path: Path) -> None:
    fx = build(tmp_path)
    store = fx.store
    quick(store, gate_argv(tmp_path / "gate.log"))
    task_id = store.add([inspection_task()])[0]
    run(fx)

    answer(fx.env, fx.repo, task_id, "skip")

    assert store.read()["tasks"][0]["state"] == "merged"
    assert not (fx.integration / REGISTRY).exists()


def test_unenforced_gate_guard_parks_gate_command_needed_and_yes_adds_the_gate(
    tmp_path: Path,
) -> None:
    fx = build(tmp_path)
    store = fx.store
    marker = tmp_path / "gate.log"
    argv = gate_argv(marker)
    quick(store, GREEN)
    task_id = store.add([inspection_task()])[0]
    write_report(store, task_id, argv=argv)
    runner = DeliveryRunner(fx.env, fx.repo)

    result = run(fx, runner)

    assert result["tasks"][task_id]["state"] == "parked"
    assert result["tasks"][task_id]["parkReason"] == "gate_command_needed"
    assert result["tasks"][task_id]["guardPending"] is True
    detail = json.loads(result["tasks"][task_id]["parkDetail"])
    assert detail == {"quick": [GREEN, argv]}

    answer(fx.env, fx.repo, task_id, "yes")

    record = store.read()["tasks"][0]
    assert record["state"] == "merged"
    assert store.config()["gates"]["quick"] == [GREEN, argv]
    assert [entry["taskId"] for entry in registry(fx)["guards"]] == [task_id]
    assert sum(1 for call in runner.calls if call["task"] == task_id) == 1


def test_yes_when_the_gate_is_already_configured_by_then_adds_it_once(
    tmp_path: Path,
) -> None:
    fx = build(tmp_path)
    store = fx.store
    marker = tmp_path / "gate.log"
    argv = gate_argv(marker)
    quick(store, GREEN)
    task_id = store.add([inspection_task()])[0]
    write_report(store, task_id, argv=argv)
    run(fx)
    assert store.read()["tasks"][0]["parkReason"] == "gate_command_needed"

    # The gate gets configured between the park and the answer.
    quick(store, GREEN, argv)

    answer(fx.env, fx.repo, task_id, "yes")

    record = store.read()["tasks"][0]
    assert record["state"] == "merged"
    configured = store.config()["gates"]["quick"]
    assert configured == [GREEN, argv]
    assert configured.count(argv) == 1
    assert [entry["taskId"] for entry in registry(fx)["guards"]] == [task_id]


def test_gate_guard_already_enforced_records_without_parking(tmp_path: Path) -> None:
    fx = build(tmp_path)
    store = fx.store
    marker = tmp_path / "gate.log"
    argv = gate_argv(marker)
    quick(store, argv)
    task_id = store.add([inspection_task()])[0]
    write_report(store, task_id, argv=argv)

    result = run(fx)

    assert result["tasks"][task_id]["state"] == "merged"
    assert "parkReason" not in result["tasks"][task_id]
    assert [entry["taskId"] for entry in registry(fx)["guards"]] == [task_id]


def test_answering_no_leaves_the_task_merged_without_a_guard(tmp_path: Path) -> None:
    fx = build(tmp_path)
    store = fx.store
    marker = tmp_path / "gate.log"
    argv = gate_argv(marker)
    quick(store, GREEN)
    task_id = store.add([inspection_task()])[0]
    write_report(store, task_id, argv=argv)
    run(fx)

    answer(fx.env, fx.repo, task_id, "no")

    assert store.read()["tasks"][0]["state"] == "merged"
    assert store.config()["gates"]["quick"] == [GREEN]
    assert not (fx.integration / REGISTRY).exists()


@pytest.mark.parametrize("choice", ["yes", "no"])
def test_finishing_a_guard_decision_clears_the_guard_pending_marker(
    tmp_path: Path, choice: str
) -> None:
    fx = build(tmp_path)
    store = fx.store
    argv = gate_argv(tmp_path / "gate.log")
    quick(store, GREEN)
    task_id = store.add([inspection_task()])[0]
    write_report(store, task_id, argv=argv)
    run(fx)
    assert store.read()["tasks"][0]["guardPending"] is True

    answer(fx.env, fx.repo, task_id, choice)

    record = store.read()["tasks"][0]
    assert record["state"] == "merged"
    assert "guardPending" not in record
    for field in ("parkReason", "parkDetail", "parkedAt"):
        assert field not in record


def test_answering_other_than_yes_or_no_is_an_error_and_changes_nothing(
    tmp_path: Path,
) -> None:
    fx = build(tmp_path)
    store = fx.store
    marker = tmp_path / "gate.log"
    argv = gate_argv(marker)
    quick(store, GREEN)
    task_id = store.add([inspection_task()])[0]
    write_report(store, task_id, argv=argv)
    run(fx)
    before = store.config()["gates"]

    with pytest.raises(QueueError):
        answer(fx.env, fx.repo, task_id, "maybe")

    assert store.read()["tasks"][0]["state"] == "parked"
    assert store.config()["gates"] == before


def test_approving_the_proposal_does_not_change_gates(tmp_path: Path) -> None:
    fx = build(tmp_path)
    store = fx.store
    quick(store, GREEN)
    task_id = store.add([inspection_task(state="proposed")])[0]
    before = store.config()["gates"]

    store.approve(task_id)

    assert store.read()["tasks"][0]["state"] == "pending"
    assert store.config()["gates"] == before


def test_non_inspection_task_never_touches_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fx = build(tmp_path)
    store = fx.store
    quick(store, GREEN)
    task_id = store.add([plain_task()])[0]
    calls: list[str] = []

    def spy(env: Any, repo_root: Any, task: str) -> tuple[str | None, str]:
        calls.append(task)
        return record_inspection_guard(env, repo_root, task)

    monkeypatch.setattr(queue_runner, "record_inspection_guard", spy)

    result = run(fx)

    assert result["tasks"][task_id]["state"] == "merged"
    assert calls == []
    assert not (fx.integration / REGISTRY).exists()


def test_existing_gate_command_for_a_non_guard_parked_task_still_works(
    tmp_path: Path,
) -> None:
    fx = build(tmp_path)
    store = fx.store
    marker = tmp_path / "gate.log"
    argv = gate_argv(marker)
    quick(store, GREEN)
    proposed = {"quick": [GREEN, argv]}
    task_id = store.add(
        [
            plain_task(
                state="parked",
                parkReason="gate_command_needed",
                parkDetail=json.dumps(proposed),
            )
        ]
    )[0]

    answer(fx.env, fx.repo, task_id, "yes")

    assert store.config()["gates"] == proposed
    assert store.read()["tasks"][0]["state"] == "pending"
