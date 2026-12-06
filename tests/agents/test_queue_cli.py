"""Queue commands and the queue MCP tool (plan Task 16).

The CLI tests call the real handlers with a real :class:`QueueStore` on a
temporary state root. The MCP tests start the real channel server and use the
same task file shape the CLI reads.
"""

from __future__ import annotations

import fcntl
import json
import os
import subprocess
import sys
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from pitwall.agents.cli import build_parser
from pitwall.agents.decisions import park
from pitwall.agents.gate_config import parse_gate_config
from pitwall.agents.landing import BaseHealth
from pitwall.agents.queue_cli import handle_queue
from pitwall.agents.queue_runner import run_queue
from pitwall.agents.queue_store import QueueStore
from pitwall.agents.run_store import state_root, utc_now
from tests.agents.mcp_test_client import McpTestClient
from tests.agents.test_scheduler_delivery import DeliveryRunner


@dataclass
class QueueCLIFixture:
    root: Path
    repo: Path
    env: dict[str, str]
    state: dict[str, Any] = field(default_factory=dict)

    @property
    def store(self) -> QueueStore:
        return QueueStore(self.env, self.repo)


@pytest.fixture
def fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> QueueCLIFixture:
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
    return QueueCLIFixture(tmp_path, repo, env)


def task(title: str, **overrides: Any) -> dict[str, Any]:
    value: dict[str, Any] = {
        "title": title,
        "brief": f"Do {title}.",
        "route": {"provider": "opencode", "model": "test/model-1"},
        "mode": "write",
    }
    value.update(overrides)
    return value


def write_json(path: Path, value: Any) -> Path:
    path.write_text(json.dumps(value), encoding="utf-8")
    return path


def run_cli(argv: list[str], env: dict[str, str]) -> int:
    return handle_queue(build_parser().parse_args(argv), env)


def test_add_show_roundtrip_json(
    fixture: QueueCLIFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    tasks_file = write_json(
        fixture.root / "tasks.json",
        [task("first"), task("second", dependsOn=["T-001"], priority=4)],
    )

    assert run_cli(["queue", "add", "--file", str(tasks_file)], fixture.env) == 0
    ids = capsys.readouterr().out.splitlines()
    assert ids == ["T-001", "T-002"]

    assert run_cli(["queue", "show", "--json"], fixture.env) == 0
    payload = json.loads(capsys.readouterr().out)
    assert [record["id"] for record in payload["tasks"]] == ["T-001", "T-002"]
    assert payload["tasks"][1]["dependsOn"] == ["T-001"]
    assert payload["tasks"][1]["priority"] == 4
    assert payload["config"]["concurrency"] == {}


def test_explain_names_unmet_dependency(
    fixture: QueueCLIFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    tasks_file = write_json(
        fixture.root / "tasks.json",
        [task("first"), task("second", dependsOn=["T-001"])],
    )
    assert run_cli(["queue", "add", "--file", str(tasks_file)], fixture.env) == 0
    capsys.readouterr()

    assert run_cli(["queue", "explain", "T-002"], fixture.env) == 0
    line = capsys.readouterr().out.strip()
    assert "T-001" in line
    assert "pending" in line


def test_set_gates_then_show_includes_setup_hash(
    fixture: QueueCLIFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    gates = {"quick": [["true"]], "full": [["true"]]}
    gates_file = write_json(fixture.root / "gates.json", gates)

    assert run_cli(["queue", "set", "gates", str(gates_file)], fixture.env) == 0
    assert run_cli(["queue", "show", "--json"], fixture.env) == 0
    payload = json.loads(capsys.readouterr().out)

    assert payload["config"]["gates"] == gates
    assert payload["config"]["setupHash"] == parse_gate_config(gates).setup_hash()


def test_doctor_reports_orphan_worktree_and_does_not_delete_it(
    fixture: QueueCLIFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    orphan = state_root(fixture.env) / "worktrees" / str(uuid.uuid4())
    orphan.mkdir(parents=True)

    assert run_cli(["queue", "doctor"], fixture.env) == 1
    output = capsys.readouterr().out
    assert "orphaned worktree" in output
    assert orphan.name in output
    assert "a queue directory shared across machines is unsupported" in output
    assert orphan.is_dir()


def test_mcp_queue_tool_hidden_without_orchestrator_role(
    fixture: QueueCLIFixture,
) -> None:
    orchestrator_env = dict(fixture.env)
    client = McpTestClient(orchestrator_env)
    try:
        client.initialize()
        names = {tool["name"] for tool in client.request("tools/list")["result"]["tools"]}
        assert "queue" in names
    finally:
        client.close()

    subagent_env = {
        **fixture.env,
        "PITWALL_AGENTS_CHANNEL_DISPATCH_ID": str(uuid.uuid4()),
        "PITWALL_AGENTS_CHANNEL_STATE_ROOT": str(fixture.root / "state"),
    }
    client = McpTestClient(subagent_env)
    try:
        client.initialize()
        names = {tool["name"] for tool in client.request("tools/list")["result"]["tools"]}
        assert "queue" not in names
    finally:
        client.close()


def test_mcp_queue_add_validates_like_cli(
    fixture: QueueCLIFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    invalid = [{"id": "T-900", "title": "bad", "brief": "bad"}]
    invalid_file = write_json(fixture.root / "invalid.json", invalid)

    assert run_cli(["queue", "add", "--file", str(invalid_file)], fixture.env) == 1
    cli_error = capsys.readouterr().err
    assert "task ids are assigned by the queue" in cli_error

    client = McpTestClient(dict(fixture.env))
    try:
        client.initialize()
        refused = client.call("queue", {"operation": "add", "tasks": invalid})["result"]
        assert refused["isError"] is True
        assert "task ids are assigned by the queue" in refused["content"][0]["text"]

        added = client.call("queue", {"operation": "add", "tasks": [task("through mcp")]})["result"]
        assert added["isError"] is False
        assert added["structuredContent"]["ids"] == ["T-001"]

        shown = client.call("queue", {"operation": "show"})["result"]
        assert shown["isError"] is False
        assert shown["structuredContent"]["tasks"][0]["title"] == "through mcp"
    finally:
        client.close()

    stored = fixture.store.read()
    assert [record["id"] for record in stored["tasks"]] == ["T-001"]


def test_exit_codes(fixture: QueueCLIFixture, capsys: pytest.CaptureFixture[str]) -> None:
    # 0: an empty queue shows and waits cleanly.
    assert run_cli(["queue", "show"], fixture.env) == 0
    assert run_cli(["queue", "wait", "--timeout", "0"], fixture.env) == 0
    assert capsys.readouterr().out.strip().endswith("idle")

    # 1: a refused domain action, never a traceback.
    assert run_cli(["queue", "approve", "T-999"], fixture.env) == 1
    refused = capsys.readouterr().err
    assert "T-999" in refused
    assert "Traceback" not in refused

    # 1: an unknown settable key is refused.
    tasks_file = write_json(fixture.root / "tasks.json", [task("first")])
    assert run_cli(["queue", "add", "--file", str(tasks_file)], fixture.env) == 0
    capsys.readouterr()
    assert run_cli(["queue", "set", "T-001", "notAKey=1"], fixture.env) == 1
    assert "notAKey" in capsys.readouterr().err

    # 2: argparse owns usage errors.
    with pytest.raises(SystemExit) as raised:
        build_parser().parse_args(["queue", "show", "--not-an-option"])
    assert raised.value.code == 2
    with pytest.raises(SystemExit) as raised:
        build_parser().parse_args(["queue"])
    assert raised.value.code == 2


QUEUE_GIT_COMMANDS = (
    pytest.param(["queue", "show"], id="show"),
    pytest.param(["queue", "doctor"], id="doctor"),
    pytest.param(["queue", "explain", "T-001"], id="explain"),
    pytest.param(["queue", "approve", "T-001"], id="approve"),
    pytest.param(["queue", "cancel", "T-001"], id="cancel"),
    pytest.param(["queue", "wait", "--timeout", "1"], id="wait"),
    pytest.param(["queue", "since"], id="since"),
    pytest.param(["queue", "run"], id="run"),
)


@pytest.mark.parametrize("argv", QUEUE_GIT_COMMANDS)
def test_queue_command_refuses_outside_git(
    argv: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    workdir = tmp_path / "not-a-repo"
    workdir.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    env = {
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "XDG_STATE_HOME": str(home / ".local" / "state"),
        "PATH": os.environ.get("PATH", ""),
    }
    monkeypatch.chdir(workdir)

    assert run_cli(argv, env) == 1
    failed = capsys.readouterr().err
    assert failed.startswith("pitwall agents:"), failed
    assert "not a git repository" in failed, failed
    assert "Traceback" not in failed, failed


def test_doctor_clean_queue_exits_zero_after_normal_run(
    fixture: QueueCLIFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    fixture.store.add([task("reader", mode="read")])
    runner = DeliveryRunner(fixture.env, fixture.repo)
    result = run_queue(fixture.env, fixture.repo, runner=runner)
    assert result["tasks"]["T-001"]["state"] == "succeeded", result

    assert run_cli(["queue", "doctor"], fixture.env) == 0
    output = capsys.readouterr().out
    assert output.strip() == "note: a queue directory shared across machines is unsupported"
    assert "runner.lock" not in output


def test_doctor_reports_lock_left_by_dead_runner(
    fixture: QueueCLIFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    lock_path = fixture.store.directory / "runner.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)

    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    lock_path.write_text(f"{dead.pid}\n", encoding="utf-8")

    assert run_cli(["queue", "doctor"], fixture.env) == 1
    output = capsys.readouterr().out
    assert f"stale runner lock (pid {dead.pid} is gone): {lock_path}" in output

    # A non-empty lock whose live holder still holds the flock is not stale.
    lock_path.write_text(str(os.getpid()), encoding="utf-8")
    held = os.open(lock_path, os.O_RDWR)
    try:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert run_cli(["queue", "doctor"], fixture.env) == 0
        assert "stale runner lock" not in capsys.readouterr().out
    finally:
        fcntl.flock(held, fcntl.LOCK_UN)
        os.close(held)


def test_set_task_fields_and_rejects_unknown_key(
    fixture: QueueCLIFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    tasks_file = write_json(fixture.root / "tasks.json", [task("first")])
    assert run_cli(["queue", "add", "--file", str(tasks_file)], fixture.env) == 0
    capsys.readouterr()

    assert run_cli(["queue", "set", "T-001", "priority=5", "title=x"], fixture.env) == 0
    record = fixture.store.read()["tasks"][0]
    assert record["priority"] == 5
    assert record["title"] == "x"

    assert run_cli(["queue", "set", "T-001", "bogus=1"], fixture.env) == 1
    assert "bogus" in capsys.readouterr().err
    unchanged = fixture.store.read()["tasks"][0]
    assert unchanged["priority"] == 5
    assert unchanged["title"] == "x"
    assert "bogus" not in unchanged


def test_set_section_needs_exactly_one_file_exits_two(
    fixture: QueueCLIFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    gates_file = write_json(fixture.root / "gates.json", {"quick": [["true"]]})

    assert run_cli(["queue", "set", "gates"], fixture.env) == 2
    assert "exactly one JSON file" in capsys.readouterr().err

    assert (
        run_cli(
            ["queue", "set", "gates", str(gates_file), str(gates_file)],
            fixture.env,
        )
        == 2
    )
    assert "exactly one JSON file" in capsys.readouterr().err


def test_approve_moves_proposed_to_pending_and_cancel_marks_cancelled(
    fixture: QueueCLIFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    tasks_file = write_json(
        fixture.root / "tasks.json",
        [task("proposed", state="proposed"), task("cancel me")],
    )
    assert run_cli(["queue", "add", "--file", str(tasks_file)], fixture.env) == 0
    capsys.readouterr()

    assert run_cli(["queue", "approve", "T-001"], fixture.env) == 0
    assert "approved T-001" in capsys.readouterr().out

    assert run_cli(["queue", "cancel", "T-002"], fixture.env) == 0
    assert "cancelled T-002" in capsys.readouterr().out

    states = {record["id"]: record["state"] for record in fixture.store.read()["tasks"]}
    assert states == {"T-001": "pending", "T-002": "cancelled"}


def test_wait_returns_idle_for_empty_and_decision_for_parked(
    fixture: QueueCLIFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run_cli(["queue", "wait", "--timeout", "0.05"], fixture.env) == 0
    assert capsys.readouterr().out.strip() == "idle"

    fixture.store.add([task("needs a decision", state="parked")])
    assert run_cli(["queue", "wait", "--timeout", "0.05"], fixture.env) == 0
    assert capsys.readouterr().out.strip() == "decision"


def test_run_empty_queue_exits_zero(
    fixture: QueueCLIFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run_cli(["queue", "run"], fixture.env) == 0
    assert capsys.readouterr().out.strip() == "0 task(s); 0 failed; 0 parked; 0 held"


def test_run_exit_one_when_a_task_fails(
    fixture: QueueCLIFixture,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tasks_file = write_json(fixture.root / "tasks.json", [task("will fail")])
    assert run_cli(["queue", "add", "--file", str(tasks_file)], fixture.env) == 0
    capsys.readouterr()

    def failing_run(
        env: Any, repo_root: Path, *, runner: Any = None, max_concurrency: int | None = None
    ) -> dict[str, Any]:
        return {"tasks": {"T-001": {"id": "T-001", "state": "failed"}}}

    monkeypatch.setattr("pitwall.agents.queue_cli.run_queue", failing_run)
    assert run_cli(["queue", "run"], fixture.env) == 1
    assert capsys.readouterr().out.strip() == "1 task(s); 1 failed; 0 parked; 0 held"


def test_explain_reports_ready_base_red_and_concurrency(
    fixture: QueueCLIFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    tasks_file = write_json(fixture.root / "tasks.json", [task("ready")])
    assert run_cli(["queue", "add", "--file", str(tasks_file)], fixture.env) == 0
    capsys.readouterr()

    assert run_cli(["queue", "explain", "T-001"], fixture.env) == 0
    assert capsys.readouterr().out.strip() == "ready"

    health = BaseHealth(fixture.store.directory)
    health.mark("a" * 40, red=True)
    assert run_cli(["queue", "explain", "T-001"], fixture.env) == 0
    assert "base is red" in capsys.readouterr().out

    health.mark("a" * 40, red=False)
    fixture.store.set_config("concurrency", {"maxConcurrency": 1})
    fixture.store.add([task("occupying the slot", state="running")])
    assert run_cli(["queue", "explain", "T-001"], fixture.env) == 0
    assert "concurrency limit 1 reached" in capsys.readouterr().out


def test_show_table_lists_every_task(
    fixture: QueueCLIFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    tasks_file = write_json(
        fixture.root / "tasks.json", [task("first title"), task("second title")]
    )
    assert run_cli(["queue", "add", "--file", str(tasks_file)], fixture.env) == 0
    capsys.readouterr()

    assert run_cli(["queue", "show"], fixture.env) == 0
    lines = capsys.readouterr().out.splitlines()

    assert lines[0].startswith("ID\tSTATE\tPRIORITY\tMODE\tDEPS\tTITLE")
    assert len(lines) == 3
    assert any("T-001" in line and "first title" in line for line in lines[1:])
    assert any("T-002" in line and "second title" in line for line in lines[1:])


def park_at(fixture: QueueCLIFixture, task_id: str, reason: str, at: str, *, detail: str) -> None:
    def apply(state: dict[str, Any]) -> None:
        park(state, task_id, reason, detail=detail)
        for record in state["tasks"]:
            if record["id"] == task_id:
                record["parkedAt"] = at

    fixture.store.edit(apply)


def test_decide_lists_ranked_decisions_plain_and_json(
    fixture: QueueCLIFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    tasks_file = write_json(
        fixture.root / "tasks.json",
        [
            task("root"),
            task("dependent", dependsOn=["T-001"]),
            task("independent"),
        ],
    )
    assert run_cli(["queue", "add", "--file", str(tasks_file)], fixture.env) == 0
    capsys.readouterr()
    park_at(fixture, "T-001", "fix_rounds_exhausted", "2026-12-04T00:00:00Z", detail="gate red")
    park_at(fixture, "T-003", "route_down", "2026-12-05T00:00:00Z", detail="route gone")

    assert run_cli(["queue", "decide"], fixture.env) == 0
    lines = capsys.readouterr().out.splitlines()

    assert lines[0].startswith("1. T-001  fix_rounds_exhausted  unblocks 1  waiting ")
    assert any(line.startswith("2. T-003  route_down  unblocks 0  waiting ") for line in lines)
    assert any(line.strip().startswith("question: ") for line in lines)
    assert any(line.strip().startswith("evidence: ") for line in lines)
    assert any(line.strip().startswith("recommended: ") for line in lines)

    assert run_cli(["queue", "decide", "--json"], fixture.env) == 0
    payload = json.loads(capsys.readouterr().out)
    assert [entry["task_id"] for entry in payload] == ["T-001", "T-003"]
    assert [entry["unblocks"] for entry in payload] == [1, 0]
    assert set(payload[0]) == {
        "task_id",
        "reason",
        "unblocks",
        "age_seconds",
        "question",
        "evidence",
        "recommendation",
    }
    assert payload[0]["age_seconds"] >= 0


def test_decide_with_nothing_open_says_so(
    fixture: QueueCLIFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run_cli(["queue", "decide"], fixture.env) == 0
    assert capsys.readouterr().out.strip() == "no open decisions"


def test_answer_retry_requeues_parked_task_and_releases_dependents(
    fixture: QueueCLIFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    tasks_file = write_json(
        fixture.root / "tasks.json",
        [task("root"), task("dependent", dependsOn=["T-001"])],
    )
    assert run_cli(["queue", "add", "--file", str(tasks_file)], fixture.env) == 0
    capsys.readouterr()
    park_at(fixture, "T-001", "merge_conflict", "2026-12-05T00:00:00Z", detail="conflict")

    assert run_cli(["queue", "answer", "T-001", "retry"], fixture.env) == 0
    assert capsys.readouterr().out.strip() == "answered T-001"

    states = {record["id"]: record["state"] for record in fixture.store.read()["tasks"]}
    assert states == {"T-001": "pending", "T-002": "pending"}


def test_answer_unknown_choice_exits_one_with_message(
    fixture: QueueCLIFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    fixture.store.add([task("parked")])
    park_at(fixture, "T-001", "base_red", "2026-12-05T00:00:00Z", detail="base")

    assert run_cli(["queue", "answer", "T-001", "nonsense"], fixture.env) == 1
    error = capsys.readouterr().err
    assert "unknown answer 'nonsense'" in error
    assert "Traceback" not in error
    assert fixture.store.read()["tasks"][0]["state"] == "parked"


def test_answer_edit_brief_with_spaces_is_one_argument(
    fixture: QueueCLIFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    fixture.store.add([task("parked")])
    park_at(fixture, "T-001", "fix_rounds_exhausted", "2026-12-05T00:00:00Z", detail="red")

    assert (
        run_cli(
            ["queue", "answer", "T-001", "edit_brief:new text here and more"],
            fixture.env,
        )
        == 0
    )
    assert capsys.readouterr().out.strip() == "answered T-001"

    record = fixture.store.read()["tasks"][0]
    assert record["state"] == "pending"
    assert record["prompt"] == "new text here and more"
    assert "brief" not in record


def test_run_summary_reports_parked_and_held_and_exits_zero(
    fixture: QueueCLIFixture,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def snapshot(
        env: Any, repo_root: Path, *, runner: Any = None, max_concurrency: int | None = None
    ) -> dict[str, Any]:
        return {
            "tasks": {
                "T-001": {"id": "T-001", "state": "parked"},
                "T-002": {"id": "T-002", "state": "held"},
                "T-003": {"id": "T-003", "state": "pending"},
            }
        }

    monkeypatch.setattr("pitwall.agents.queue_cli.run_queue", snapshot)
    assert run_cli(["queue", "run"], fixture.env) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines == [
        "3 task(s); 0 failed; 1 parked; 1 held",
        "run 'pitwall agents queue decide' to see open decisions",
    ]


def test_explain_parked_and_held(
    fixture: QueueCLIFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    tasks_file = write_json(
        fixture.root / "tasks.json",
        [task("root"), task("child", dependsOn=["T-001"]), task("grandchild", dependsOn=["T-002"])],
    )
    assert run_cli(["queue", "add", "--file", str(tasks_file)], fixture.env) == 0
    capsys.readouterr()
    park_at(fixture, "T-001", "fix_rounds_exhausted", "2026-12-05T00:00:00Z", detail="gate red")

    assert run_cli(["queue", "explain", "T-001"], fixture.env) == 0
    assert (
        capsys.readouterr().out.strip() == "parked: fix_rounds_exhausted; answer with queue answer"
    )

    assert run_cli(["queue", "explain", "T-002"], fixture.env) == 0
    assert capsys.readouterr().out.strip() == "held by T-001 (parked)"


def test_doctor_ignores_unheld_lock_with_live_pid(
    fixture: QueueCLIFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    lock_path = fixture.store.directory / "runner.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path.write_text(f"{os.getpid()}\n", encoding="utf-8")

    assert run_cli(["queue", "doctor"], fixture.env) == 0
    output = capsys.readouterr().out
    assert "stale runner lock" not in output


def test_since_prints_text_and_json_and_marks(
    fixture: QueueCLIFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    fixture.store.add([task("landed", state="merged", finishedAt=utc_now())])

    assert run_cli(["queue", "since", "--mark"], fixture.env) == 0
    text = capsys.readouterr().out
    assert "merged (1)" in text
    assert "stuck (0)" in text
    assert "waiting on you (0)" in text
    assert "pushed: no" in text
    assert fixture.store.read()["lastSeenAt"]

    assert run_cli(["queue", "since", "--window", "24h", "--json"], fixture.env) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["window"] == "24h"
    assert [item["id"] for item in payload["merged"]] == ["T-001"]
    assert payload["pushed"] is False


def test_push_check_command_exits_zero_and_prints_verdict(
    fixture: QueueCLIFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run_cli(["queue", "push-check"], fixture.env) == 0
    output = capsys.readouterr().out
    assert any(word in output for word in ("NOTHING", "BLOCKED", "LARGE", "READY", "NOT YET"))
