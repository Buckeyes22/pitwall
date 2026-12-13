"""Queue store tests (plan Task 14)."""

from __future__ import annotations

import hashlib
import json
import multiprocessing
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from pitwall.agents.gate_config import GateConfigError, parse_gate_config
from pitwall.agents.queue_store import (
    QUEUE_STATES,
    QueueCorruptError,
    QueueDependencyError,
    QueueError,
    QueueStateError,
    QueueStore,
    queue_directory,
)
from pitwall.agents.run_store import state_root


def make_repo(path: Path) -> Path:
    path.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(path)], check=True)
    return path


def make_env(tmp_path: Path) -> dict[str, str]:
    return {"PITWALL_AGENTS_STATE_HOME": str(tmp_path / "state")}


def make_store(tmp_path: Path) -> QueueStore:
    return QueueStore(make_env(tmp_path), make_repo(tmp_path / "repo"))


def _add_in_process(env: dict[str, str], repo: str, count: int, queue: Any) -> None:
    store = QueueStore(env, Path(repo))
    ids: list[str] = []
    for index in range(count):
        ids.extend(store.add([{"title": f"worker-{os.getpid()}-{index}"}]))
    queue.put(ids)


def test_ids_increment_and_deps_validated(tmp_path: Path) -> None:
    store = make_store(tmp_path)

    assert store.add([{"title": "one"}, {"title": "two"}]) == ["T-001", "T-002"]
    assert store.add([{"title": "three", "dependsOn": ["T-001"]}]) == ["T-003"]

    tasks = {task["id"]: task for task in store.read()["tasks"]}
    assert sorted(tasks) == ["T-001", "T-002", "T-003"]
    assert tasks["T-003"]["dependsOn"] == ["T-001"]

    with pytest.raises(QueueDependencyError):
        store.add([{"title": "fine"}, {"title": "bad", "dependsOn": ["T-999"]}])

    assert len(store.read()["tasks"]) == 3


def test_dependency_cycle_rejected(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    store.add([{"title": "one"}, {"title": "two", "dependsOn": ["T-001"]}])

    with pytest.raises(QueueDependencyError):
        store.set("T-001", dependsOn=["T-002"])

    assert store.read()["tasks"][0]["dependsOn"] == []

    with pytest.raises(QueueDependencyError):
        store.edit(lambda state: state["tasks"][0].update({"dependsOn": ["T-002"]}))

    assert store.read()["tasks"][0]["dependsOn"] == []


def test_corrupt_queue_stops_with_restore_hint_and_repairs_nothing(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    store.add([{"title": "one"}])
    store.add([{"title": "two"}])
    queue_path = store.directory / "queue.json"
    prev_path = store.directory / "queue.json.prev"
    assert prev_path.exists()

    broken = b'{"schemaVersion": 1, "tasks": ['
    queue_path.write_bytes(broken)
    prev_before = prev_path.read_bytes()

    with pytest.raises(QueueCorruptError) as caught:
        store.read()

    message = str(caught.value)
    assert "restore" in message.lower()
    assert str(prev_path) in message
    assert queue_path.read_bytes() == broken
    assert prev_path.read_bytes() == prev_before

    with pytest.raises(QueueCorruptError):
        store.add([{"title": "three"}])

    assert queue_path.read_bytes() == broken
    assert prev_path.read_bytes() == prev_before


def test_prev_not_overwritten_by_broken_file(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    store.add([{"title": "one"}])
    store.add([{"title": "two"}])
    queue_path = store.directory / "queue.json"
    prev_path = store.directory / "queue.json.prev"
    prev_before = prev_path.read_bytes()

    queue_path.write_text("{not json", encoding="utf-8")

    with pytest.raises(QueueCorruptError):
        store.edit(lambda state: state["tasks"].append({"id": "T-099"}))

    assert prev_path.read_bytes() == prev_before
    restored = json.loads(prev_path.read_text(encoding="utf-8"))
    assert [task["id"] for task in restored["tasks"]] == ["T-001"]
    assert queue_path.read_text(encoding="utf-8") == "{not json"


def test_corrupt_config_with_valid_prev_gets_restore_hint(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    store.set_config("push", {"minTasks": 5})
    store.set_config("push", {"minTasks": 6})
    config_path = store.directory / "config.json"
    prev_path = store.directory / "config.json.prev"
    assert prev_path.exists()

    broken = b"{broken"
    config_path.write_bytes(broken)

    with pytest.raises(QueueCorruptError) as caught:
        store.config()

    message = str(caught.value)
    assert "restore it from" in message
    assert str(prev_path) in message
    assert config_path.read_bytes() == broken


def test_corrupt_config_without_prev_says_no_usable_copy(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    config_path = store.directory / "config.json"
    prev_path = store.directory / "config.json.prev"
    store.directory.mkdir(parents=True, exist_ok=True)
    config_path.write_text("{not json", encoding="utf-8")

    with pytest.raises(QueueCorruptError) as caught:
        store.config()

    message = str(caught.value)
    assert "no usable" in message
    assert str(prev_path) in message
    assert config_path.read_text(encoding="utf-8") == "{not json"


def test_corrupt_config_is_not_repaired(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    store.set_config("push", {"minTasks": 5})
    store.set_config("push", {"minTasks": 6})
    config_path = store.directory / "config.json"
    prev_path = store.directory / "config.json.prev"

    broken = b'{"schemaVersion": 1, "push": ['
    config_path.write_bytes(broken)
    prev_before = prev_path.read_bytes()

    with pytest.raises(QueueCorruptError):
        store.config()
    with pytest.raises(QueueCorruptError):
        store.set_config("push", {"minTasks": 7})

    assert config_path.read_bytes() == broken
    assert prev_path.read_bytes() == prev_before


def test_two_processes_adding_concurrently_get_distinct_ids(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    repo = make_repo(tmp_path / "repo")
    context = multiprocessing.get_context("spawn")
    results = context.Queue()
    processes = [
        context.Process(target=_add_in_process, args=(env, str(repo), 10, results))
        for _ in range(2)
    ]
    for process in processes:
        process.start()
    for process in processes:
        process.join(60)
        assert process.exitcode == 0

    returned = results.get(timeout=10) + results.get(timeout=10)
    store = QueueStore(env, repo)
    tasks = store.read()["tasks"]

    assert len(returned) == 20
    assert len(set(returned)) == 20
    assert len(tasks) == 20
    assert sorted(task["id"] for task in tasks) == [f"T-{index:03d}" for index in range(1, 21)]


def test_approve_only_moves_proposed(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    store.add([{"title": "proposal", "state": "proposed"}, {"title": "planned"}])

    store.approve("T-001")

    tasks = {task["id"]: task for task in store.read()["tasks"]}
    assert tasks["T-001"]["state"] == "pending"

    with pytest.raises(QueueStateError):
        store.approve("T-001")
    with pytest.raises(QueueStateError):
        store.approve("T-002")

    tasks = {task["id"]: task for task in store.read()["tasks"]}
    assert tasks["T-001"]["state"] == "pending"
    assert tasks["T-002"]["state"] == "pending"


def test_cancel_any_state_except_merged(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    cancellable = [state for state in QUEUE_STATES if state != "merged"]
    store.add([{"title": state, "state": state} for state in cancellable])
    store.add([{"title": "merged", "state": "merged"}])

    for index in range(1, len(cancellable) + 1):
        store.cancel(f"T-{index:03d}")

    tasks = {task["id"]: task for task in store.read()["tasks"]}
    for index in range(1, len(cancellable) + 1):
        assert tasks[f"T-{index:03d}"]["state"] == "cancelled"

    merged_id = f"T-{len(cancellable) + 1:03d}"
    with pytest.raises(QueueStateError):
        store.cancel(merged_id)
    assert {task["id"]: task for task in store.read()["tasks"]}[merged_id]["state"] == "merged"


def test_set_gates_rejects_shell_string_and_changes_setup_hash(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    before = store.config()["setupHash"]

    with pytest.raises(GateConfigError):
        store.set_config("gates", {"quick": ["pytest -q"]})

    assert store.config()["setupHash"] == before
    assert store.config()["gates"] == {}

    store.set_config("gates", {"quick": [["pytest", "-q"]]})

    after = store.config()["setupHash"]
    assert after != before
    assert store.config()["gates"]["quick"] == [["pytest", "-q"]]
    assert after == parse_gate_config(store.config()["gates"]).setup_hash()

    store.set_config("gates", {"quick": [["pytest", "-x"]]})

    assert store.config()["setupHash"] != after


def test_set_concurrency_validates_and_persists(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    setup_hash = store.config()["setupHash"]

    store.set_config("concurrency", {"maxConcurrency": 2, "providerConcurrency": {"opencode": 1}})

    expected = {"maxConcurrency": 2, "providerConcurrency": {"opencode": 1}}
    assert store.config()["concurrency"] == expected
    assert store.config()["setupHash"] == setup_hash

    invalid = [
        {"maxConcurrency": 0},
        {"maxConcurrency": True},
        {"maxConcurrency": "2"},
        {"maxConcurrency": 1, "unknown": 1},
        {"providerConcurrency": 5},
        {"providerConcurrency": ["opencode"]},
        {"providerConcurrency": {"": 1}},
        {"providerConcurrency": {"opencode": 0}},
        {"providerConcurrency": {"opencode": True}},
        {"providerConcurrency": {"opencode": "1"}},
    ]
    for value in invalid:
        with pytest.raises(QueueError):
            store.set_config("concurrency", value)

    assert store.config()["concurrency"] == expected
    assert store.config()["setupHash"] == setup_hash


def test_set_gates_keeps_concurrency_section(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    concurrency = {"maxConcurrency": 3, "providerConcurrency": {"qwen": 2}}
    store.set_config("concurrency", concurrency)

    store.set_config("gates", {"quick": [["pytest", "-q"]]})

    config = store.config()
    assert config["concurrency"] == concurrency
    assert config["gates"]["quick"] == [["pytest", "-q"]]


def test_queue_directory_stable_for_same_repo_and_distinct_for_two(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    first = make_repo(tmp_path / "first")
    second = make_repo(tmp_path / "second")
    nested = first / "nested"
    nested.mkdir()

    directory = queue_directory(env, first)

    assert directory == queue_directory(env, first)
    assert directory == queue_directory(env, nested)
    assert directory != queue_directory(env, second)
    assert directory.parent == state_root(env) / "queues"
    assert directory.name == hashlib.sha256(str((first / ".git").resolve()).encode()).hexdigest()
