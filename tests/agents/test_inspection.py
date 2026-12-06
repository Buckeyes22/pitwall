"""Inspection scan tests (plan Task 24).

Every scan reads real ``gate-runs.jsonl`` rows from the queue directory and
writes proposals through :class:`QueueStore`, never by editing ``queue.json``
directly.
"""

from __future__ import annotations

import fcntl
import json
import os
import subprocess
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from pitwall.agents import inspection as inspection_module
from pitwall.agents.evidence import GateRunLog
from pitwall.agents.failure_signature import signature
from pitwall.agents.inspection import Incident, InspectionError, incidents, scan, snooze
from pitwall.agents.queue_store import QueueStore

NOW = "2026-12-05T12:00:00Z"


def make_repo(path: Path) -> Path:
    path.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(path)], check=True)
    return path


def make_env(tmp_path: Path) -> dict[str, str]:
    return {"PITWALL_AGENTS_STATE_HOME": str(tmp_path / "state")}


def make_store(tmp_path: Path) -> QueueStore:
    return QueueStore(make_env(tmp_path), make_repo(tmp_path / "repo"))


def at(days_ago: float = 0, *, base: datetime | None = None) -> str:
    moment = base or datetime(2026, 12, 5, 12, 0, tzinfo=UTC)
    return (moment - timedelta(days=days_ago)).isoformat(timespec="seconds").replace("+00:00", "Z")


def row(
    task_id: str,
    *,
    sig: str,
    when: str = NOW,
    command: str = "pytest -q",
    counts: dict[str, int] | None = None,
    error: str = "error: boom",
    green: bool = False,
) -> dict[str, Any]:
    value: dict[str, Any] = {
        "at": when,
        "taskId": task_id,
        "dispatchId": f"dispatch-{task_id}",
        "round": 0,
        "kind": "quick",
        "command": command,
        "error": error,
        "signature": sig,
        "paths": sorted(counts or {}),
        "sha": "a" * 40,
        "green": green,
        "void": False,
    }
    if counts is not None:
        value["pathCounts"] = dict(counts)
    return value


def append(store: QueueStore, *rows: dict[str, Any]) -> None:
    log = GateRunLog(store.directory)
    for item in rows:
        log.append(item)


def configure(store: QueueStore, **values: Any) -> None:
    store.set_config("inspection", {"mode": "on", **values})


def signature_only(store: QueueStore) -> None:
    """Disable the class rule so a test observes the signature rule alone."""

    configure(store, classMinRepeats=99, classProjectRepeats=99)


def class_only(store: QueueStore) -> None:
    """Disable the signature rule so a test observes the class rule alone."""

    configure(store, minRepeats=99)


def test_one_task_red_fix_red_counts_once(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    signature_only(store)
    sig = signature("pytest -q", "error: boom")
    append(
        store,
        row("T-100", sig=sig, when=NOW),
        row("T-100", sig=sig, when=at(0.25)),
        row("T-100", sig=sig, when=at(0.5), green=True),
        row("T-101", sig=sig, when=NOW),
    )

    found = incidents(list(GateRunLog(store.directory).rows()), now=NOW, window_days=30)

    assert [(incident.signature, incident.task_id) for incident in found] == [
        (sig, "T-100"),
        (sig, "T-101"),
    ]
    assert all(isinstance(incident, Incident) for incident in found)
    assert len(scan(make_env(tmp_path), store.repo_root, now=NOW)) == 1


def test_two_tasks_same_signature_propose_one_task(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    signature_only(store)
    sig = signature("pytest -q", "error: boom")
    append(store, row("T-100", sig=sig), row("T-101", sig=sig))

    added = scan(make_env(tmp_path), store.repo_root, now=NOW)

    assert len(added) == 1
    tasks = store.read()["tasks"]
    assert [task["id"] for task in tasks] == added
    proposal = tasks[0]
    assert proposal["state"] == "proposed"
    assert proposal["source"] == "inspection"
    assert proposal["signature"] == sig
    assert sig in proposal["title"]


def test_below_min_repeats_proposes_nothing(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    signature_only(store)
    sig = signature("pytest -q", "error: boom")
    append(store, row("T-100", sig=sig))

    assert scan(make_env(tmp_path), store.repo_root, now=NOW) == []
    assert store.read()["tasks"] == []


def test_window_excludes_old_incidents(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    signature_only(store)
    sig = signature("pytest -q", "error: boom")
    append(
        store,
        row("T-100", sig=sig, when=at(65)),
        row("T-101", sig=sig, when=NOW),
    )

    assert scan(make_env(tmp_path), store.repo_root, now=NOW) == []


def test_class_and_area_due_at_two_in_ninety_days(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    class_only(store)
    append(
        store,
        row("T-100", sig="a" * 16, counts={"src": 3, "docs": 1}),
        row("T-101", sig="b" * 16, counts={"src": 2}),
    )

    added = scan(make_env(tmp_path), store.repo_root, now=NOW)

    assert len(added) == 1
    proposal = store.read()["tasks"][0]
    assert proposal["signature"] is None
    assert proposal["failureClass"] == "pytest -q"
    assert proposal["area"] == "src"
    assert proposal["inspectionKey"] == "class:pytest -q:src"


def test_class_due_at_three_across_the_project(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    class_only(store)
    append(
        store,
        row("T-100", sig="a" * 16, when=at(200), counts={"src": 2}),
        row("T-101", sig="b" * 16, when=at(150), counts={"src": 2}),
        row("T-102", sig="c" * 16, when=at(100), counts={"src": 2}),
    )

    added = scan(make_env(tmp_path), store.repo_root, now=NOW)

    assert len(added) == 1
    proposal = store.read()["tasks"][0]
    assert proposal["failureClass"] == "pytest -q"
    assert proposal["area"] == "src"


def test_cap_of_three_drops_nothing_and_next_scan_adds_the_rest(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    configure(store, minRepeats=2, classMinRepeats=99, classProjectRepeats=99, maxProposed=3)
    sigs = [f"{index:016x}" for index in range(1, 5)]
    for index, sig in enumerate(sigs):
        append(
            store,
            row(f"T-{index}00", sig=sig),
            row(f"T-{index}01", sig=sig),
        )

    first = scan(make_env(tmp_path), store.repo_root, now=NOW)

    assert len(first) == 3
    first_keys = {task["inspectionKey"] for task in store.read()["tasks"]}
    assert len(first_keys) == 3
    assert set(sigs) - first_keys

    store.approve(first[0])
    second = scan(make_env(tmp_path), store.repo_root, now=NOW, force=True)

    assert len(second) == 1
    tasks = store.read()["tasks"]
    assert {task["inspectionKey"] for task in tasks} == set(sigs)
    assert len(tasks) == 4


def test_cancelled_proposal_stays_rejected_until_incidents_double(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    signature_only(store)
    sig = signature("pytest -q", "error: boom")
    append(store, row("T-100", sig=sig), row("T-101", sig=sig))
    added = scan(make_env(tmp_path), store.repo_root, now=NOW)
    assert len(added) == 1

    store.cancel(added[0])

    assert scan(make_env(tmp_path), store.repo_root, now=NOW, force=True) == []

    append(store, row("T-200", sig=sig), row("T-201", sig=sig))
    again = scan(make_env(tmp_path), store.repo_root, now=NOW, force=True)

    assert len(again) == 1
    assert again[0] != added[0]


def test_snooze_holds_then_reproposes_if_still_repeating(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    signature_only(store)
    base = datetime.now(UTC)
    sig = signature("pytest -q", "error: boom")
    append(
        store,
        row("T-100", sig=sig, when=at(0, base=base)),
        row("T-101", sig=sig, when=at(0, base=base)),
    )
    added = scan(make_env(tmp_path), store.repo_root, now=at(0, base=base))
    assert len(added) == 1
    task_id = added[0]

    snooze(make_env(tmp_path), store.repo_root, task_id, days=1)

    assert {task["id"]: task["state"] for task in store.read()["tasks"]}[task_id] == "held"
    assert scan(make_env(tmp_path), store.repo_root, now=at(-0.5, base=base), force=True) == []
    assert {task["id"]: task["state"] for task in store.read()["tasks"]}[task_id] == "held"

    again = scan(make_env(tmp_path), store.repo_root, now=at(-2, base=base), force=True)

    assert again == []
    tasks = store.read()["tasks"]
    assert [task["id"] for task in tasks] == [task_id]
    assert tasks[0]["state"] == "proposed"


def test_expired_snooze_returns_the_same_task_to_proposed_without_a_duplicate(
    tmp_path: Path,
) -> None:
    store = make_store(tmp_path)
    signature_only(store)
    base = datetime.now(UTC)
    sig = signature("pytest -q", "error: boom")
    append(
        store,
        row("T-100", sig=sig, when=at(0, base=base)),
        row("T-101", sig=sig, when=at(0, base=base)),
    )
    added = scan(make_env(tmp_path), store.repo_root, now=at(0, base=base))
    assert len(added) == 1
    task_id = added[0]

    snooze(make_env(tmp_path), store.repo_root, task_id, days=1)

    # Twenty days later the snooze has expired and both incidents are still
    # inside the thirty day window, so the signature is due again.
    later = at(-20, base=base)
    assert scan(make_env(tmp_path), store.repo_root, now=later, force=True) == []

    tasks = store.read()["tasks"]
    assert [task["id"] for task in tasks] == [task_id]
    assert tasks[0]["state"] == "proposed"
    state = json.loads((store.directory / "inspection.json").read_text())
    assert state["snoozed"] == {}


def test_expired_snooze_of_a_no_longer_repeating_failure_is_cancelled_not_rejected(
    tmp_path: Path,
) -> None:
    store = make_store(tmp_path)
    signature_only(store)
    base = datetime.now(UTC)
    sig = signature("pytest -q", "error: boom")
    append(
        store,
        row("T-100", sig=sig, when=at(0, base=base)),
        row("T-101", sig=sig, when=at(0, base=base)),
    )
    added = scan(make_env(tmp_path), store.repo_root, now=at(0, base=base))
    assert len(added) == 1
    task_id = added[0]

    snooze(make_env(tmp_path), store.repo_root, task_id, days=1)

    # Forty five days later the incidents have left the window: the task is
    # cancelled and no rejection is recorded.
    later = at(-45, base=base)
    assert scan(make_env(tmp_path), store.repo_root, now=later, force=True) == []

    tasks = store.read()["tasks"]
    assert [task["id"] for task in tasks] == [task_id]
    assert tasks[0]["state"] == "cancelled"
    state = json.loads((store.directory / "inspection.json").read_text())
    assert state["snoozed"] == {}
    assert state["rejected"] == {}

    # It starts repeating again: a fresh proposal is made, unblocked by the
    # cancellation because no rejection was recorded.
    append(
        store,
        row("T-200", sig=sig, when=later),
        row("T-201", sig=sig, when=later),
    )
    again = scan(make_env(tmp_path), store.repo_root, now=later, force=True)

    assert len(again) == 1
    assert again[0] != task_id
    proposals = {
        task["id"]: task["state"]
        for task in store.read()["tasks"]
        if task.get("inspectionKey") == sig
    }
    assert proposals == {task_id: "cancelled", again[0]: "proposed"}


def test_concurrent_snooze_and_scan_do_not_lose_each_others_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = make_store(tmp_path)
    signature_only(store)
    base = datetime.now(UTC)
    sig = signature("pytest -q", "error: boom")
    append(
        store,
        row("T-100", sig=sig, when=at(0, base=base)),
        row("T-101", sig=sig, when=at(0, base=base)),
    )
    added = scan(make_env(tmp_path), store.repo_root, now=at(0, base=base))
    assert len(added) == 1
    task_id = added[0]

    original = inspection_module._save_state
    writes: list[int] = []
    outside_lock: list[int] = []

    def checked(target: QueueStore, state: Any) -> None:
        descriptor = os.open(target.directory / "queue.lock", os.O_RDWR | os.O_CREAT)
        try:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                locked = True
            else:
                locked = False
                fcntl.flock(descriptor, fcntl.LOCK_UN)
        finally:
            os.close(descriptor)
        if not locked:
            outside_lock.append(1)
        writes.append(1)
        original(target, state)

    monkeypatch.setattr(inspection_module, "_save_state", checked)

    barrier = threading.Barrier(2, timeout=10)
    failures: list[BaseException] = []

    def scan_worker() -> None:
        try:
            barrier.wait()
            scan(make_env(tmp_path), store.repo_root, now=at(-0.5, base=base), force=True)
        except BaseException as exc:  # noqa: BLE001  # reason: the worker thread records any exception, including BaseException, so the main thread can assert on it
            failures.append(exc)

    def snooze_worker() -> None:
        try:
            barrier.wait()
            snooze(make_env(tmp_path), store.repo_root, task_id, days=14)
        except BaseException as exc:  # noqa: BLE001  # reason: the worker thread records any exception, including BaseException, so the main thread can assert on it
            failures.append(exc)

    threads = [
        threading.Thread(target=scan_worker),
        threading.Thread(target=snooze_worker),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20)

    assert failures == []
    assert len(writes) == 2
    assert outside_lock == []
    state = json.loads((store.directory / "inspection.json").read_text())
    assert task_id in state["snoozed"]
    assert state["lastScan"]
    assert {task["id"]: task["state"] for task in store.read()["tasks"]}[task_id] == "held"


def test_invalid_mode_is_rejected(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    store.set_config("inspection", {"mode": "maybe"})
    sig = signature("pytest -q", "error: boom")
    append(store, row("T-100", sig=sig), row("T-101", sig=sig))

    with pytest.raises(InspectionError):
        scan(make_env(tmp_path), store.repo_root, now=NOW)


def test_non_integer_threshold_is_rejected(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    store.set_config("inspection", {"mode": "on", "minRepeats": "two"})
    sig = signature("pytest -q", "error: boom")
    append(store, row("T-100", sig=sig), row("T-101", sig=sig))

    with pytest.raises(InspectionError):
        scan(make_env(tmp_path), store.repo_root, now=NOW)


def test_mode_off_scans_nothing(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    configure(store, mode="off")
    sig = signature("pytest -q", "error: boom")
    append(store, row("T-100", sig=sig), row("T-101", sig=sig))

    assert scan(make_env(tmp_path), store.repo_root, now=NOW) == []
    assert store.read()["tasks"] == []
    assert not (store.directory / "inspection.json").exists()


def test_scan_changes_only_added_tasks(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    signature_only(store)
    store.add([{"title": "existing", "state": "pending", "priority": 4}])
    before = store.read()
    before_config = store.config()
    sig = signature("pytest -q", "error: boom")
    append(store, row("T-100", sig=sig), row("T-101", sig=sig))

    added = scan(make_env(tmp_path), store.repo_root, now=NOW)

    after = store.read()
    before_tasks = {task["id"]: task for task in before["tasks"]}
    after_tasks = {task["id"]: task for task in after["tasks"]}
    assert set(after_tasks) == set(before_tasks) | set(added)
    for task_id, task in before_tasks.items():
        assert after_tasks[task_id] == task
    assert store.config() == before_config


def test_hourly_limit_and_force(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    signature_only(store)
    first_sig = signature("pytest -q", "error: first")
    second_sig = signature("pytest -q", "error: second")
    third_sig = signature("pytest -q", "error: third")
    append(store, row("T-100", sig=first_sig), row("T-101", sig=first_sig))

    assert len(scan(make_env(tmp_path), store.repo_root, now=NOW)) == 1

    append(store, row("T-200", sig=second_sig), row("T-201", sig=second_sig))
    half_hour = at(-0.0208333333)
    assert scan(make_env(tmp_path), store.repo_root, now=half_hour) == []
    assert len(scan(make_env(tmp_path), store.repo_root, now=half_hour, force=True)) == 1

    append(store, row("T-300", sig=third_sig), row("T-301", sig=third_sig))
    two_hours = at(-(2 / 24))
    assert len(scan(make_env(tmp_path), store.repo_root, now=two_hours)) == 1


def test_secret_in_error_is_never_in_title_or_prompt(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    signature_only(store)
    secret = "sk-live-SECRET123456"
    sig = signature("pytest -q", f"error: token {secret} rejected")
    append(
        store,
        row("T-100", sig=sig, error=f"error: token {secret} rejected"),
        row("T-101", sig=sig, error=f"error: token {secret} rejected"),
    )

    assert len(scan(make_env(tmp_path), store.repo_root, now=NOW)) == 1

    proposal = store.read()["tasks"][0]
    text = f"{proposal['title']}\n{proposal['prompt']}"
    assert secret not in text
    assert "guard-report.json" in text
    assert ".pitwall/guards.json" in text


def test_corrupt_inspection_state_stops_with_restore_hint(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    store.add([{"title": "existing"}])
    path = store.directory / "inspection.json"
    broken = b"{not json"
    path.write_bytes(broken)
    sig = signature("pytest -q", "error: boom")
    append(store, row("T-100", sig=sig), row("T-101", sig=sig))

    with pytest.raises(InspectionError) as caught:
        scan(make_env(tmp_path), store.repo_root, now=NOW)

    message = str(caught.value)
    assert "restore" in message.lower()
    assert str(path) in message
    assert path.read_bytes() == broken
