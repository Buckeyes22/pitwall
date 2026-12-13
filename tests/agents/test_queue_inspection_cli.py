"""``pitwall agents queue inspection`` and ``queue guards`` (Task 26 part A)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from pitwall.agents.cli import build_parser
from pitwall.agents.evidence import GateRunLog
from pitwall.agents.guards import (
    record_guard,
    registry_entry,
    render_registry,
    with_entry,
)
from pitwall.agents.inspection import scan
from pitwall.agents.queue_cli import handle_queue
from pitwall.agents.queue_store import QueueStore
from pitwall.agents.run_store import state_root

SIGNATURE = "sig-drop-index"
GATE_TEST = "tests/agents/test_guards.py::test_explanation"
BASE_BRANCH = "main"


@dataclass
class Fixture:
    root: Path
    repo: Path
    env: dict[str, str]

    @property
    def store(self) -> QueueStore:
        return QueueStore(self.env, self.repo)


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
        json.dumps([{"title": "seed task", "brief": "seed", "mode": "write"}]),
        encoding="utf-8",
    )
    assert run_cli(["queue", "add", "--file", str(tasks_file)], fixture.env) == 0
    capsys.readouterr()


def set_inspection(fixture: Fixture, capsys: pytest.CaptureFixture[str], **values: Any) -> None:
    path = fixture.root / "inspection.json"
    path.write_text(json.dumps(values), encoding="utf-8")
    assert run_cli(["queue", "set", "inspection", str(path)], fixture.env) == 0
    capsys.readouterr()


def iso_ago(**delta: float) -> str:
    moment = datetime.now(UTC) - timedelta(**delta)
    return moment.isoformat(timespec="seconds").replace("+00:00", "Z")


def append_red_run(
    store: QueueStore,
    *,
    at: str,
    signature: str = SIGNATURE,
    task_id: str = "T-run",
    command: str = "pytest -q",
    error: str = "1 failed",
) -> None:
    GateRunLog(store.directory).append(
        {
            "at": at,
            "green": False,
            "signature": signature,
            "taskId": task_id,
            "command": command,
            "error": error,
        }
    )


def include_a_repeating_failure(store: QueueStore) -> None:
    append_red_run(store, at=iso_ago(minutes=80), task_id="T-101")
    append_red_run(store, at=iso_ago(minutes=40), task_id="T-102")


def test_inspection_command_lists_and_forces_a_scan(
    fixture: Fixture, capsys: pytest.CaptureFixture[str]
) -> None:
    add_queue(fixture, capsys)
    include_a_repeating_failure(fixture.store)

    assert run_cli(["queue", "inspection"], fixture.env) == 0
    output = capsys.readouterr().out
    document = fixture.store.read()
    inspection_tasks = [task for task in document["tasks"] if task.get("source") == "inspection"]
    assert len(inspection_tasks) == 1
    task = inspection_tasks[0]
    assert task["state"] == "proposed"
    assert SIGNATURE in task["title"]
    assert task["id"] in output
    assert task["title"] in output
    assert "new proposals:" in output

    assert run_cli(["queue", "inspection"], fixture.env) == 0
    output = capsys.readouterr().out
    assert "no new proposals" in output
    assert task["id"] in output
    assert len(fixture.store.read()["tasks"]) == 2


def test_inspection_command_forces_a_scan_even_right_after_a_scan(
    fixture: Fixture, capsys: pytest.CaptureFixture[str]
) -> None:
    add_queue(fixture, capsys)

    # The first command records a scan, so the hourly throttle is now in force.
    assert run_cli(["queue", "inspection"], fixture.env) == 0
    assert "no new proposals" in capsys.readouterr().out
    assert scan(fixture.env, fixture.repo) == []

    # A failure that starts repeating only after that scan is still new work.
    fresh = "sig-fresh-force"
    append_red_run(fixture.store, at=iso_ago(minutes=35), signature=fresh, task_id="T-201")
    append_red_run(fixture.store, at=iso_ago(minutes=5), signature=fresh, task_id="T-202")
    assert scan(fixture.env, fixture.repo) == []

    assert run_cli(["queue", "inspection"], fixture.env) == 0
    output = capsys.readouterr().out
    tasks = [task for task in fixture.store.read()["tasks"] if task.get("source") == "inspection"]
    assert len(tasks) == 1
    task = tasks[0]
    assert task["state"] == "proposed"
    assert fresh in task["title"]
    assert "new proposals:" in output
    assert task["id"] in output


def test_inspection_lists_pending_and_held_open_repeated_failures_and_not_other_states(
    fixture: Fixture, capsys: pytest.CaptureFixture[str]
) -> None:
    pending_id, held_id, proposed_id, merged_id, cancelled_id, other_id = fixture.store.add(
        [
            {"title": "pending failure", "state": "pending", "source": "inspection"},
            {"title": "held failure", "state": "held", "source": "inspection"},
            {"title": "proposed failure", "state": "proposed", "source": "inspection"},
            {"title": "merged failure", "state": "merged", "source": "inspection"},
            {"title": "cancelled failure", "state": "cancelled", "source": "inspection"},
            {"title": "checks proposal", "state": "proposed", "source": "checks"},
        ]
    )

    assert run_cli(["queue", "inspection"], fixture.env) == 0
    output = capsys.readouterr().out
    assert "open repeated failures:" in output
    for task_id in (pending_id, held_id, proposed_id):
        assert task_id in output
    for task_id in (merged_id, cancelled_id, other_id):
        assert task_id not in output
    states = {task["id"]: task["state"] for task in fixture.store.read()["tasks"]}
    assert states == {
        pending_id: "pending",
        held_id: "held",
        proposed_id: "proposed",
        merged_id: "merged",
        cancelled_id: "cancelled",
        other_id: "proposed",
    }


def test_inspection_off_says_so(fixture: Fixture, capsys: pytest.CaptureFixture[str]) -> None:
    add_queue(fixture, capsys)
    set_inspection(fixture, capsys, mode="off")
    include_a_repeating_failure(fixture.store)

    assert run_cli(["queue", "inspection"], fixture.env) == 0
    output = capsys.readouterr().out
    assert "inspection is off" in output
    assert "queue set inspection" in output
    assert len(output.strip().splitlines()) == 1
    assert len(fixture.store.read()["tasks"]) == 1


def test_inspection_snooze_command_holds_the_task(
    fixture: Fixture, capsys: pytest.CaptureFixture[str]
) -> None:
    add_queue(fixture, capsys)
    include_a_repeating_failure(fixture.store)
    assert run_cli(["queue", "inspection"], fixture.env) == 0
    capsys.readouterr()
    task_id = next(
        task["id"] for task in fixture.store.read()["tasks"] if task.get("source") == "inspection"
    )

    assert run_cli(["queue", "inspection", "snooze", task_id, "--days", "3"], fixture.env) == 0
    output = capsys.readouterr().out
    assert output.strip() == f"snoozed {task_id} for 3 days"
    held = next(task for task in fixture.store.read()["tasks"] if task["id"] == task_id)
    assert held["state"] == "held"


def install_gate_guard(repo: Path) -> str:
    """Write one active gate guard into the working-tree registry."""

    entry = registry_entry(
        guard_id="guard-drop-index",
        title="Drop index guard",
        explanation="The gate fails when the drop index regresses.",
        kind="gate",
        signature=SIGNATURE,
        command="pytest -q",
        area="src/pitwall",
        gate={"argv": ["pytest", "-q", GATE_TEST], "test": GATE_TEST},
        task_id="T-101",
        date="2026-01-01T00:00:00Z",
    )
    document = with_entry({"schemaVersion": 1, "guards": []}, entry)
    path = repo / ".pitwall" / "guards.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render_registry(document), encoding="utf-8")
    return str(entry["id"])


def gate_rows(store: QueueStore) -> str:
    """Three runs of the guard's command and one red run of another command."""

    command = " ".join(["pytest", "-q", GATE_TEST])
    first = iso_ago(minutes=60)
    last = iso_ago(minutes=30)
    log = GateRunLog(store.directory)
    log.append(
        {
            "at": first,
            "green": False,
            "command": command,
            "signature": SIGNATURE,
            "taskId": "T-101",
            "error": f"FAILED {GATE_TEST}",
        }
    )
    log.append(
        {
            "at": iso_ago(minutes=45),
            "green": True,
            "command": command,
            "signature": SIGNATURE,
            "taskId": "T-101",
        }
    )
    log.append(
        {
            "at": last,
            "green": False,
            "command": command,
            "signature": SIGNATURE,
            "taskId": "T-101",
            "error": f"FAILED {GATE_TEST}",
        }
    )
    log.append(
        {
            "at": iso_ago(minutes=20),
            "green": False,
            "command": "ruff check .",
            "signature": "sig-other",
            "taskId": "T-101",
            "error": "lint failed",
        }
    )
    return last


def test_guards_lists_registry_with_computed_measures(
    fixture: Fixture, capsys: pytest.CaptureFixture[str]
) -> None:
    add_queue(fixture, capsys)
    guard_id = install_gate_guard(fixture.repo)
    last_red = gate_rows(fixture.store)
    registry = fixture.repo / ".pitwall" / "guards.json"
    before = registry.read_bytes()

    assert run_cli(["queue", "guards"], fixture.env) == 0
    output = capsys.readouterr().out
    assert guard_id in output
    assert "active" in output
    assert "gate" in output
    assert "Drop index guard" in output
    assert "The gate fails when the drop index regresses." in output
    assert "caught 2 of 4 runs" in output
    assert f"last red {last_red}" in output
    assert registry.read_bytes() == before


def test_guards_empty_registry_message(
    fixture: Fixture, capsys: pytest.CaptureFixture[str]
) -> None:
    add_queue(fixture, capsys)
    assert run_cli(["queue", "guards"], fixture.env) == 0
    output = capsys.readouterr().out
    assert output.strip() == "no guards recorded"


def test_guards_json_output(fixture: Fixture, capsys: pytest.CaptureFixture[str]) -> None:
    add_queue(fixture, capsys)
    guard_id = install_gate_guard(fixture.repo)
    last_red = gate_rows(fixture.store)

    assert run_cli(["queue", "guards", "--json"], fixture.env) == 0
    printed = json.loads(capsys.readouterr().out)
    assert set(printed) == {"guards"}
    (entry,) = printed["guards"]
    assert entry["id"] == guard_id
    assert entry["state"] == "active"
    assert entry["kind"] == "gate"
    assert entry["measures"] == {
        "caughtSinceBuilt": 2,
        "runsSinceBuilt": 4,
        "lastRed": last_red,
    }


# --- a real integration worktree for retire ---------------------------------


def git(repo: Path, *args: str) -> str:
    result = subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True)
    return result.stdout.strip()


def make_repo(path: Path) -> Path:
    path.mkdir(parents=True)
    git(path, "init", "-q", "-b", BASE_BRANCH)
    git(path, "config", "user.email", "inspection-cli@example.invalid")
    git(path, "config", "user.name", "Inspection CLI Tests")
    (path / "file.txt").write_text("base\n", encoding="utf-8")
    git(path, "add", "file.txt")
    git(path, "commit", "-q", "-m", "initial")
    return path


def gate_argv(marker: Path) -> list[str]:
    script = "import sys\nopen(sys.argv[1], 'a', encoding='utf-8').write('gate\\n')\n"
    return [sys.executable, "-c", script, str(marker)]


def make_queue(env: dict[str, str], repo: Path, marker: Path) -> tuple[QueueStore, str]:
    store = QueueStore(env, repo)
    task_id = store.add(
        [
            {
                "title": f"Inspection: repeated failure {SIGNATURE} (pytest -q)",
                "state": "merged",
                "source": "inspection",
                "signature": SIGNATURE,
                "failureClass": "pytest -q",
                "area": "src/pitwall",
                "inspection": {"signature": SIGNATURE, "class": "pytest -q", "area": "src/pitwall"},
            }
        ]
    )[0]
    store.set_config("gates", {"quick": [gate_argv(marker)]})
    return store, task_id


def write_report(store: QueueStore, task_id: str) -> None:
    path = store.directory / "tasks" / task_id / "guard-report.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "kind": "gate",
                "explanation": "The gate fails when the drop index regresses.",
                "gateArgv": ["pytest", "-q", GATE_TEST],
                "test": GATE_TEST,
            }
        ),
        encoding="utf-8",
    )


def integration_registry(env: dict[str, str], store: QueueStore) -> dict[str, Any]:
    integration = state_root(env) / "integration" / store.directory.name[:12]
    path = integration / ".pitwall" / "guards.json"
    return json.loads(path.read_text(encoding="utf-8"))


def test_guards_retire_command_retires_and_keeps_the_entry(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = make_repo(tmp_path / "repo")
    env = {
        "PITWALL_AGENTS_STATE_HOME": str(tmp_path / "state"),
        "HOME": str(tmp_path / "home"),
        "PATH": os.environ.get("PATH", ""),
    }
    store, task_id = make_queue(env, repo, tmp_path / "gate.log")
    write_report(store, task_id)
    record_guard(env, repo, task_id)
    guard_id = integration_registry(env, store)["guards"][0]["id"]
    monkeypatch.chdir(repo)

    assert run_cli(["queue", "guards", "retire", guard_id], env) == 0
    output = capsys.readouterr().out
    assert output.strip() == f"retired {guard_id}"

    document = integration_registry(env, store)
    assert [entry["id"] for entry in document["guards"]] == [guard_id]
    assert document["guards"][0]["state"] == "retired"


def test_inspection_and_guards_commands_refuse_cleanly_outside_a_git_repo(
    tmp_path: Path,
) -> None:
    repo = Path(__file__).resolve().parents[2]
    workdir = tmp_path / "not-a-repo"
    workdir.mkdir()
    env = {
        **os.environ,
        "HOME": str(tmp_path / "home"),
        "PITWALL_AGENTS_STATE_HOME": str(tmp_path / "state"),
    }
    for argv in (
        ["inspection"],
        ["inspection", "snooze", "T-001"],
        ["guards"],
        ["guards", "retire", "guard-x"],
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


def test_inspection_and_guards_commands_refuse_when_there_is_no_queue_in_a_git_repo(
    fixture: Fixture, capsys: pytest.CaptureFixture[str]
) -> None:
    assert (fixture.repo / ".git").is_dir()
    assert not fixture.store.path.exists()

    for argv in (
        ["queue", "inspection"],
        ["queue", "inspection", "snooze", "T-1"],
        ["queue", "guards"],
        ["queue", "guards", "--json"],
        ["queue", "guards", "retire", "guard-x"],
    ):
        assert run_cli(argv, fixture.env) == 1, argv
        captured = capsys.readouterr()
        assert captured.out == "", argv
        lines = captured.err.strip().splitlines()
        assert len(lines) == 1, (argv, captured.err)
        assert lines[0].startswith("pitwall agents:"), argv
        assert "queue must be created first" in lines[0], argv
        assert "Traceback" not in captured.err, argv
        assert not fixture.store.path.exists(), argv
