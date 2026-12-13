"""Gate proposal and application for the checks report (plan Task 22)."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from pitwall.agents.checks import ChecksError, apply_gates, propose_gates
from pitwall.agents.queue_store import QueueStore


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


def add_queue(store: QueueStore) -> None:
    store.add([{"title": "seed task", "brief": "seed"}])


def report_with(*entries: dict[str, Any]) -> dict[str, Any]:
    return {"schemaVersion": 1, "existing": list(entries), "suggestions": []}


def entry(key: str, kind: str, tool: str, argv: list[str] | None) -> dict[str, Any]:
    return {
        "key": key,
        "kind": kind,
        "tool": tool,
        "source": f"{key}.toml",
        "argv": argv,
    }


def test_proposal_keeps_configured_commands_in_place_and_order() -> None:
    configured = {
        "quick": [["flake8", "."], ["custom-quick"]],
        "full": [["custom-full"]],
        "slots": 2,
        "setup": [["install-deps"]],
    }
    report = report_with(entry("ruff", "linter", "ruff", ["ruff", "check", "."]))

    proposal = propose_gates(report, configured)

    assert proposal["quick"] == [["flake8", "."], ["custom-quick"], ["ruff", "check", "."]]
    assert proposal["full"] == [["custom-full"]]
    assert proposal["added"] == [
        {"phase": "quick", "argv": ["ruff", "check", "."], "why": proposal["added"][0]["why"]}
    ]
    assert proposal["added"][0]["why"]


def test_proposal_adds_linters_to_quick_and_test_runner_to_full() -> None:
    report = report_with(
        entry("ruff", "linter", "ruff", ["ruff", "check", "."]),
        entry("mypy", "typecheck", "mypy", ["mypy", "."]),
        entry("pytest", "test", "pytest", ["pytest", "-q"]),
    )

    proposal = propose_gates(report, {})

    assert proposal["quick"] == [["ruff", "check", "."], ["mypy", "."]]
    assert proposal["full"] == [["pytest", "-q"]]
    assert [(item["phase"], item["argv"]) for item in proposal["added"]] == [
        ("quick", ["ruff", "check", "."]),
        ("quick", ["mypy", "."]),
        ("full", ["pytest", "-q"]),
    ]
    assert all(isinstance(item["why"], str) and item["why"] for item in proposal["added"])


def test_proposal_never_adds_a_command_without_argv() -> None:
    report = report_with(
        entry("ci", "ci", "github-actions", None),
        entry("lockfile", "lockfile", "poetry", None),
        entry("ruff", "linter", "ruff", []),
        entry("pytest", "test", "pytest", None),
    )

    proposal = propose_gates(report, {"quick": [["flake8"]], "full": [["tox"]]})

    assert proposal["quick"] == [["flake8"]]
    assert proposal["full"] == [["tox"]]
    assert proposal["added"] == []


def test_proposal_is_idempotent_when_applied_twice() -> None:
    report = report_with(
        entry("ruff", "linter", "ruff", ["ruff", "check", "."]),
        entry("pytest", "test", "pytest", ["pytest"]),
    )

    first = propose_gates(report, {})
    second = propose_gates(report, {"quick": first["quick"], "full": first["full"]})

    assert second["quick"] == first["quick"]
    assert second["full"] == first["full"]
    assert second["added"] == []


def test_empty_report_changes_nothing() -> None:
    configured = {"quick": [["flake8"]], "full": [["tox"]], "slots": 3}

    assert propose_gates({}, configured) == {
        "quick": [["flake8"]],
        "full": [["tox"]],
        "added": [],
    }
    assert propose_gates({"existing": []}, configured)["quick"] == [["flake8"]]


def test_apply_writes_through_set_config_and_keeps_other_gate_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = make_env(tmp_path)
    repo = make_repo(tmp_path)
    store = QueueStore(env, repo)
    add_queue(store)
    store.set_config(
        "gates",
        {
            "quick": [["flake8"]],
            "full": [["tox"]],
            "setup": [["install-deps"]],
            "slots": 2,
            "baseGate": True,
            "timeoutSeconds": 120,
        },
    )

    calls: list[tuple[str, dict[str, Any]]] = []
    original = QueueStore.set_config

    def spy(self: QueueStore, section: str, value: Any) -> None:
        calls.append((section, dict(value)))
        original(self, section, value)

    monkeypatch.setattr(QueueStore, "set_config", spy)
    proposal = {
        "quick": [["flake8"], ["ruff", "check", "."]],
        "full": [["tox"], ["pytest"]],
        "added": [],
    }

    apply_gates(env, repo, proposal)

    assert calls and calls[0][0] == "gates"
    gates = QueueStore(env, repo).config()["gates"]
    assert gates["quick"] == [["flake8"], ["ruff", "check", "."]]
    assert gates["full"] == [["tox"], ["pytest"]]
    assert gates["setup"] == [["install-deps"]]
    assert gates["slots"] == 2
    assert gates["baseGate"] is True
    assert gates["timeoutSeconds"] == 120


def test_apply_without_a_queue_raises_checks_error(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    repo = make_repo(tmp_path)
    store = QueueStore(env, repo)

    with pytest.raises(ChecksError):
        apply_gates(env, repo, {"quick": [], "full": [], "added": []})

    assert not store.config_path.is_file()


def test_apply_runs_no_subprocess(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = make_env(tmp_path)
    repo = make_repo(tmp_path)
    add_queue(QueueStore(env, repo))
    directory = QueueStore(env, repo).directory
    # QueueStore.__init__ shells out to `git rev-parse`; pin the directory it
    # already resolved so this test observes apply_gates only.
    monkeypatch.setattr("pitwall.agents.queue_store.queue_directory", lambda _env, _root: directory)

    def forbidden(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("apply_gates must not run a command")

    monkeypatch.setattr(subprocess, "run", forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)
    monkeypatch.setattr(os, "system", forbidden)

    apply_gates(env, repo, {"quick": [["ruff", "check", "."]], "full": [["pytest"]], "added": []})

    assert QueueStore(env, repo).config()["gates"]["quick"] == [["ruff", "check", "."]]
