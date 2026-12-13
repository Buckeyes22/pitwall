"""Repeated failures and guard-did-not-hold items in the checks report (Task 26 C)."""

from __future__ import annotations

import json
import os
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from pitwall.agents.checks import (
    ChecksError,
    _ordered,
    build_report,
    dismiss,
    restore,
    suggestion_detail,
)
from pitwall.agents.evidence import GateRunLog
from pitwall.agents.queue_store import QueueStore

SIGNATURE = "sig-1"
GUARD_ID = "guard-1"
GUARD_TITLE = "No repeated signature sig-1"
DID_NOT_HOLD = f"guard-did-not-hold:{GUARD_ID}"
TIMEOUT_NEXT = "Open the guard with `queue guards`, then retire it or ask for a stronger one."


def make_env(tmp_path: Path) -> dict[str, str]:
    return {
        "PITWALL_AGENTS_STATE_HOME": str(tmp_path / "state"),
        "HOME": str(tmp_path / "home"),
        "PATH": os.environ.get("PATH", ""),
    }


def make_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
    (repo / "seed.txt").write_text("seed\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "seed.txt"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "seed"], check=True)
    return repo


def iso_days_ago(days: float) -> str:
    moment = datetime.now(UTC) - timedelta(days=days)
    return moment.isoformat(timespec="seconds").replace("+00:00", "Z")


def write_registry(repo: Path, *, date: str, state: str = "active") -> Path:
    path = repo / ".pitwall" / "guards.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "schemaVersion": 1,
                "guards": [
                    {
                        "id": GUARD_ID,
                        "title": GUARD_TITLE,
                        "explanation": "The signature must not return.",
                        "kind": "instruction",
                        "guards": {"signature": SIGNATURE, "class": None, "area": None},
                        "gate": None,
                        "taskId": "T-900",
                        "date": date,
                        "state": state,
                    }
                ],
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    return path


def write_incidents(store: QueueStore, at: str) -> None:
    log = GateRunLog(store.directory)
    for offset in range(2):
        log.append(
            {
                "at": at,
                "green": False,
                "command": "pytest -q",
                "signature": SIGNATURE,
                "taskId": f"T-{900 + offset:03d}",
                "error": "test failed",
                "pathCounts": {"src": 1},
            }
        )


def item(report: dict[str, Any], key: str) -> dict[str, Any]:
    for entry in report["suggestions"]:
        if entry["key"] == key:
            return entry
    known = sorted(entry["key"] for entry in report["suggestions"])
    raise AssertionError(f"{key} is not in the report: {known}")


def guard_items(report: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        entry for entry in report["suggestions"] if entry["key"].startswith("guard-did-not-hold:")
    ]


def test_report_lists_open_repeated_failures(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    repo = make_repo(tmp_path)
    store = QueueStore(env, repo)
    store.add(
        [
            {"title": "open one", "brief": "b", "source": "inspection", "state": "proposed"},
            {"title": "open two", "brief": "b", "source": "inspection", "state": "pending"},
            {"title": "open three", "brief": "b", "source": "inspection", "state": "held"},
            {"title": "done", "brief": "b", "source": "inspection", "state": "merged"},
            {"title": "other", "brief": "b", "state": "pending"},
        ]
    )

    report = build_report(env, repo)

    assert report["repeated"] == [
        {"taskId": "T-001", "title": "open one", "state": "proposed", "source": "inspection"},
        {"taskId": "T-002", "title": "open two", "state": "pending", "source": "inspection"},
        {"taskId": "T-003", "title": "open three", "state": "held", "source": "inspection"},
    ]


def test_guard_did_not_hold_is_an_important_report_item_and_stops_nothing(
    tmp_path: Path,
) -> None:
    env = make_env(tmp_path)
    repo = make_repo(tmp_path)
    store = QueueStore(env, repo)
    store.add([{"title": "seed task", "brief": "seed"}])
    store.set_config("gates", {"quick": [["pytest"]]})
    write_registry(repo, date=iso_days_ago(2))
    write_incidents(store, at=iso_days_ago(1))
    config_before = store.config_path.read_bytes()
    queue_before = store.path.read_bytes()
    rows_before = list(GateRunLog(store.directory).rows())

    report = build_report(env, repo)

    found = item(report, DID_NOT_HOLD)
    assert found["priority"] == "important"
    assert found["title"] == f"A guard did not hold: {GUARD_TITLE}"
    assert found["why"] == "2 matching failure(s) returned after this guard was added."
    assert found["next"] == TIMEOUT_NEXT
    assert found["dismissed"] is False
    # Important items come before anything lesser.
    priorities = [entry["priority"] for entry in report["suggestions"]]
    ranks = {"important": 0, "useful": 1, "optional": 2}
    assert priorities == sorted(priorities, key=lambda name: ranks[name])
    # The item is a report entry only: gates config, queue state and gate runs are untouched.
    assert store.config_path.read_bytes() == config_before
    assert store.path.read_bytes() == queue_before
    assert list(GateRunLog(store.directory).rows()) == rows_before


def test_guard_that_held_adds_no_item(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    repo = make_repo(tmp_path)
    store = QueueStore(env, repo)
    store.add([{"title": "seed task", "brief": "seed"}])
    write_registry(repo, date=iso_days_ago(0.5))
    write_incidents(store, at=iso_days_ago(1))

    report = build_report(env, repo)

    assert guard_items(report) == []


def test_retired_guard_adds_no_item(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    repo = make_repo(tmp_path)
    store = QueueStore(env, repo)
    store.add([{"title": "seed task", "brief": "seed"}])
    write_registry(repo, date=iso_days_ago(2), state="retired")
    write_incidents(store, at=iso_days_ago(1))

    report = build_report(env, repo)

    assert guard_items(report) == []


def test_no_queue_means_no_guard_items_and_empty_repeated(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    repo = make_repo(tmp_path)
    store = QueueStore(env, repo)
    write_registry(repo, date=iso_days_ago(2))
    write_incidents(store, at=iso_days_ago(1))

    report = build_report(env, repo)

    assert report.get("repeated", []) == []
    assert guard_items(report) == []


def test_corrupt_registry_adds_one_important_item_and_does_not_break_the_report(
    tmp_path: Path,
) -> None:
    env = make_env(tmp_path)
    repo = make_repo(tmp_path)
    store = QueueStore(env, repo)
    store.add([{"title": "seed task", "brief": "seed"}])
    path = repo / ".pitwall" / "guards.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not json", encoding="utf-8")

    report = build_report(env, repo)

    corrupt = item(report, "guards-registry-corrupt")
    assert corrupt["priority"] == "important"
    assert "corrupt guard registry" in corrupt["why"]
    assert str(path) in corrupt["why"]
    assert "restore" in corrupt["next"].lower()
    assert guard_items(report) == []
    assert any(entry["key"] == "no-test-runner" for entry in report["suggestions"])
    assert path.read_text(encoding="utf-8") == "{not json"


def test_corrupt_registry_item_can_be_dismissed_restored_and_described(
    tmp_path: Path,
) -> None:
    env = make_env(tmp_path)
    repo = make_repo(tmp_path)
    store = QueueStore(env, repo)
    store.add([{"title": "seed task", "brief": "seed"}])
    path = repo / ".pitwall" / "guards.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not json", encoding="utf-8")
    key = "guards-registry-corrupt"
    assert item(build_report(env, repo), key)["dismissed"] is False

    dismiss(env, repo, key)
    assert item(build_report(env, repo), key)["dismissed"] is True

    restore(env, repo, key)
    assert item(build_report(env, repo), key)["dismissed"] is False

    detail = suggestion_detail(env, repo, key)
    assert set(detail) == {"key", "priority", "title", "why", "next"}
    assert detail["key"] == key
    assert detail["priority"] == "important"
    in_report = item(build_report(env, repo), key)
    for name in ("priority", "title", "why", "next"):
        assert detail[name] == in_report[name]

    # Once the registry is repaired the key is no longer in the current report.
    write_registry(repo, date=iso_days_ago(2))
    with pytest.raises(ChecksError, match="unknown suggestion"):
        dismiss(env, repo, key)


def test_a_dynamic_key_listed_twice_keeps_the_first_item() -> None:
    first = {
        "key": "guard-did-not-hold:guard-1",
        "priority": "important",
        "title": "first copy",
    }
    second = {
        "key": "guard-did-not-hold:guard-1",
        "priority": "important",
        "title": "second copy",
    }
    useful_late = {"key": "tests-not-in-ci", "priority": "useful", "title": "late useful"}
    useful_early = {"key": "no-linter", "priority": "useful", "title": "early useful"}
    optional = {"key": "no-precommit", "priority": "optional", "title": "optional"}

    ordered = _ordered([useful_late, first, optional, useful_early, second])

    assert [entry["key"] for entry in ordered] == [
        "guard-did-not-hold:guard-1",
        "no-linter",
        "tests-not-in-ci",
        "no-precommit",
    ]
    kept = ordered[0]
    assert kept["title"] == "first copy"


def test_dynamic_key_can_be_dismissed_and_restored_and_unknown_key_is_rejected(
    tmp_path: Path,
) -> None:
    env = make_env(tmp_path)
    repo = make_repo(tmp_path)
    store = QueueStore(env, repo)
    store.add([{"title": "seed task", "brief": "seed"}])
    write_registry(repo, date=iso_days_ago(2))
    write_incidents(store, at=iso_days_ago(1))
    assert item(build_report(env, repo), DID_NOT_HOLD)["dismissed"] is False

    dismiss(env, repo, DID_NOT_HOLD)
    assert item(build_report(env, repo), DID_NOT_HOLD)["dismissed"] is True

    restore(env, repo, DID_NOT_HOLD)
    assert item(build_report(env, repo), DID_NOT_HOLD)["dismissed"] is False

    with pytest.raises(ChecksError, match="unknown suggestion"):
        dismiss(env, repo, "guard-did-not-hold:guard-missing")
    with pytest.raises(ChecksError, match="unknown suggestion"):
        restore(env, repo, "guards-registry-corrupt")
    with pytest.raises(ChecksError, match="unknown suggestion"):
        dismiss(env, repo, "not-a-suggestion")


def test_suggestion_detail_for_catalogue_and_dynamic_keys(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    repo = make_repo(tmp_path)
    store = QueueStore(env, repo)
    store.add([{"title": "seed task", "brief": "seed"}])
    write_registry(repo, date=iso_days_ago(2))
    write_incidents(store, at=iso_days_ago(1))
    fields = {"key", "priority", "title", "why", "next"}

    catalogue = suggestion_detail(env, repo, "no-linter")
    assert set(catalogue) == fields
    assert catalogue["key"] == "no-linter"
    assert catalogue["priority"] == "useful"
    # A catalogue key resolves even after the repository grows the linter it asked for.
    (repo / "ruff.toml").write_text("line-length = 100\n", encoding="utf-8")
    assert suggestion_detail(env, repo, "no-linter") == catalogue

    dynamic = suggestion_detail(env, repo, DID_NOT_HOLD)
    assert set(dynamic) == fields
    assert dynamic["key"] == DID_NOT_HOLD
    in_report = item(build_report(env, repo), DID_NOT_HOLD)
    for name in ("priority", "title", "why", "next"):
        assert dynamic[name] == in_report[name]

    with pytest.raises(ChecksError, match="unknown suggestion"):
        suggestion_detail(env, repo, "not-a-key")
    with pytest.raises(ChecksError, match="unknown suggestion"):
        suggestion_detail(env, repo, "guard-did-not-hold:guard-missing")
