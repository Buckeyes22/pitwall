"""The committed queue configuration document (audit C10)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from pitwall.agents.gate_config import parse_gate_config
from pitwall.agents.queue_shared_config import load_shared, status, sync
from pitwall.agents.queue_store import QueueError, QueueStore


def make_store(tmp_path: Path) -> QueueStore:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    return QueueStore({"PITWALL_AGENTS_STATE_HOME": str(tmp_path / "state")}, repo)


def write_shared(store: QueueStore, value: object) -> Path:
    path = store.repo_root / ".pitwall" / "queue.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")
    return path


def test_absent_file_is_none_and_status_reports_presence(tmp_path: Path) -> None:
    store = make_store(tmp_path)

    assert load_shared(store.repo_root) is None
    report = status(store, store.repo_root)

    assert report["present"] is False
    assert report["path"] == str(store.repo_root / ".pitwall" / "queue.json")
    assert report["drift"] == []
    assert report["untrusted"] is False
    assert report["committedSetupHash"] is None
    assert report["currentSetupHash"] == parse_gate_config(None).setup_hash()


def test_invalid_json_names_the_file(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    path = store.repo_root / ".pitwall" / "queue.json"
    path.parent.mkdir(parents=True)
    path.write_text("{not json", encoding="utf-8")

    with pytest.raises(QueueError, match=str(path)):
        load_shared(store.repo_root)


def test_non_object_document_is_rejected(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    write_shared(store, [])

    with pytest.raises(QueueError, match="must be a JSON object"):
        load_shared(store.repo_root)


def test_unknown_top_level_key_is_rejected(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    write_shared(store, {"schemaVersion": 1, "runState": {"state": "running"}})

    with pytest.raises(QueueError, match="runState"):
        load_shared(store.repo_root)


def test_non_object_section_is_rejected(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    write_shared(store, {"schemaVersion": 1, "push": ["minTasks", 3]})

    with pytest.raises(QueueError, match="section push must be an object"):
        load_shared(store.repo_root)


def test_status_in_sync_including_merged_push_defaults(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    store.set_config("gates", {"quick": [["pytest", "-q"]]})
    store.set_config("push", {"minTasks": 3})
    store.set_config("inspection", {"mode": "off"})
    store.set_config("concurrency", {"maxConcurrency": 2})
    write_shared(
        store,
        {
            "schemaVersion": 1,
            "gates": {"quick": [["pytest", "-q"]]},
            "push": {"minTasks": 3, "warnTasks": 50},
            "inspection": {"mode": "off"},
            "concurrency": {"maxConcurrency": 2},
        },
    )

    report = status(store, store.repo_root)

    assert report["present"] is True
    assert report["drift"] == []
    assert report["untrusted"] is False
    assert (
        report["committedSetupHash"]
        == parse_gate_config({"quick": [["pytest", "-q"]]}).setup_hash()
    )
    assert report["currentSetupHash"] == report["committedSetupHash"]


def test_status_merges_push_defaults_before_comparing(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    write_shared(store, {"schemaVersion": 1, "push": {}})

    assert status(store, store.repo_root)["drift"] == []


def test_status_drift_in_push_and_concurrency(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    store.set_config("push", {"minTasks": 3})
    store.set_config("concurrency", {"maxConcurrency": 2})
    write_shared(
        store,
        {
            "schemaVersion": 1,
            "push": {"minTasks": 4},
            "concurrency": {"maxConcurrency": 3},
        },
    )

    assert status(store, store.repo_root)["drift"] == ["push", "concurrency"]


def test_untrusted_gates_are_skipped_without_trust(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    store.set_config("gates", {"quick": [["pytest"]]})
    original_hash = store.config()["setupHash"]
    committed_hash = parse_gate_config({"quick": [["pytest", "-x"]]}).setup_hash()
    assert committed_hash != original_hash
    write_shared(
        store,
        {
            "schemaVersion": 1,
            "gates": {"quick": [["pytest", "-x"]]},
            "push": {"minTasks": 4},
            "concurrency": {"maxConcurrency": 2},
        },
    )

    report = status(store, store.repo_root)
    assert report["untrusted"] is True
    assert "gates" in report["drift"]
    assert report["committedSetupHash"] == committed_hash
    assert report["currentSetupHash"] == original_hash

    result = sync(store, store.repo_root, trust=False)

    assert result["applied"] == ["push", "concurrency"]
    assert [item["section"] for item in result["skipped"]] == ["gates"]
    assert result["skipped"][0]["reason"] == (
        f"gate commands changed (setup {original_hash[:12]} -> {committed_hash[:12]});"
        " rerun with --trust"
    )
    config = store.config()
    assert config["gates"] == {"quick": [["pytest"]]}
    assert config["setupHash"] == original_hash
    assert config["push"]["minTasks"] == 4
    assert config["concurrency"] == {"maxConcurrency": 2}


def test_sync_with_trust_applies_gates_and_new_setup_hash(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    store.set_config("gates", {"quick": [["pytest"]]})
    write_shared(store, {"schemaVersion": 1, "gates": {"quick": [["pytest", "-x"]]}})
    committed_hash = parse_gate_config({"quick": [["pytest", "-x"]]}).setup_hash()

    result = sync(store, store.repo_root, trust=True)

    assert result["applied"] == ["gates"]
    assert result["skipped"] == []
    config = store.config()
    assert config["gates"] == {"quick": [["pytest", "-x"]]}
    assert config["setupHash"] == committed_hash


def test_slots_only_gate_change_applies_without_trust(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    store.set_config("gates", {"quick": [["pytest"]]})
    original_hash = store.config()["setupHash"]
    write_shared(
        store,
        {"schemaVersion": 1, "gates": {"quick": [["pytest"]], "slots": 3}},
    )

    result = sync(store, store.repo_root, trust=False)

    assert result["applied"] == ["gates"]
    assert result["skipped"] == []
    config = store.config()
    assert config["gates"] == {"quick": [["pytest"]], "slots": 3}
    assert config["setupHash"] == original_hash


def test_bad_push_value_surfaces_queue_error_and_stops(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    write_shared(
        store,
        {
            "schemaVersion": 1,
            "push": {"minTasks": -1},
            "concurrency": {"maxConcurrency": 2},
        },
    )

    with pytest.raises(QueueError, match="push.minTasks"):
        sync(store, store.repo_root, trust=False)

    config = store.config()
    assert config["push"]["minTasks"] == 10
    assert config["concurrency"] == {}


def test_sync_without_file_reports_absence(tmp_path: Path) -> None:
    store = make_store(tmp_path)

    assert sync(store, store.repo_root, trust=False) == {
        "applied": [],
        "skipped": [],
        "path": str(store.repo_root / ".pitwall" / "queue.json"),
        "present": False,
    }
