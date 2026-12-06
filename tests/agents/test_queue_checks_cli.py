"""``pitwall agents queue checks``: report, show, plan, dismiss, restore, off/on (Task 22)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import types
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from pitwall.agents.checks import build_report, dismiss
from pitwall.agents.cli import build_parser
from pitwall.agents.evidence import GateRunLog
from pitwall.agents.queue_cli import handle_queue
from pitwall.agents.queue_store import QueueStore

IMPORTANT = "no-test-runner"
IMPORTANT_TITLE = "No test runner found"
SIGNATURE = "sig-1"
GUARD_ID = "guard-1"
GUARD_TITLE = "No repeated signature sig-1"
DID_NOT_HOLD = f"guard-did-not-hold:{GUARD_ID}"
CORRUPT_KEY = "guards-registry-corrupt"


@dataclass
class Fixture:
    root: Path
    repo: Path
    env: dict[str, str]

    @property
    def store(self) -> QueueStore:
        return QueueStore(self.env, self.repo)

    def report_path(self) -> Path:
        return self.store.directory / "checks-report.json"


@pytest.fixture
def fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Fixture:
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
    monkeypatch.chdir(repo)
    return Fixture(tmp_path, repo, env)


def run_cli(argv: list[str], env: dict[str, str]) -> int:
    return handle_queue(build_parser().parse_args(argv), env)


def add_queue(fixture: Fixture, capsys: pytest.CaptureFixture[str]) -> None:
    tasks_file = fixture.root / "tasks.json"
    tasks_file.write_text(
        json.dumps([{"title": "seed task", "brief": "seed", "mode": "write"}]), encoding="utf-8"
    )
    assert run_cli(["queue", "add", "--file", str(tasks_file)], fixture.env) == 0
    capsys.readouterr()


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


def give_a_failing_guard(fixture: Fixture) -> None:
    write_registry(fixture.repo, date=iso_days_ago(2))
    write_incidents(fixture.store, at=iso_days_ago(1))


def test_checks_prints_report_and_writes_only_with_a_queue(
    fixture: Fixture, capsys: pytest.CaptureFixture[str]
) -> None:
    (fixture.repo / "pyproject.toml").write_text(
        "[tool.ruff]\nline-length = 100\n", encoding="utf-8"
    )
    assert run_cli(["queue", "checks"], fixture.env) == 0
    output = capsys.readouterr().out
    assert IMPORTANT_TITLE in output
    assert "[important]" in output
    assert "the files say ruff is set up" in output
    assert "this works" not in output
    assert not fixture.report_path().exists()

    add_queue(fixture, capsys)
    assert run_cli(["queue", "checks"], fixture.env) == 0
    capsys.readouterr()
    written = json.loads(fixture.report_path().read_text(encoding="utf-8"))
    assert written["schemaVersion"] == 1
    assert any(item["key"] == IMPORTANT for item in written["suggestions"])


def test_show_describes_one_suggestion_and_unknown_key_exits_1(
    fixture: Fixture, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run_cli(["queue", "checks", "show", IMPORTANT], fixture.env) == 0
    output = capsys.readouterr().out
    assert "Add a test runner" in output
    assert "no behavioural check" in output
    assert "one task" in output
    assert "approve" in output

    assert run_cli(["queue", "checks", "show", "not-a-key"], fixture.env) == 1
    assert capsys.readouterr().err.startswith("pitwall agents:")


def test_plan_adds_one_proposed_read_task_with_source_checks(
    fixture: Fixture, capsys: pytest.CaptureFixture[str]
) -> None:
    add_queue(fixture, capsys)
    assert run_cli(["queue", "checks", "plan", IMPORTANT], fixture.env) == 0
    output = capsys.readouterr().out
    document = fixture.store.read()
    assert len(document["tasks"]) == 2
    planned = document["tasks"][-1]
    assert planned["state"] == "proposed"
    assert planned["mode"] == "read"
    assert planned["source"] == "checks"
    assert IMPORTANT_TITLE in planned["title"]
    assert "investigation" in planned["prompt"].lower()
    assert "plan" in planned["prompt"].lower()
    assert planned["id"] in output
    assert f"queue approve {planned['id']}" in output


def test_plan_without_a_queue_exits_1(fixture: Fixture, capsys: pytest.CaptureFixture[str]) -> None:
    assert run_cli(["queue", "checks", "plan", IMPORTANT], fixture.env) == 1
    captured = capsys.readouterr()
    assert captured.err.startswith("pitwall agents:")
    assert "queue add" in captured.err


def test_show_describes_a_guard_that_did_not_hold(
    fixture: Fixture, capsys: pytest.CaptureFixture[str]
) -> None:
    add_queue(fixture, capsys)
    give_a_failing_guard(fixture)

    assert run_cli(["queue", "checks", "show", DID_NOT_HOLD], fixture.env) == 0
    output = capsys.readouterr().out
    assert "A guard did not hold" in output
    assert "why: 2 matching failure(s) returned after this guard was added." in output
    assert (
        "next: Open the guard with `queue guards`, then retire it or ask for a stronger one."
        in output
    )


def test_show_describes_the_corrupt_registry_item(
    fixture: Fixture, capsys: pytest.CaptureFixture[str]
) -> None:
    add_queue(fixture, capsys)
    registry = fixture.repo / ".pitwall" / "guards.json"
    registry.parent.mkdir(parents=True, exist_ok=True)
    registry.write_text("{not json", encoding="utf-8")

    assert run_cli(["queue", "checks", "show", CORRUPT_KEY], fixture.env) == 0
    output = capsys.readouterr().out
    assert "The guard registry is corrupt" in output
    assert "why:" in output
    assert "next:" in output


def test_plan_for_a_dynamic_key_adds_one_proposed_read_task_with_source_checks(
    fixture: Fixture, capsys: pytest.CaptureFixture[str]
) -> None:
    add_queue(fixture, capsys)
    give_a_failing_guard(fixture)

    assert run_cli(["queue", "checks", "plan", DID_NOT_HOLD], fixture.env) == 0
    output = capsys.readouterr().out
    document = fixture.store.read()
    assert len(document["tasks"]) == 2
    planned = document["tasks"][-1]
    assert planned["state"] == "proposed"
    assert planned["mode"] == "read"
    assert planned["source"] == "checks"
    assert "A guard did not hold" in planned["title"]
    assert DID_NOT_HOLD in planned["prompt"]
    assert "investigation" in planned["prompt"].lower()
    assert planned["id"] in output
    assert f"queue approve {planned['id']}" in output


def test_show_and_plan_still_reject_an_unknown_key_with_exit_1_and_one_line(
    fixture: Fixture, capsys: pytest.CaptureFixture[str]
) -> None:
    add_queue(fixture, capsys)
    for command in ("show", "plan"):
        assert run_cli(["queue", "checks", command, "not-a-key"], fixture.env) == 1
        captured = capsys.readouterr()
        assert captured.err.startswith("pitwall agents:")
        assert captured.err.count("\n") == 1
        assert "unknown suggestion" in captured.err


def test_show_of_a_dynamic_key_that_is_not_in_the_current_report_is_rejected(
    fixture: Fixture, capsys: pytest.CaptureFixture[str]
) -> None:
    add_queue(fixture, capsys)

    assert run_cli(["queue", "checks", "show", "guard-did-not-hold:nope"], fixture.env) == 1
    captured = capsys.readouterr()
    assert captured.err.startswith("pitwall agents:")
    assert captured.err.count("\n") == 1


def test_gates_without_a_queue_exits_1(
    fixture: Fixture, capsys: pytest.CaptureFixture[str]
) -> None:
    for extra in (["gates"], ["gates", "--apply", "--yes"]):
        assert run_cli(["queue", "checks", *extra], fixture.env) == 1
        captured = capsys.readouterr()
        assert captured.err.startswith("pitwall agents:")
        assert captured.err.count("\n") == 1
        assert "a queue must be created first" in captured.err


def test_dismissed_card_does_not_return(
    fixture: Fixture, capsys: pytest.CaptureFixture[str]
) -> None:
    add_queue(fixture, capsys)
    assert run_cli(["queue", "checks", "dismiss", IMPORTANT], fixture.env) == 0
    assert capsys.readouterr().out.strip()

    assert run_cli(["queue", "checks"], fixture.env) == 0
    assert IMPORTANT_TITLE not in capsys.readouterr().out

    report = build_report(fixture.env, fixture.repo)
    entry = next(item for item in report["suggestions"] if item["key"] == IMPORTANT)
    assert entry["dismissed"] is True

    assert run_cli(["queue", "checks", "restore", IMPORTANT], fixture.env) == 0
    assert capsys.readouterr().out.strip()
    assert run_cli(["queue", "checks"], fixture.env) == 0
    assert IMPORTANT_TITLE in capsys.readouterr().out


def test_off_hides_marker_and_report_but_touches_no_gate(
    fixture: Fixture, capsys: pytest.CaptureFixture[str]
) -> None:
    add_queue(fixture, capsys)
    gates_file = fixture.root / "gates.json"
    gates_file.write_text(json.dumps({"quick": [["true"]], "full": [["true"]]}), encoding="utf-8")
    assert run_cli(["queue", "set", "gates", str(gates_file)], fixture.env) == 0
    capsys.readouterr()
    before = fixture.store.config_path.read_bytes()

    assert run_cli(["queue", "checks", "off"], fixture.env) == 0
    assert capsys.readouterr().out.strip()
    assert fixture.store.config_path.read_bytes() == before

    assert run_cli(["queue", "checks"], fixture.env) == 0
    output = capsys.readouterr().out
    assert "checks are off" in output
    assert "queue checks on" in output
    assert IMPORTANT_TITLE not in output

    assert run_cli(["queue", "show"], fixture.env) == 0
    assert "checks:" not in capsys.readouterr().out
    assert fixture.store.config_path.read_bytes() == before

    assert run_cli(["queue", "checks", "on"], fixture.env) == 0
    assert capsys.readouterr().out.strip()
    assert fixture.store.config_path.read_bytes() == before


def test_red_marker_shows_while_important_open(
    fixture: Fixture, capsys: pytest.CaptureFixture[str]
) -> None:
    add_queue(fixture, capsys)
    report = build_report(fixture.env, fixture.repo)
    expected = sum(
        1
        for item in report["suggestions"]
        if item["priority"] == "important" and not item["dismissed"]
    )
    assert expected >= 1
    assert run_cli(["queue", "show"], fixture.env) == 0
    captured = capsys.readouterr()
    assert f"checks: {expected} important suggestion(s) open" in captured.err
    assert "checks:" not in captured.out

    dismiss(fixture.env, fixture.repo, IMPORTANT)
    for item in report["suggestions"]:
        if item["priority"] == "important" and item["key"] != IMPORTANT:
            dismiss(fixture.env, fixture.repo, item["key"])
    assert run_cli(["queue", "show"], fixture.env) == 0
    captured = capsys.readouterr()
    assert "checks:" not in captured.out
    assert "checks:" not in captured.err


def test_checks_json_prints_the_report_document(
    fixture: Fixture, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run_cli(["queue", "checks", "--json"], fixture.env) == 0
    printed = json.loads(capsys.readouterr().out)
    assert set(printed) == {"schemaVersion", "existing", "suggestions", "hidden"}
    assert printed == build_report(fixture.env, fixture.repo)


def test_checks_commands_run_no_subprocess(
    fixture: Fixture, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    add_queue(fixture, capsys)
    real_run = subprocess.run
    real_popen = subprocess.Popen

    def _is_git(call: Any) -> bool:
        if isinstance(call, str | bytes):
            return False
        if not isinstance(call, (list, tuple)) or not call:
            return False
        return str(call[0]) == "git"

    def guarded_run(call: Any, *args: Any, **kwargs: Any) -> Any:
        if _is_git(call):
            return real_run(call, *args, **kwargs)
        raise AssertionError(f"checks must not run a subprocess: {call!r}")

    def guarded_popen(call: Any, *args: Any, **kwargs: Any) -> Any:
        if _is_git(call):
            return real_popen(call, *args, **kwargs)
        raise AssertionError(f"checks must not run a subprocess: {call!r}")

    def refuse(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("checks must not run a subprocess")

    monkeypatch.setattr(subprocess, "run", guarded_run)
    monkeypatch.setattr(subprocess, "Popen", guarded_popen)
    monkeypatch.setattr(os, "system", refuse)

    assert run_cli(["queue", "checks", "--json"], fixture.env) == 0
    capsys.readouterr()
    assert run_cli(["queue", "show"], fixture.env) == 0
    capsys.readouterr()


def test_commands_refuse_cleanly_outside_a_git_repo(tmp_path: Path) -> None:
    repo = Path(__file__).resolve().parents[2]
    workdir = tmp_path / "not-a-repo"
    workdir.mkdir()
    env = {
        **os.environ,
        "HOME": str(tmp_path / "home"),
        "PITWALL_AGENTS_STATE_HOME": str(tmp_path / "state"),
    }
    for argv in (
        ["checks"],
        ["checks", "show", IMPORTANT],
        ["checks", "plan", IMPORTANT],
        ["checks", "off"],
    ):
        result = subprocess.run(
            ["uv", "run", "--project", str(repo), "pitwall", "agents", "queue", *argv],
            cwd=workdir,
            env=env,
            capture_output=True,
            text=True,
            timeout=180,
        )
        assert result.returncode == 1, (argv, result.stderr[-800:])
        assert result.stderr.startswith("pitwall agents:"), (argv, result.stderr[-800:])
        assert "Traceback" not in result.stderr, (argv, result.stderr[-800:])
        assert len(result.stdout.strip().splitlines()) <= 1


def _give_the_project_a_ruff_config(fixture: Fixture) -> None:
    (fixture.repo / "pyproject.toml").write_text(
        "[tool.ruff]\nline-length = 100\n", encoding="utf-8"
    )


def _set_gates(fixture: Fixture, capsys: pytest.CaptureFixture[str]) -> None:
    gates_file = fixture.root / "gates.json"
    gates_file.write_text(json.dumps({"quick": [["true"]], "full": [["true"]]}), encoding="utf-8")
    assert run_cli(["queue", "set", "gates", str(gates_file)], fixture.env) == 0
    capsys.readouterr()


def _guard_subprocess(monkeypatch: pytest.MonkeyPatch) -> None:
    real_run = subprocess.run
    real_popen = subprocess.Popen

    def is_git(call: Any) -> bool:
        return isinstance(call, (list, tuple)) and bool(call) and str(call[0]) == "git"

    def guarded_run(call: Any, *args: Any, **kwargs: Any) -> Any:
        if is_git(call):
            return real_run(call, *args, **kwargs)
        raise AssertionError(f"queue checks gates must not run a subprocess: {call!r}")

    def guarded_popen(call: Any, *args: Any, **kwargs: Any) -> Any:
        if is_git(call):
            return real_popen(call, *args, **kwargs)
        raise AssertionError(f"queue checks gates must not run a subprocess: {call!r}")

    def refuse(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("queue checks gates must not run a subprocess")

    monkeypatch.setattr(subprocess, "run", guarded_run)
    monkeypatch.setattr(subprocess, "Popen", guarded_popen)
    monkeypatch.setattr(os, "system", refuse)


def test_gates_proposal_keeps_configured_commands(
    fixture: Fixture, capsys: pytest.CaptureFixture[str]
) -> None:
    add_queue(fixture, capsys)
    _give_the_project_a_ruff_config(fixture)
    _set_gates(fixture, capsys)
    before = fixture.store.config_path.read_bytes()

    assert run_cli(["queue", "checks", "gates"], fixture.env) == 0
    output = capsys.readouterr().out
    lines = output.splitlines()
    quick = lines.index("quick:")
    assert lines[quick + 1].strip() == "true"
    full = lines.index("full:")
    assert lines[full + 1].strip() == "true"
    assert "ruff check ." in output
    assert "why:" in output
    assert fixture.store.config_path.read_bytes() == before


def test_apply_asks_and_refuses_non_tty_without_yes(
    fixture: Fixture, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    add_queue(fixture, capsys)
    _give_the_project_a_ruff_config(fixture)
    _set_gates(fixture, capsys)
    before = fixture.store.config_path.read_bytes()
    monkeypatch.setattr(sys, "stdin", types.SimpleNamespace(isatty=lambda: False))

    assert run_cli(["queue", "checks", "gates", "--apply"], fixture.env) == 1
    captured = capsys.readouterr()
    assert "--yes" in captured.err
    assert captured.err.startswith("pitwall agents:")
    assert fixture.store.config_path.read_bytes() == before


def test_apply_with_yes_writes_gates_and_runs_nothing(
    fixture: Fixture, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    add_queue(fixture, capsys)
    _give_the_project_a_ruff_config(fixture)
    _set_gates(fixture, capsys)
    _guard_subprocess(monkeypatch)

    assert run_cli(["queue", "checks", "gates", "--apply", "--yes"], fixture.env) == 0
    gates = fixture.store.config()["gates"]
    assert gates["quick"][0] == ["true"]
    assert ["ruff", "check", "."] in gates["quick"]
    assert gates["full"][0] == ["true"]


def test_apply_declined_on_a_tty_changes_nothing(
    fixture: Fixture, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    add_queue(fixture, capsys)
    _give_the_project_a_ruff_config(fixture)
    _set_gates(fixture, capsys)
    before = fixture.store.config_path.read_bytes()
    monkeypatch.setattr(
        sys,
        "stdin",
        types.SimpleNamespace(isatty=lambda: True, readline=lambda: "n\n"),
    )

    assert run_cli(["queue", "checks", "gates", "--apply"], fixture.env) == 1
    captured = capsys.readouterr()
    assert "Apply these gate commands? [y/N] " in captured.out
    assert fixture.store.config_path.read_bytes() == before
