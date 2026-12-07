"""``pitwall agents queue config`` and the ``queue show`` drift hint (audit C10)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from pitwall.agents.cli import build_parser
from pitwall.agents.gate_config import parse_gate_config
from pitwall.agents.queue_cli import handle_queue
from pitwall.agents.queue_store import QueueStore

HINT = "committed configuration differs from this queue (run: pitwall agents queue config status)"


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(root)], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.name", "Test"], check=True)
    monkeypatch.chdir(root)
    return root


@pytest.fixture
def env(tmp_path: Path) -> dict[str, str]:
    return {"PITWALL_AGENTS_STATE_HOME": str(tmp_path / "state")}


def store(env: dict[str, str], repo: Path) -> QueueStore:
    return QueueStore(env, repo)


def write_shared(repo: Path, value: object) -> Path:
    path = repo / ".pitwall" / "queue.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")
    return path


def run_cli(argv: list[str], env: dict[str, str]) -> int:
    return handle_queue(build_parser().parse_args(argv), env)


def add_task(env: dict[str, str], repo: Path) -> None:
    store(env, repo).add([{"title": "one", "brief": "Do one."}])


def test_status_absent_text_and_json(
    repo: Path, env: dict[str, str], capsys: pytest.CaptureFixture[str]
) -> None:
    assert run_cli(["queue", "config", "status"], env) == 0
    captured = capsys.readouterr()
    assert captured.out == "no committed queue configuration at .pitwall/queue.json\n"
    assert captured.err == ""

    assert run_cli(["queue", "config", "status", "--json"], env) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload == {
        "present": False,
        "path": str(repo / ".pitwall" / "queue.json"),
        "drift": [],
        "untrusted": False,
        "committedSetupHash": None,
        "currentSetupHash": parse_gate_config(None).setup_hash(),
    }


def test_status_in_sync(
    repo: Path, env: dict[str, str], capsys: pytest.CaptureFixture[str]
) -> None:
    store(env, repo).set_config("push", {"minTasks": 4})
    write_shared(repo, {"schemaVersion": 1, "push": {"minTasks": 4}})

    assert run_cli(["queue", "config", "status"], env) == 0
    assert capsys.readouterr().out == "in sync\n"

    assert run_cli(["queue", "config", "status", "--json"], env) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["present"] is True
    assert payload["drift"] == []
    assert payload["untrusted"] is False


def test_status_drift_line_and_exit(
    repo: Path, env: dict[str, str], capsys: pytest.CaptureFixture[str]
) -> None:
    write_shared(
        repo,
        {
            "schemaVersion": 1,
            "push": {"minTasks": 4},
            "concurrency": {"maxConcurrency": 2},
        },
    )

    assert run_cli(["queue", "config", "status"], env) == 1
    captured = capsys.readouterr()
    assert captured.out == "drift: push, concurrency\n"
    assert captured.err == ""

    assert run_cli(["queue", "config", "status", "--json"], env) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["drift"] == ["push", "concurrency"]
    assert payload["untrusted"] is False


def test_status_untrusted_gates_prints_both_lines(
    repo: Path, env: dict[str, str], capsys: pytest.CaptureFixture[str]
) -> None:
    store(env, repo).set_config("gates", {"quick": [["pytest"]]})
    old_hash = store(env, repo).config()["setupHash"]
    new_hash = parse_gate_config({"quick": [["pytest", "-x"]]}).setup_hash()
    write_shared(
        repo,
        {
            "schemaVersion": 1,
            "gates": {"quick": [["pytest", "-x"]]},
            "push": {"minTasks": 4},
        },
    )

    assert run_cli(["queue", "config", "status"], env) == 1
    lines = capsys.readouterr().out.splitlines()
    assert lines == [
        "drift: gates, push",
        f"gate commands differ (setup {old_hash[:12]} -> {new_hash[:12]});"
        " apply with: pitwall agents queue config sync --trust",
    ]

    assert run_cli(["queue", "config", "status", "--json"], env) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["untrusted"] is True
    assert payload["committedSetupHash"] == new_hash
    assert payload["currentSetupHash"] == old_hash


def test_sync_without_trust_skips_gates(
    repo: Path, env: dict[str, str], capsys: pytest.CaptureFixture[str]
) -> None:
    store(env, repo).set_config("gates", {"quick": [["pytest"]]})
    old_hash = store(env, repo).config()["setupHash"]
    new_hash = parse_gate_config({"quick": [["pytest", "-x"]]}).setup_hash()
    write_shared(
        repo,
        {
            "schemaVersion": 1,
            "gates": {"quick": [["pytest", "-x"]]},
            "push": {"minTasks": 4},
        },
    )

    assert run_cli(["queue", "config", "sync"], env) == 1
    captured = capsys.readouterr()
    assert captured.out.splitlines() == [
        "applied: push",
        f"skipped: gates: gate commands changed (setup {old_hash[:12]} -> {new_hash[:12]});"
        " rerun with --trust",
    ]
    config = store(env, repo).config()
    assert config["gates"] == {"quick": [["pytest"]]}
    assert config["setupHash"] == old_hash
    assert config["push"]["minTasks"] == 4


def test_sync_with_trust_applies_gates(
    repo: Path, env: dict[str, str], capsys: pytest.CaptureFixture[str]
) -> None:
    store(env, repo).set_config("gates", {"quick": [["pytest"]]})
    new_hash = parse_gate_config({"quick": [["pytest", "-x"]]}).setup_hash()
    write_shared(
        repo,
        {
            "schemaVersion": 1,
            "gates": {"quick": [["pytest", "-x"]]},
            "push": {"minTasks": 4},
        },
    )

    assert run_cli(["queue", "config", "sync", "--trust"], env) == 0
    assert capsys.readouterr().out == "applied: gates, push\n"
    config = store(env, repo).config()
    assert config["gates"] == {"quick": [["pytest", "-x"]]}
    assert config["setupHash"] == new_hash
    assert config["push"]["minTasks"] == 4


def test_sync_json_and_nothing_to_apply(
    repo: Path, env: dict[str, str], capsys: pytest.CaptureFixture[str]
) -> None:
    assert run_cli(["queue", "config", "sync"], env) == 0
    assert capsys.readouterr().out == "nothing to apply\n"

    write_shared(repo, {"schemaVersion": 1})
    assert run_cli(["queue", "config", "sync"], env) == 0
    assert capsys.readouterr().out == "nothing to apply\n"

    assert run_cli(["queue", "config", "sync", "--json"], env) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload == {
        "applied": [],
        "skipped": [],
        "path": str(repo / ".pitwall" / "queue.json"),
    }


def test_sync_bad_file_prints_error_and_exits(
    repo: Path, env: dict[str, str], capsys: pytest.CaptureFixture[str]
) -> None:
    path = write_shared(repo, {"schemaVersion": 1, "runState": {}})

    assert run_cli(["queue", "config", "sync"], env) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == f"pitwall agents: {path} has unknown top-level key runState\n"


def test_show_prints_drift_hint_only_with_drift(
    repo: Path, env: dict[str, str], capsys: pytest.CaptureFixture[str]
) -> None:
    add_task(env, repo)

    assert run_cli(["queue", "show"], env) == 0
    baseline = capsys.readouterr().out
    assert HINT not in baseline
    assert baseline.splitlines()[0] == "ID\tSTATE\tPRIORITY\tMODE\tDEPS\tTITLE"

    write_shared(repo, {"schemaVersion": 1, "push": {"minTasks": 4}})
    assert run_cli(["queue", "show"], env) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == HINT
    assert lines[1:] == baseline.splitlines()

    assert run_cli(["queue", "show", "--json"], env) == 0
    assert HINT not in capsys.readouterr().out

    store(env, repo).set_config("push", {"minTasks": 4})
    assert run_cli(["queue", "show"], env) == 0
    assert HINT not in capsys.readouterr().out


def test_show_is_byte_identical_when_no_file_exists(
    repo: Path, env: dict[str, str], capsys: pytest.CaptureFixture[str]
) -> None:
    add_task(env, repo)
    assert run_cli(["queue", "show"], env) == 0
    baseline: str = capsys.readouterr().out

    write_shared(repo, {"schemaVersion": 1, "push": {"minTasks": 4}})
    (repo / ".pitwall" / "queue.json").unlink()

    assert run_cli(["queue", "show"], env) == 0
    assert capsys.readouterr().out == baseline
