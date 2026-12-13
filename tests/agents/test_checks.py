"""Checks scanner, report and state for the project queue (plan Task 21, spec 8)."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from pitwall.agents.checks import (
    ChecksError,
    build_report,
    dismiss,
    restore,
    scan_project,
    set_hidden,
    write_report,
)
from pitwall.agents.evidence import GateRunLog
from pitwall.agents.queue_store import QueueStore

SUGGESTION_KEYS = (
    "no-gates-configured",
    "noop-gate",
    "no-test-runner",
    "gate-always-red",
    "no-linter",
    "no-type-check",
    "tests-not-in-ci",
    "manifest-without-lockfile",
    "no-precommit",
    "no-ci-config",
)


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


def keys(report: dict[str, Any]) -> set[str]:
    return {entry["key"] for entry in report["suggestions"]}


def suggestion(report: dict[str, Any], key: str) -> dict[str, Any]:
    for entry in report["suggestions"]:
        if entry["key"] == key:
            return entry
    raise AssertionError(f"{key} is not in the report: {sorted(keys(report))}")


def existing(report: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {entry["key"]: entry for entry in report["existing"]}


def write_rows(store: QueueStore, rows: list[dict[str, Any]]) -> None:
    log = GateRunLog(store.directory)
    for row in rows:
        log.append(row)


def test_scan_reads_files_and_runs_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = make_repo(tmp_path)
    (repo / "pyproject.toml").write_text("[tool.ruff]\nline-length = 100\n", encoding="utf-8")
    (repo / "Makefile").write_text("test:\n\tpytest\n", encoding="utf-8")
    (repo / ".github" / "workflows").mkdir(parents=True)
    (repo / ".github" / "workflows" / "ci.yml").write_text("jobs: {}\n", encoding="utf-8")

    def forbidden(*args: object, **kwargs: object) -> object:
        raise AssertionError("the checks scanner must not run anything")

    monkeypatch.setattr(subprocess, "run", forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)
    monkeypatch.setattr(os, "system", forbidden)
    monkeypatch.setattr(os, "execv", forbidden)
    monkeypatch.setattr(os, "execve", forbidden)
    monkeypatch.setattr(os, "execvp", forbidden)

    report = scan_project(repo)

    assert {entry["tool"] for entry in report["existing"]} >= {"ruff", "test", "github-actions"}
    assert report["schemaVersion"] == 1


def test_detects_pyproject_ruff_mypy_pytest(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    (repo / "pyproject.toml").write_text(
        """
[tool.ruff]
line-length = 100

[tool.mypy]
strict = true

[tool.pytest.ini_options]
testpaths = ["tests"]
""",
        encoding="utf-8",
    )

    found = existing(scan_project(repo))

    assert found["ruff"]["kind"] == "linter"
    assert found["ruff"]["argv"] == ["ruff", "check", "."]
    assert found["mypy"]["kind"] == "typecheck"
    assert found["mypy"]["argv"] == ["mypy", "."]
    assert found["pytest"]["kind"] == "test"
    assert found["pytest"]["argv"] == ["pytest"]
    assert found["ruff"]["source"] == "pyproject.toml"


def test_detects_package_json_scripts_and_lockfile(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    (repo / "package.json").write_text(
        json.dumps(
            {
                "scripts": {
                    "lint": "eslint .",
                    "test": "vitest run",
                    "typecheck": "tsc --noEmit",
                },
                "devDependencies": {"eslint": "^9.0.0"},
            }
        ),
        encoding="utf-8",
    )
    (repo / "package-lock.json").write_text("{}\n", encoding="utf-8")

    found = existing(scan_project(repo))

    assert found["npm:lint"]["kind"] == "linter"
    assert found["npm:lint"]["argv"] == ["npm", "run", "lint"]
    assert found["npm:test"]["kind"] == "test"
    assert found["npm:test"]["argv"] == ["npm", "test"]
    assert found["npm:typecheck"]["kind"] == "typecheck"
    assert found["package-lock.json"]["kind"] == "lockfile"
    assert found["package-lock.json"]["argv"] is None


def test_makefile_targets_found(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    (repo / "Makefile").write_text(
        ".PHONY: lint test\n\nlint:\n\truff check .\n\ntest:\n\tpytest\n\nrelease:\n\techo ship\n",
        encoding="utf-8",
    )

    found = existing(scan_project(repo))

    assert found["make:lint"]["kind"] == "linter"
    assert found["make:lint"]["argv"] == ["make", "lint"]
    assert found["make:test"]["kind"] == "test"
    assert found["make:test"]["argv"] == ["make", "test"]
    assert "make:release" not in found


def test_workflow_files_github_and_forgejo(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    github = repo / ".github" / "workflows"
    github.mkdir(parents=True)
    (github / "ci.yml").write_text("jobs: {}\n", encoding="utf-8")
    forgejo = repo / ".forgejo" / "workflows"
    forgejo.mkdir(parents=True)
    (forgejo / "ci.yaml").write_text("jobs: {}\n", encoding="utf-8")

    found = existing(scan_project(repo))

    assert found[".github/workflows/ci.yml"]["kind"] == "ci"
    assert found[".github/workflows/ci.yml"]["source"] == ".github/workflows/ci.yml"
    assert found[".forgejo/workflows/ci.yaml"]["kind"] == "ci"


def test_precommit_config_found(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    (repo / ".pre-commit-config.yaml").write_text("repos: []\n", encoding="utf-8")

    found = existing(scan_project(repo))

    assert found["pre-commit"]["kind"] == "precommit"
    assert found["pre-commit"]["argv"] == ["pre-commit", "run", "--all-files"]


@pytest.mark.parametrize("key", SUGGESTION_KEYS)
def test_each_catalogue_suggestion_fires_and_clears(
    key: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = make_env(tmp_path)
    repo = make_repo(tmp_path)
    store = QueueStore(env, repo)
    add_queue(store)

    def fires(*, present: bool) -> None:
        report = build_report(env, repo)
        if present:
            assert key in keys(report)
        else:
            assert key not in keys(report)

    if key == "no-gates-configured":
        fires(present=True)
        store.set_config("gates", {"quick": [["pytest"]]})
        fires(present=False)
    elif key == "noop-gate":
        store.set_config("gates", {"quick": [["true"]]})
        fires(present=True)
        store.set_config("gates", {"quick": [["pytest"]]})
        fires(present=False)
    elif key == "no-test-runner":
        fires(present=True)
        (repo / "pyproject.toml").write_text("[tool.pytest.ini_options]\n", encoding="utf-8")
        fires(present=False)
    elif key == "gate-always-red":
        store.set_config("gates", {"quick": [["pytest"]]})
        write_rows(
            store,
            [
                {"at": "2026-12-05T00:00:00Z", "command": "pytest", "green": False},
                {"at": "2026-12-05T00:01:00Z", "command": "pytest", "green": False},
                {"at": "2026-12-05T00:02:00Z", "command": "pytest", "green": False},
            ],
        )
        fires(present=True)
        write_rows(store, [{"at": "2026-12-05T00:03:00Z", "command": "pytest", "green": True}])
        fires(present=False)
    elif key == "no-linter":
        fires(present=True)
        (repo / "ruff.toml").write_text("line-length = 100\n", encoding="utf-8")
        fires(present=False)
    elif key == "no-type-check":
        fires(present=True)
        (repo / "mypy.ini").write_text("[mypy]\nstrict = True\n", encoding="utf-8")
        fires(present=False)
    elif key == "tests-not-in-ci":
        (repo / "pyproject.toml").write_text("[tool.pytest.ini_options]\n", encoding="utf-8")
        workflows = repo / ".github" / "workflows"
        workflows.mkdir(parents=True)
        (workflows / "ci.yml").write_text(
            "jobs:\n  lint:\n    steps:\n      - run: ruff check .\n", encoding="utf-8"
        )
        fires(present=True)
        (workflows / "ci.yml").write_text(
            "jobs:\n  test:\n    steps:\n      - run: pytest\n", encoding="utf-8"
        )
        fires(present=False)
    elif key == "manifest-without-lockfile":
        (repo / "pyproject.toml").write_text("[project]\nname = 'demo'\n", encoding="utf-8")
        fires(present=True)
        (repo / "uv.lock").write_text("version = 1\n", encoding="utf-8")
        fires(present=False)
    elif key == "no-precommit":
        fires(present=True)
        (repo / ".pre-commit-config.yaml").write_text("repos: []\n", encoding="utf-8")
        fires(present=False)
    elif key == "no-ci-config":
        fires(present=True)
        workflows = repo / ".github" / "workflows"
        workflows.mkdir(parents=True)
        (workflows / "ci.yml").write_text("jobs: {}\n", encoding="utf-8")
        fires(present=False)
    else:  # pragma: no cover - guards against a catalogue key without a case
        raise AssertionError(f"no fixture for {key}")


@pytest.mark.parametrize(
    "argv",
    [
        ["true"],
        ["sh", "-c", "exit 0"],
        ["exit", "0"],
        [":"],
    ],
)
def test_noop_gate_variants(argv: list[str], tmp_path: Path) -> None:
    env = make_env(tmp_path)
    repo = make_repo(tmp_path)
    store = QueueStore(env, repo)
    add_queue(store)
    store.set_config("gates", {"quick": [argv]})

    report = build_report(env, repo)

    assert "noop-gate" in keys(report)
    assert " ".join(argv) in suggestion(report, "noop-gate")["title"]


def test_gate_always_red_needs_three_reds_and_no_green(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    repo = make_repo(tmp_path)
    store = QueueStore(env, repo)
    add_queue(store)
    store.set_config("gates", {"quick": [["pytest"]]})

    write_rows(
        store,
        [
            {"at": f"2026-12-05T00:0{index}:00Z", "command": "pytest", "green": False}
            for index in range(2)
        ],
    )
    assert "gate-always-red" not in keys(build_report(env, repo))

    write_rows(store, [{"at": "2026-12-05T00:02:00Z", "command": "pytest", "green": False}])
    assert "gate-always-red" in keys(build_report(env, repo))

    write_rows(store, [{"at": "2026-12-05T00:03:00Z", "command": "pytest", "green": True}])
    assert "gate-always-red" not in keys(build_report(env, repo))


def test_report_written_only_with_a_queue(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    repo = make_repo(tmp_path)
    store = QueueStore(env, repo)

    report = build_report(env, repo)
    assert write_report(env, repo, report) is None
    assert not (store.directory / "checks-report.json").exists()

    add_queue(store)
    report = build_report(env, repo)
    path = write_report(env, repo, report)

    assert path == store.directory / "checks-report.json"
    assert json.loads(path.read_text(encoding="utf-8")) == report


def test_dismiss_restore_persist_and_dismissed_stays_away(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    repo = make_repo(tmp_path)
    store = QueueStore(env, repo)
    add_queue(store)

    assert suggestion(build_report(env, repo), "no-linter")["dismissed"] is False

    dismiss(env, repo, "no-linter")

    first = suggestion(build_report(env, repo), "no-linter")
    second = suggestion(build_report(env, repo), "no-linter")
    assert first["dismissed"] is True
    assert second["dismissed"] is True

    restore(env, repo, "no-linter")

    assert suggestion(build_report(env, repo), "no-linter")["dismissed"] is False


def test_unknown_key_raises(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    repo = make_repo(tmp_path)
    add_queue(QueueStore(env, repo))

    with pytest.raises(ChecksError, match="unknown suggestion"):
        dismiss(env, repo, "not-a-suggestion")
    with pytest.raises(ChecksError, match="unknown suggestion"):
        restore(env, repo, "not-a-suggestion")


def test_corrupt_state_stops_with_restore_hint_and_repairs_nothing(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    repo = make_repo(tmp_path)
    store = QueueStore(env, repo)
    add_queue(store)
    state_path = store.directory / "checks-state.json"
    state_path.write_text("{not json", encoding="utf-8")

    with pytest.raises(ChecksError, match="restore"):
        build_report(env, repo)

    assert state_path.read_text(encoding="utf-8") == "{not json"


def test_hidden_state_round_trips(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    repo = make_repo(tmp_path)
    add_queue(QueueStore(env, repo))

    assert build_report(env, repo)["hidden"] is False
    set_hidden(env, repo, True)
    assert build_report(env, repo)["hidden"] is True
    set_hidden(env, repo, False)
    assert build_report(env, repo)["hidden"] is False


def test_symlink_leaving_repo_is_not_read(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    repo = make_repo(tmp_path)
    outside = tmp_path / "outside-pyproject.toml"
    outside.write_text("[tool.ruff]\nline-length = 100\n", encoding="utf-8")
    (repo / "pyproject.toml").symlink_to(outside)

    report = build_report(env, repo)

    assert "ruff" not in existing(report)
    assert "no-linter" in keys(report)
