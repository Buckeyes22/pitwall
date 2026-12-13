"""Queue lifecycle event tests (audit item C09).

A real queue run — delivery, gates and merge through the shared scheduler
path — must leave the documented events in the hook stream and in the queue
directory's ``events.jsonl``, in transition order, exactly once, and never let
a broken hook or events file change the run's outcome.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from pitwall.agents.landing import BaseHealth
from pitwall.agents.paths import config_root
from pitwall.agents.queue_runner import run_queue
from pitwall.agents.queue_store import QueueStore, queue_directory
from tests.agents.test_queue_runner import queue_task
from tests.agents.test_scheduler_delivery import (
    GREEN_GATE,
    DeliveryRunner,
    write_change,
)

RECORDER = (
    "import os, pathlib, sys\n"
    "with pathlib.Path(os.environ['QUEUE_EVENT_LOG']).open('a', encoding='utf-8') as handle:\n"
    "    handle.write(sys.stdin.read())\n"
)
FAILING_GATE = "raise SystemExit(1)"
LONG_DETAIL_MARKER = "abcdefghij" * 50
LONG_DETAIL_GATE = (
    "import sys; sys.stderr.write('Error: ' + 'abcdefghij' * 50 + '\\n'); raise SystemExit(1)"
)
EVENT_NAMES = (
    "task.delivered",
    "task.gated",
    "task.merged",
    "task.parked",
    "task.failed_over",
    "queue.base_red",
)


@dataclass
class QueueFixture:
    root: Path
    repo: Path
    env: dict[str, str]
    calls: list[dict[str, Any]] = field(default_factory=list)

    @property
    def store(self) -> QueueStore:
        return QueueStore(self.env, self.repo)

    @property
    def capture(self) -> Path:
        return Path(self.env["QUEUE_EVENT_LOG"])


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
        "XDG_CONFIG_HOME": str(tmp_path / "config"),
        "QUEUE_EVENT_LOG": str(tmp_path / "hook-events.jsonl"),
        "PATH": os.environ.get("PATH", ""),
    }
    return QueueFixture(tmp_path, repo, env)


def recorder_hook(timeout_seconds: float = 10) -> dict[str, Any]:
    return {"command": [sys.executable, "-c", RECORDER], "timeoutSeconds": timeout_seconds}


def install_hooks(env: dict[str, str], definitions: dict[str, Any]) -> None:
    path = config_root(env) / "hooks.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(definitions), encoding="utf-8")


def install_recorder(env: dict[str, str]) -> None:
    install_hooks(env, {name: [recorder_hook()] for name in EVENT_NAMES})


def captured(fixture: QueueFixture) -> list[dict[str, Any]]:
    if not fixture.capture.exists():
        return []
    return [
        json.loads(line)
        for line in fixture.capture.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def captured_names(fixture: QueueFixture) -> list[str]:
    return [event["event"] for event in captured(fixture)]


def write_task(**overrides: Any) -> dict[str, Any]:
    value = queue_task(**overrides)
    value["merge"] = True
    return value


def write_change_behavior(runner, task_id, task_value, dispatch_id, worktree, workflow_id, index):
    write_change(worktree, "task.txt", "delivered\n")


def green_gates(store: QueueStore) -> None:
    store.set_config("gates", {"quick": [[sys.executable, "-c", GREEN_GATE]]})


def run_merged_task(fixture: QueueFixture) -> dict[str, Any]:
    store = fixture.store
    green_gates(store)
    store.add([write_task()])
    runner = DeliveryRunner(fixture.env, fixture.repo, {"T-001": [write_change_behavior]})
    result = run_queue(fixture.env, fixture.repo, runner=runner, max_concurrency=1)
    assert result["tasks"]["T-001"]["state"] == "merged", result
    return result


def test_gated_and_merged_task_emits_each_event_once_in_order(fixture: QueueFixture) -> None:
    install_recorder(fixture.env)

    run_merged_task(fixture)

    events = captured(fixture)
    assert [event["event"] for event in events] == [
        "task.delivered",
        "task.gated",
        "task.merged",
    ]
    for event in events:
        assert event["schemaVersion"] == 1
        assert event["eventId"]
        assert event["timestamp"]
        assert event["taskId"] == "T-001"
        assert event["provider"] == "queue"
        assert event["model"] == "queue"
        assert event["dispatchId"]
    assert events[0]["data"]["deliverySha"]
    assert events[1]["data"] == {"green": True, "gates": []}
    assert events[2]["data"]["mergedSha"]


def test_red_gate_reports_green_false_and_the_failing_gate(fixture: QueueFixture) -> None:
    install_recorder(fixture.env)
    store = fixture.store
    store.set_config("gates", {"quick": [[sys.executable, "-c", FAILING_GATE]]})
    store.add([write_task()])
    runner = DeliveryRunner(fixture.env, fixture.repo, {"T-001": [write_change_behavior]})

    run_queue(fixture.env, fixture.repo, runner=runner, max_concurrency=1)

    gated = [event for event in captured(fixture) if event["event"] == "task.gated"]
    assert len(gated) == 1
    assert gated[0]["data"]["green"] is False
    assert gated[0]["data"]["gates"] == [f"{sys.executable} -c {FAILING_GATE}"]


def test_parked_task_reports_its_reason(fixture: QueueFixture) -> None:
    install_recorder(fixture.env)
    store = fixture.store
    store.set_config("gates", {"quick": [[sys.executable, "-c", FAILING_GATE]]})
    store.add([write_task()])  # no fix rounds left, so the red gate parks it
    runner = DeliveryRunner(fixture.env, fixture.repo, {"T-001": [write_change_behavior]})

    result = run_queue(fixture.env, fixture.repo, runner=runner, max_concurrency=1)

    assert result["tasks"]["T-001"]["state"] == "parked", result
    parked = [event for event in captured(fixture) if event["event"] == "task.parked"]
    assert len(parked) == 1
    assert parked[0]["data"]["reason"] == "fix_rounds_exhausted"


def test_parked_detail_is_cut_to_two_hundred_characters(fixture: QueueFixture) -> None:
    install_recorder(fixture.env)
    store = fixture.store
    store.set_config("gates", {"quick": [[sys.executable, "-c", LONG_DETAIL_GATE]]})
    store.add([write_task()])
    runner = DeliveryRunner(fixture.env, fixture.repo, {"T-001": [write_change_behavior]})

    result = run_queue(fixture.env, fixture.repo, runner=runner, max_concurrency=1)

    assert result["tasks"]["T-001"]["state"] == "parked", result
    (record,) = store.read()["tasks"]
    park_detail = record["parkDetail"]
    assert LONG_DETAIL_MARKER in park_detail
    assert len(park_detail) > 500
    parked = [event for event in captured(fixture) if event["event"] == "task.parked"]
    assert len(parked) == 1
    detail = parked[0]["data"]["detail"]
    assert len(detail) == 200
    assert detail == park_detail[:200]


def test_short_park_detail_passes_through_unchanged(fixture: QueueFixture) -> None:
    install_recorder(fixture.env)
    store = fixture.store
    store.set_config("gates", {"quick": [[sys.executable, "-c", FAILING_GATE]]})
    store.add([write_task()])
    runner = DeliveryRunner(fixture.env, fixture.repo, {"T-001": [write_change_behavior]})

    result = run_queue(fixture.env, fixture.repo, runner=runner, max_concurrency=1)

    assert result["tasks"]["T-001"]["state"] == "parked", result
    (record,) = store.read()["tasks"]
    park_detail = record["parkDetail"]
    assert len(park_detail) < 200
    parked = [event for event in captured(fixture) if event["event"] == "task.parked"]
    assert len(parked) == 1
    assert parked[0]["data"]["detail"] == park_detail


def test_red_base_emits_queue_base_red(fixture: QueueFixture) -> None:
    install_recorder(fixture.env)
    store = fixture.store
    green_gates(store)
    store.add([write_task()])
    BaseHealth(store.directory).mark("deadbeef", red=True)
    runner = DeliveryRunner(fixture.env, fixture.repo, {"T-001": [write_change_behavior]})

    result = run_queue(fixture.env, fixture.repo, runner=runner, max_concurrency=1)

    assert result["tasks"]["T-001"]["state"] == "parked", result
    base_red = [event for event in captured(fixture) if event["event"] == "queue.base_red"]
    assert len(base_red) == 1
    assert "base health is red" in base_red[0]["data"]["detail"]
    parked = [event for event in captured(fixture) if event["event"] == "task.parked"]
    assert len(parked) == 1
    assert parked[0]["data"]["reason"] == "base_red"


def test_events_jsonl_holds_the_same_events_in_the_same_order(fixture: QueueFixture) -> None:
    install_recorder(fixture.env)

    run_merged_task(fixture)

    hook_events = captured(fixture)
    log_path = queue_directory(fixture.env, fixture.repo) / "events.jsonl"
    log_events = [
        json.loads(line)
        for line in log_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert [event["event"] for event in log_events] == [event["event"] for event in hook_events]
    assert [event["eventId"] for event in log_events] == [event["eventId"] for event in hook_events]


def _failing_hook(mode: str) -> dict[str, Any]:
    if mode == "exit_1":
        return {"command": [sys.executable, "-c", "raise SystemExit(1)"], "timeoutSeconds": 5}
    if mode == "timeout":
        return {
            "command": [sys.executable, "-c", "import time; time.sleep(10)"],
            "timeoutSeconds": 0.2,
        }
    return {"command": ["/nonexistent/pitwall-hook"], "timeoutSeconds": 5}


@pytest.mark.parametrize("mode", ["exit_1", "timeout", "missing", "malformed", "unwritable"])
def test_fail_open_failures_do_not_change_the_queue_outcome(
    fixture: QueueFixture, mode: str
) -> None:
    if mode == "malformed":
        path = config_root(fixture.env) / "hooks.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{not json", encoding="utf-8")
    elif mode == "unwritable":
        install_recorder(fixture.env)
    else:
        install_hooks(fixture.env, {name: [_failing_hook(mode)] for name in EVENT_NAMES})
    store = fixture.store
    green_gates(store)
    store.add([write_task()])
    if mode == "unwritable":
        # A directory where the events file must go makes every append fail.
        (queue_directory(fixture.env, fixture.repo) / "events.jsonl").mkdir()
    runner = DeliveryRunner(fixture.env, fixture.repo, {"T-001": [write_change_behavior]})

    result = run_queue(fixture.env, fixture.repo, runner=runner, max_concurrency=1)

    assert result["tasks"]["T-001"]["state"] == "merged", result


def test_rerun_over_a_merged_task_does_not_repeat_task_merged(fixture: QueueFixture) -> None:
    install_recorder(fixture.env)
    run_merged_task(fixture)
    assert captured_names(fixture).count("task.merged") == 1

    runner = DeliveryRunner(fixture.env, fixture.repo, {"T-001": [write_change_behavior]})
    result = run_queue(fixture.env, fixture.repo, runner=runner, max_concurrency=1)

    assert result["tasks"]["T-001"]["state"] == "merged", result
    assert runner.calls == []
    assert captured_names(fixture).count("task.merged") == 1
