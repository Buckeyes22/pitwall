"""Ledger write failure cannot silently lose evidence or repeat dispatch."""

import json
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import pytest

from pitwall.agents import ledger_repair
from pitwall.agents.result import parse_shim_receipt
from tests.agents.shim_test_support import ShimSandbox


def test_unwritable_report_recovers_without_model_call():
    s = ShimSandbox()
    try:
        s.install_harness("codex")
        blocked = s.root / "blocked"
        blocked.write_text("x")
        env = s.environment(
            SHIM_RESULT="1", PITWALL_AGENTS_LEDGER=str(blocked / "log"), FAKE_STDOUT="answer"
        )
        out = s.run("codex", [str(s.prompt("private-prompt"))], env=env)
        assert out.returncode == 0
        assert b"ledger append deferred" in out.stderr and b"private-prompt" not in out.stderr
        receipt = parse_shim_receipt(out.stdout.decode())
        assert receipt["persistence"] == "deferred"
        (run,) = s.run_directories()
        assert (run / "result.json").exists()
        blocked.unlink()
        env = s.environment()
        with ThreadPoolExecutor(max_workers=3) as pool:
            list(pool.map(lambda _: ledger_repair.reconcile(env, run), range(4)))
        assert sorted(row["event"] for row in s.ledger_records()) == ["finished", "started"]
        assert len(s.run_directories()) == 1
    finally:
        s.cleanup()


@pytest.mark.parametrize("error", [PermissionError(), OSError(28, "disk full"), InterruptedError()])
def test_append_errors_preserve_pending_and_recover(tmp_path, error):
    env = {"XDG_STATE_HOME": str(tmp_path), "PITWALL_AGENTS_LEDGER": str(tmp_path / "ledger")}
    run = ledger_repair.state_root(env) / "runs" / "id"
    run.mkdir(parents=True)
    row = {"dispatch_id": "id", "attempt": 1, "event": "started"}
    with patch.object(ledger_repair, "_append", side_effect=error):
        assert ledger_repair.publish(env, row)["persistence"] == "deferred"
    path = tmp_path / "ledger"
    path.write_bytes(b'{"broken"')
    ledger_repair.reconcile(env, run)
    (run / "ledger-1-started.json").write_text(json.dumps(row))
    ledger_repair.reconcile(env, run)
    assert path.read_bytes().splitlines()[0] == b'{"broken"'
    assert [json.loads(x) for x in path.read_bytes().splitlines()[1:]] == [row]


def test_short_write_does_not_leave_torn_row(tmp_path):
    path = tmp_path / "ledger"
    path.write_bytes(b"{}\n")
    with patch.object(ledger_repair.os, "write", return_value=1), pytest.raises(OSError):
        ledger_repair._append(path, {}, repair=False)
    assert path.read_bytes() == b"{}\n"


def test_missing_authoritative_result_blocks_success(monkeypatch, capfd):
    from pitwall.agents.dispatch import dispatch_legacy
    from pitwall.agents.run_store import RunStore

    original = RunStore.write_json

    def write(store, name, value):
        if name == "result.json":
            raise OSError("disk full")
        original(store, name, value)

    s = ShimSandbox()
    try:
        monkeypatch.setattr(RunStore, "write_json", write)
        s.install_harness("codex")
        env = s.environment(SHIM_RESULT="1", FAKE_STDOUT="answer")
        assert dispatch_legacy("codex", [str(s.prompt())], environ=env) == 74
        receipt = parse_shim_receipt(capfd.readouterr().out)
        assert receipt["resultSaved"] is False and receipt["childExit"] == 0
        assert all(r["event"] != "finished" for r in s.ledger_records())
        with pytest.raises(FileNotFoundError):
            ledger_repair.reconcile(env, s.run_directories()[0])
    finally:
        s.cleanup()
