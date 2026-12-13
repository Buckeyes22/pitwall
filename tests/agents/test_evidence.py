"""Evidence store and gate-run log tests (plan Task 3)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from pitwall.agents.evidence import (
    EvidenceEntry,
    EvidenceSnapshot,
    EvidenceStore,
    GateRunLog,
)

SHA = "a" * 40
OTHER_SHA = "b" * 40
SETUP_HASH = "0123456789abcdef"
AT = "2026-12-05T00:00:00Z"

COMMANDS = (
    {
        "argv": ["pytest", "-q"],
        "exitCode": 0,
        "stdout": "",
        "stderr": "",
        "stdoutBytes": 0,
        "stderrBytes": 0,
        "stdoutTruncated": False,
        "stderrTruncated": False,
        "wallMs": 12,
    },
)


def make_entry(**overrides: Any) -> EvidenceEntry:
    values: dict[str, Any] = {
        "sha": SHA,
        "clean": True,
        "kind": "quick",
        "commands": COMMANDS,
        "setup_hash": SETUP_HASH,
        "writer": "orchestrator",
        "task_id": "task-1",
        "dispatch_id": "dispatch-1",
        "round": 0,
        "at": AT,
        "changed_paths": ("src/a.py",),
        "green": True,
        "tampered": False,
    }
    values.update(overrides)
    return EvidenceEntry(**values)


def iso(days_ago: int) -> str:
    return (datetime.now(UTC) - timedelta(days=days_ago)).isoformat(timespec="milliseconds")


def test_latest_newest_entry_wins(tmp_path: Path) -> None:
    store = EvidenceStore(tmp_path)
    store.append(make_entry(green=True))
    store.append(make_entry(green=False, round=1))

    latest = store.latest(SHA, "quick")

    assert latest is not None
    assert latest.green is False
    assert latest.round == 1
    assert store.latest(OTHER_SHA, "quick") is None
    assert store.latest(SHA, "full") is None


def test_latest_filters_by_setup_hash(tmp_path: Path) -> None:
    store = EvidenceStore(tmp_path)
    store.append(make_entry(setup_hash="first", green=True))
    store.append(make_entry(setup_hash="second", green=False))

    assert store.latest(SHA, "quick", setup_hash="first").green is True
    assert store.latest(SHA, "quick", setup_hash="second").green is False
    assert store.latest(SHA, "quick") is not None
    assert store.latest(SHA, "quick") == store.latest(SHA, "quick", setup_hash="second")
    assert store.latest(SHA, "quick", setup_hash="missing") is None


def test_writer_must_be_orchestrator() -> None:
    entry = make_entry().to_dict()
    entry["writer"] = "executor"

    with pytest.raises(ValueError):
        EvidenceEntry.from_dict(entry)

    assert EvidenceEntry.from_dict(make_entry().to_dict()) == make_entry()


def test_cap_drops_oldest(tmp_path: Path) -> None:
    store = EvidenceStore(tmp_path, cap=200)
    for index in range(201):
        store.append(make_entry(task_id=f"task-{index}"))

    document = json.loads(store.text())
    assert len(document["entries"]) == 200
    assert document["entries"][0]["taskId"] == "task-1"
    assert document["entries"][-1]["taskId"] == "task-200"


def test_corrupt_store_raises_with_path(tmp_path: Path) -> None:
    store = EvidenceStore(tmp_path)
    store.append(make_entry())
    path = tmp_path / "gate-evidence.json"
    truncated = path.read_text()[:-7]
    path.write_text(truncated)

    with pytest.raises(ValueError) as caught:
        store.latest(SHA, "quick")
    assert str(path) in str(caught.value)

    with pytest.raises(ValueError) as caught:
        store.append(make_entry())
    assert str(path) in str(caught.value)

    assert path.read_text() == truncated


def test_text_restore_roundtrip(tmp_path: Path) -> None:
    store = EvidenceStore(tmp_path)
    store.append(make_entry(green=True))
    store.append(make_entry(green=False, round=1))
    before = store.text()

    store.append(make_entry(green=True, round=2))
    assert store.text() != before

    store.restore(before)

    assert store.text() == before
    assert store.latest(SHA, "quick").round == 1


def test_snapshot_missing_store_is_valid_and_empty(tmp_path: Path) -> None:
    store = EvidenceStore(tmp_path)

    snapshot = store.snapshot()

    assert snapshot.text == ""
    assert snapshot.entries == ()
    assert snapshot.valid is True


def test_snapshot_keeps_raw_entries_without_aliasing(tmp_path: Path) -> None:
    store = EvidenceStore(tmp_path)
    store.append(make_entry(task_id="first"))
    text = store.text()

    snapshot = store.snapshot()

    assert snapshot.valid is True
    assert snapshot.text == text
    assert len(snapshot.entries) == 1
    assert snapshot.entries[0]["taskId"] == "first"
    assert snapshot.entries[0]["commands"] == [dict(COMMANDS[0])]
    snapshot.entries[0]["taskId"] = "mutated"
    snapshot.entries[0]["commands"][0]["argv"].append("mutated")
    assert json.loads(store.text())["entries"][0] == make_entry(task_id="first").to_dict()
    assert store.snapshot().entries[0]["taskId"] == "first"


def test_snapshot_unparseable_store_is_invalid_with_raw_text(tmp_path: Path) -> None:
    store = EvidenceStore(tmp_path)
    raw = "{not json"
    store.path.write_text(raw, encoding="utf-8")

    snapshot = store.snapshot()

    assert snapshot.valid is False
    assert snapshot.text == raw
    assert snapshot.entries == ()


def test_snapshot_wrong_schema_is_invalid(tmp_path: Path) -> None:
    store = EvidenceStore(tmp_path)
    store.path.write_text(json.dumps({"schemaVersion": 2, "entries": []}), encoding="utf-8")

    snapshot = store.snapshot()

    assert snapshot.valid is False
    assert snapshot.text == store.text()
    assert snapshot.entries == ()


def test_reconcile_invalid_snapshot_compares_raw_text(tmp_path: Path) -> None:
    store = EvidenceStore(tmp_path)
    snapshot = EvidenceSnapshot(text="not json", entries=(), valid=False)
    store.path.write_text("not json", encoding="utf-8")

    assert store.reconcile(snapshot, sha=SHA, kind="quick") is False

    store.path.write_text('{"other": true}', encoding="utf-8")

    assert store.reconcile(snapshot, sha=SHA, kind="quick") is True
    assert store.text() == "not json"


def test_reconcile_restores_snapshot_when_current_document_is_corrupt(tmp_path: Path) -> None:
    store = EvidenceStore(tmp_path)
    store.append(make_entry())
    snapshot = store.snapshot()
    original = store.text()

    store.path.write_text("{broken", encoding="utf-8")
    assert store.reconcile(snapshot, sha=SHA, kind="quick") is True
    assert store.text() == original

    store.path.write_text(json.dumps({"schemaVersion": 99, "entries": []}), encoding="utf-8")
    assert store.reconcile(snapshot, sha=SHA, kind="quick") is True
    assert store.text() == original


def test_reconcile_misaligned_entries_restore_snapshot(tmp_path: Path) -> None:
    store = EvidenceStore(tmp_path)
    store.append(make_entry(task_id="first"))
    store.append(make_entry(task_id="second"))
    snapshot = store.snapshot()
    original = store.text()

    reordered = json.loads(original)
    reordered["entries"].reverse()
    store.path.write_text(json.dumps(reordered), encoding="utf-8")
    assert store.reconcile(snapshot, sha=SHA, kind="quick") is True
    assert store.text() == original

    deleted = json.loads(original)
    del deleted["entries"][0]
    store.path.write_text(json.dumps(deleted), encoding="utf-8")
    assert store.reconcile(snapshot, sha=SHA, kind="quick") is True
    assert store.text() == original


def test_reconcile_accepts_cap_trimmed_alignment(tmp_path: Path) -> None:
    store = EvidenceStore(tmp_path, cap=2)
    store.append(make_entry(task_id="first"))
    store.append(make_entry(task_id="second"))
    snapshot = store.snapshot()

    store.append(make_entry(sha=OTHER_SHA, green=False, task_id="third"))
    appended = store.text()
    assert len(json.loads(appended)["entries"]) == store.cap

    assert store.reconcile(snapshot, sha=SHA, kind="quick") is False
    assert store.text() == appended
    assert store.latest(OTHER_SHA, "quick").task_id == "third"


def test_reconcile_removes_forged_entry_and_keeps_foreign_append(tmp_path: Path) -> None:
    store = EvidenceStore(tmp_path)
    store.append(make_entry(task_id="existing"))
    snapshot = store.snapshot()
    foreign = make_entry(sha=OTHER_SHA, kind="full", task_id="foreign")
    store.append(foreign)
    store.append(make_entry(green=True, task_id="forged"))

    assert store.reconcile(snapshot, sha=SHA, kind="quick") is True

    document = json.loads(store.text())
    assert [entry["taskId"] for entry in document["entries"]] == ["existing", "foreign"]
    assert store.latest(OTHER_SHA, "full") == foreign


def test_reconcile_without_divergence_writes_nothing(tmp_path: Path) -> None:
    store = EvidenceStore(tmp_path)
    store.append(make_entry())
    snapshot = store.snapshot()
    before = store.text()

    assert store.reconcile(snapshot, sha=SHA, kind="quick") is False

    assert store.text() == before


def test_gate_runs_append_one_line_each_and_survive_half_line(tmp_path: Path) -> None:
    log = GateRunLog(tmp_path)
    first = {"at": iso(2), "taskId": "task-1", "kind": "quick", "sha": SHA}
    second = {"at": iso(1), "taskId": "task-2", "kind": "quick", "sha": OTHER_SHA}
    log.append(first)
    log.append(second)

    path = tmp_path / "gate-runs.jsonl"
    assert len(path.read_text().splitlines()) == 2
    assert list(log.rows()) == [first, second]

    # A writer died mid-row; the next append must not glue its row onto the fragment.
    path.write_bytes(path.read_bytes() + b'{"at": "2026-12-05T00:00:00Z", "taskId": "tru')
    third = {"at": iso(0), "taskId": "task-3", "kind": "full", "sha": SHA}
    log.append(third)

    assert list(log.rows()) == [first, second, third]
    lines = path.read_text().splitlines()
    assert len(lines) == 4
    assert json.loads(lines[-1]) == third


def test_rotate_moves_old_rows(tmp_path: Path) -> None:
    log = GateRunLog(tmp_path)
    old = {"at": iso(401), "taskId": "old", "kind": "quick", "sha": SHA}
    fresh = {"at": iso(10), "taskId": "fresh", "kind": "quick", "sha": SHA}
    log.append(old)
    log.append(fresh)

    moved = log.rotate(now=datetime.now(UTC).isoformat(timespec="milliseconds"))

    assert moved == 1
    assert list(log.rows()) == [fresh]
    archive = (tmp_path / "gate-runs.archive.jsonl").read_text().splitlines()
    assert [json.loads(line) for line in archive] == [old]


def test_rows_since_filters(tmp_path: Path) -> None:
    log = GateRunLog(tmp_path)
    early = {"at": "2026-01-01T00:00:00Z", "taskId": "1"}
    middle = {"at": "2026-06-01T00:00:00Z", "taskId": "2"}
    late = {"at": "2026-12-01T00:00:00Z", "taskId": "3"}
    for row in (early, middle, late):
        log.append(row)

    assert list(log.rows(since="2026-06-01T00:00:00Z")) == [middle, late]
    assert list(log.rows(since="2027-01-01T00:00:00Z")) == []
    assert list(log.rows()) == [early, middle, late]
