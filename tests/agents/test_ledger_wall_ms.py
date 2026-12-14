"""Prove every in-repo ledger reader accepts finished rows carrying integer wall_ms."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import uuid
from pathlib import Path
from typing import Any

from pitwall.agents import channel, ledger_repair, result, session_usage, since, token_usage
from pitwall.agents.paths import ledger_path
from pitwall.agents.queue_store import QueueStore
from pitwall.agents.run_store import RunStore
from pitwall.agents.usage import rows as usage_rows
from tests.agents.shim_test_support import ShimSandbox

ROOT = Path(__file__).resolve().parents[2]


def _sample_finished_row(
    *,
    dispatch_id: str,
    outcome: str = "ok",
    exit_code: int = 0,
    wall_s: int = 2,
    wall_ms: int = 2345,
) -> dict[str, Any]:
    return {
        "ts": "2026-12-13T12:00:00",
        "shim": "codex",
        "model": "gpt-test",
        "event": "finished",
        "source": "shim",
        "schema_version": 4,
        "dispatch_id": dispatch_id,
        "workflow_id": None,
        "task_id": None,
        "attempt": 1,
        "workspace": "shared",
        "route": None,
        "profile": "cli-policy",
        "session": "claude:sess-wall-ms",
        "exit": exit_code,
        "wall_s": wall_s,
        "wall_ms": wall_ms,
        "outcome": outcome,
        "supervisor_timeout": False,
        "usage": {
            "inputTokens": 120,
            "outputTokens": 45,
            "cacheReadTokens": 10,
            "cacheWriteTokens": None,
            "reasoningTokens": None,
            "totalTokens": 165,
            "costUsd": 0.01,
            "complete": True,
            "source": "harness-json",
        },
    }


def _sample_result_doc(dispatch_id: str, exit_code: int = 0) -> dict[str, Any]:
    empty_sha = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
    return {
        "schemaVersion": 1,
        "dispatchId": dispatch_id,
        "workflowId": None,
        "taskId": None,
        "provider": "codex",
        "model": "gpt-test",
        "requestedModel": "gpt-test",
        "effort": None,
        "arguments": [],
        "providerVersion": None,
        "status": "succeeded" if exit_code == 0 else "failed",
        "outcome": "ok" if exit_code == 0 else "error",
        "createdAt": "2026-12-13T12:00:00.000Z",
        "startedAt": "2026-12-13T12:00:00.100Z",
        "finishedAt": "2026-12-13T12:00:02.345Z",
        "wallMs": 2245,
        "exitCode": exit_code,
        "signal": None,
        "timeout": {"seconds": 60, "expired": False},
        "sentinel": {"emitted": True, "exit": exit_code},
        "workspace": {"mode": "shared", "path": "/tmp", "baseSha": None, "finalSha": None},
        "output": {
            "stdout": {"bytes": 0, "sha256": empty_sha},
            "stderr": {"bytes": 0, "sha256": empty_sha},
        },
        "artifacts": {},
        "integration": {"status": "not_applied", "appliedAt": None, "target": None},
        "usage": None,
    }


def test_session_usage_and_token_usage_tolerate_wall_ms(tmp_path: Path) -> None:
    dispatch_id = str(uuid.uuid4())
    row = _sample_finished_row(dispatch_id=dispatch_id)
    ledger = tmp_path / "observations.jsonl"
    ledger.write_text(json.dumps(row) + "\n", encoding="utf-8")
    env = {"PITWALL_AGENTS_LEDGER": str(ledger)}

    loaded = session_usage.load_finished(env)
    assert len(loaded) == 1
    assert loaded[0]["wall_ms"] == 2345
    assert loaded[0]["wall_s"] == 2

    totals = session_usage.summarize(loaded)
    assert len(totals) == 1
    assert totals[0].dispatches == 1
    assert totals[0].with_usage == 1
    assert totals[0].usage is not None
    assert totals[0].usage.total_tokens == 165
    assert "claude:sess-wall-ms" in session_usage.render_text(totals)

    parsed_usage = token_usage.TokenUsage.from_public_dict({**row["usage"], "wall_ms": 2345})
    assert parsed_usage.total_tokens == 165


def test_usage_rows_from_dict_tolerates_extra_keys() -> None:
    parsed = usage_rows.Row.from_dict(
        {
            "plan": "claude",
            "account": "main",
            "routes": ["sonnet"],
            "label": "Claude",
            "tier": "pro",
            "windows": [{"name": "5h", "used_pct": 10, "resets_at": None}],
            "status": "ok",
            "detail": "",
            "observed_at": "2026-12-13T12:00:00Z",
            "wall_ms": 2345,
        }
    )
    assert parsed.plan == "claude"
    assert parsed.status == "ok"


def test_ledger_repair_publish_and_reconcile_preserve_wall_ms(tmp_path: Path) -> None:
    dispatch_id = str(uuid.uuid4())
    env = {
        "XDG_STATE_HOME": str(tmp_path / "state"),
        "PITWALL_AGENTS_LEDGER": str(tmp_path / "ledger" / "observations.jsonl"),
    }
    store = RunStore.create(env, dispatch_id)
    row = _sample_finished_row(dispatch_id=dispatch_id)
    store.write_json("result.json", _sample_result_doc(dispatch_id))
    store.write_json("ledger-1-finished.json", row)

    ledger_repair.reconcile(env, store.path)

    rows = [
        json.loads(line)
        for line in ledger_path(env).read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(rows) == 1
    assert rows[0]["wall_ms"] == 2345
    assert rows[0]["wall_s"] == 2

    # Direct publish with a second attempt also preserves wall_ms.
    second = {**row, "attempt": 2, "wall_ms": 3456}
    published = ledger_repair.publish(env, second)
    assert published["wall_ms"] == 3456
    rows = [
        json.loads(line)
        for line in ledger_path(env).read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert [r["wall_ms"] for r in rows] == [2345, 3456]


def test_parse_shim_receipt_tolerates_wall_ms() -> None:
    row = _sample_finished_row(dispatch_id=str(uuid.uuid4()), exit_code=0, wall_ms=1987)
    stdout = f"hello\nSHIM-RESULT {json.dumps(row, separators=(',', ':'))}\nSHIM-DONE exit=0\n"
    receipt = result.parse_shim_receipt(stdout)
    assert receipt["wall_ms"] == 1987
    assert receipt["wall_s"] == 2


def test_since_report_reads_finished_rows_with_wall_ms(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    (repo / "README.md").write_text("hi\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)

    dispatch_id = str(uuid.uuid4())
    ledger = tmp_path / "observations.jsonl"
    ledger.write_text(
        json.dumps(_sample_finished_row(dispatch_id=dispatch_id)) + "\n", encoding="utf-8"
    )
    env = {
        "XDG_STATE_HOME": str(tmp_path / "state"),
        "PITWALL_AGENTS_LEDGER": str(ledger),
    }

    store = QueueStore(env, repo)
    added = store.add(
        [
            {
                "title": "Test task",
                "brief": "check ledger wall_ms",
                "mode": "read",
                "state": "succeeded",
                "finishedAt": "2026-12-13T12:00:00.000Z",
                "attempts": [{"dispatchId": dispatch_id}],
            }
        ]
    )
    task_id = added[0]

    report = since.since_report(env, repo, window="24h", now="2026-12-13T12:05:00.000Z")
    assert report["cost"]["tasks"][task_id]["totalTokens"] == 165
    assert report["cost"]["total"]["totalTokens"] == 165


def test_distill_before_cleanup_and_tripwire_tolerate_wall_ms(
    tmp_path: Path, monkeypatch: Any
) -> None:
    dispatch_id = str(uuid.uuid4())
    ledger = tmp_path / "observations.jsonl"
    env = {
        "XDG_STATE_HOME": str(tmp_path / "state"),
        "PITWALL_AGENTS_LEDGER": str(ledger),
    }
    store = RunStore.create(env, dispatch_id)
    store.write_json(
        "run.json",
        {
            "schemaVersion": 1,
            "dispatchId": dispatch_id,
            "provider": "codex",
            "model": "gpt-test",
            "state": "succeeded",
        },
    )
    box = store.mailbox()
    box.write_ask(
        blocked_on="choice",
        question="Pick one?",
        options=[{"id": "a", "text": "A"}, {"id": "b", "text": "B"}],
        default="a",
        deadline_s=60,
    )
    box.write_answer("0001", choice="a", answered_by="operator")

    # Seed ledger with a finished row containing wall_ms (both ok and error rows).
    ok_row = _sample_finished_row(dispatch_id=dispatch_id, outcome="ok", exit_code=0, wall_ms=512)
    err_row = _sample_finished_row(
        dispatch_id=str(uuid.uuid4()), outcome="error", exit_code=7, wall_ms=890
    )
    ledger.write_text(json.dumps(ok_row) + "\n" + json.dumps(err_row) + "\n", encoding="utf-8")

    # channel.distill_before_cleanup appends a channel row cleanly next to wall_ms rows.
    assert channel.distill_before_cleanup(env, store.path) is True
    assert len(session_usage.load_finished(env)) == 2

    # Claude ledger-tripwire hook reads observations.jsonl with wall_ms cleanly.
    hook_path = ROOT / "plugins" / "claude" / "hooks" / "ledger-tripwire.py"
    spec = importlib.util.spec_from_file_location("ledger_tripwire", hook_path)
    assert spec is not None and spec.loader is not None
    tripwire = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tripwire)

    monkeypatch.setenv("PITWALL_AGENTS_LEDGER", str(ledger))
    seen, bad = tripwire.notable_shim_outcomes("2026-12-13T11:00:00")
    assert seen == 2
    assert len(bad) == 1
    assert bad[0]["wall_ms"] == 890


def test_real_dispatch_ledger_wall_ms_accepted_by_readers() -> None:
    sandbox = ShimSandbox()
    try:
        sandbox.install_harness("codex")
        completed = sandbox.run(
            "codex",
            [str(sandbox.prompt())],
            env=sandbox.environment(SHIM_RESULT="1", PITWALL_AGENTS_UNRESTRICTED="1"),
        )
        assert completed.returncode == 0, completed.stderr.decode(errors="replace")
        receipt = result.parse_shim_receipt(completed.stdout.decode("utf-8"))
        assert type(receipt["wall_ms"]) is int and receipt["wall_ms"] >= 0
        assert type(receipt["wall_s"]) is int and receipt["wall_s"] >= 0

        env = sandbox.environment()
        loaded = session_usage.load_finished(env)
        assert len(loaded) == 1
        assert loaded[0] == receipt
        totals = session_usage.summarize(loaded)
        assert len(totals) == 1
        assert totals[0].dispatches == 1
    finally:
        sandbox.cleanup()
