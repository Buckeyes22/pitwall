"""Tests for run retention classes, dry-run byte estimates, and raw-diagnostics pruning."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from pitwall.agents import cli, result, run_store, timing
from pitwall.agents.pids import process_identity


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _snapshot_tree(root: Path) -> list[tuple[str, str, int | None, int, str | None]]:
    """Capture every path under *root* with type, size, mtime_ns, and sha256."""
    entries: list[tuple[str, str, int | None, int, str | None]] = []
    if not root.exists():
        return entries
    for current in sorted([root, *root.rglob("*")], key=lambda p: str(p)):
        rel = current.relative_to(root).as_posix()
        stat = current.lstat()
        if current.is_symlink():
            entries.append((rel, "symlink", stat.st_size, stat.st_mtime_ns, None))
        elif current.is_dir():
            entries.append((rel, "dir", None, stat.st_mtime_ns, None))
        else:
            entries.append(
                (rel, "file", stat.st_size, stat.st_mtime_ns, _sha256(current.read_bytes()))
            )
    return entries


def _build_valid_result(
    dispatch_id: str,
    *,
    status: str = "succeeded",
    outcome: str = "ok",
    exit_code: int = 0,
    stdout_bytes: bytes = b"final answer\n",
    stderr_bytes: bytes = b"diag stderr\n",
    workflow_id: str | None = None,
    task_id: str | None = None,
    workspace_mode: str = "shared",
    workspace_path: str = "/tmp/repo",
) -> dict[str, Any]:
    return {
        "schemaVersion": 1,
        "dispatchId": dispatch_id,
        "workflowId": workflow_id,
        "taskId": task_id,
        "provider": "codex",
        "model": "gpt-5.4",
        "requestedModel": "gpt-5.4",
        "effort": None,
        "arguments": ["exec"],
        "providerVersion": "1.0.0",
        "status": status,
        "outcome": outcome,
        "createdAt": "2026-12-01T00:00:00.000Z",
        "startedAt": "2026-12-01T00:00:01.000Z",
        "finishedAt": "2026-12-01T00:00:02.000Z",
        "wallMs": 1000,
        "exitCode": exit_code,
        "signal": None,
        "timeout": {"seconds": None, "expired": False},
        "sentinel": {"emitted": True, "exit": exit_code},
        "workspace": {"mode": workspace_mode, "path": workspace_path},
        "output": {
            "stdout": {"bytes": len(stdout_bytes), "sha256": _sha256(stdout_bytes)},
            "stderr": {"bytes": len(stderr_bytes), "sha256": _sha256(stderr_bytes)},
        },
        "artifacts": {},
        "integration": {"status": "not_applied", "appliedAt": None, "target": None},
    }


def _build_valid_outcome(
    result_doc: dict[str, Any],
    *,
    stdout_bytes: bytes = b"final answer\n",
    response: str = "valid",
    identity: str = "match",
    control: str = "completed",
    persistence: str = "appended",
    expected: str = "answer",
    reported_model: str | None = "gpt-5.4",
    child_exit: int = 0,
    strict_identity: bool = False,
) -> dict[str, Any]:
    return {
        "schemaVersion": 2,
        "policyVersion": result.POLICY_VERSION,
        "dispatchId": result_doc["dispatchId"],
        "resultDigest": result.result_digest(result_doc),
        "answerDigest": _sha256(stdout_bytes),
        "reportedModel": reported_model,
        "childExit": child_exit,
        "strictIdentity": strict_identity,
        "response": response,
        "identity": identity,
        "control": control,
        "persistence": persistence,
        "expected": expected,
    }


def _age_run(run_dir: Path, age_seconds: float) -> None:
    stamp = time.time() - age_seconds
    for entry in [run_dir, *run_dir.rglob("*")]:
        os.utime(entry, (stamp, stamp))


def _create_accepted_run(
    state_root: Path,
    dispatch_id: str | None = None,
    *,
    age_seconds: float = 10 * 86400,
    stdout_bytes: bytes = b"final answer\n",
    stderr_bytes: bytes = b"verbose stderr diagnostics\n",
    harness_bytes: bytes = b'{"type":"log","msg":"trace"}\n',
    rotated_attempts: list[int] | None = None,
    workflow_id: str | None = None,
    task_id: str | None = None,
) -> Path:
    did = dispatch_id or str(uuid.uuid4())
    store = run_store.RunStore(state_root, did)
    store.path.mkdir(parents=True, exist_ok=True)
    store.write_json(
        "run.json",
        {
            "schemaVersion": 1,
            "dispatchId": did,
            "state": "succeeded",
            "provider": "codex",
            "model": "gpt-5.4",
            "transitions": [{"state": "succeeded", "timestamp": "2026-12-01T00:00:02.000Z"}],
        },
    )
    store.record_request("-", b"prompt text\n", retain_prompt=False)
    store.write_bytes("stdout.log", stdout_bytes)
    store.write_bytes("stderr.log", stderr_bytes)
    store.write_bytes("harness-output.jsonl", harness_bytes)
    for attempt in rotated_attempts or []:
        store.write_bytes(f"stdout.attempt{attempt}.log", f"attempt {attempt} stdout\n".encode())
        store.write_bytes(f"stderr.attempt{attempt}.log", f"attempt {attempt} stderr\n".encode())

    result_doc = _build_valid_result(
        did,
        stdout_bytes=stdout_bytes,
        stderr_bytes=stderr_bytes,
        workflow_id=workflow_id,
        task_id=task_id,
    )
    store.write_json("result.json", result_doc)
    outcome_doc = _build_valid_outcome(result_doc, stdout_bytes=stdout_bytes)
    store.write_json(result.EVIDENCE_FILE, outcome_doc)
    store.write_json("completion.json", result.completion(store.path, 0))
    store.write_json("cleanup.json", {"schemaVersion": 1, "dispatchId": did, "cleaned": True})
    timing_doc = timing.build_record(
        clock=timing.PhaseClock(),
        dispatch_id=did,
        wall_started_at=datetime(2026, 12, 1, 0, 0, 1, tzinfo=UTC),
        wall_finished_at=datetime(2026, 12, 1, 0, 0, 2, tzinfo=UTC),
        end_to_end_ms=1000,
        correlation={"workflowId": workflow_id, "taskId": task_id},
        resources={
            "cpuUserMs": 10,
            "cpuSystemMs": 5,
            "childCpuUserMs": 100,
            "childCpuSystemMs": 20,
            "peakRssKiB": 8192,
            "childPeakRssKiB": 16384,
        },
        run_dir_bytes=1024,
        artifact_bytes={"stdout.log": len(stdout_bytes)},
    )
    timing.write_timing(store.path, timing_doc)
    _age_run(store.path, age_seconds)
    return store.path


def _create_verified_workflow_run(
    state_root: Path, *, age_seconds: float = 10 * 86400
) -> tuple[Path, str]:
    workflow_id = "wf-" + uuid.uuid4().hex[:8]
    task_id = "t1"
    stdout_bytes = b"verified workflow answer\n"
    stderr_bytes = b"workflow stderr trace\n"
    harness_bytes = b'{"event":"step"}\n'
    run_dir = _create_accepted_run(
        state_root,
        age_seconds=age_seconds,
        stdout_bytes=stdout_bytes,
        stderr_bytes=stderr_bytes,
        harness_bytes=harness_bytes,
        rotated_attempts=[1],
        workflow_id=workflow_id,
        task_id=task_id,
    )
    result_doc = json.loads((run_dir / "result.json").read_text(encoding="utf-8"))
    facts = json.loads((run_dir / result.EVIDENCE_FILE).read_text(encoding="utf-8"))
    wf_dir = state_root / "workflows" / workflow_id
    wf_dir.mkdir(parents=True, exist_ok=True)
    wf_state = {
        "workflowId": workflow_id,
        "tasks": {
            task_id: {
                "state": "verified",
                "attempts": [{"dispatchId": run_dir.name}],
                "acceptance": {
                    "dispatchId": run_dir.name,
                    "result": result.result_digest(result_doc),
                    "policy": result.POLICY_VERSION,
                    "evidence": hashlib.sha256(
                        json.dumps(
                            facts, sort_keys=True, separators=(",", ":"), ensure_ascii=False
                        ).encode()
                    ).hexdigest(),
                    "outputs": {
                        "stdout.log": _sha256(stdout_bytes),
                        "stderr.log": _sha256(stderr_bytes),
                    },
                    "decision": "verified",
                },
            }
        },
    }
    (wf_dir / "state.json").write_text(json.dumps(wf_state), encoding="utf-8")
    _age_run(run_dir, age_seconds)
    return run_dir, workflow_id


def _create_recovery_suite(state_root: Path, tmp_path: Path) -> dict[str, Path]:
    """Create one run for every recovery reason category, all aged 10 days."""
    age = 10 * 86400
    runs: dict[str, Path] = {}

    # 1. active (live standalone supervisor)
    active_id = str(uuid.uuid4())
    active_dir = state_root / "runs" / active_id
    active_dir.mkdir(parents=True)
    (active_dir / "run.json").write_text(
        json.dumps(
            {
                "schemaVersion": 1,
                "dispatchId": active_id,
                "state": "running",
                "supervisor": {
                    "pid": os.getpid(),
                    "pidStartIdentity": process_identity(os.getpid()),
                },
            }
        ),
        encoding="utf-8",
    )
    (active_dir / "stderr.log").write_bytes(b"live stderr\n")
    (active_dir / "harness-output.jsonl").write_bytes(b'{"live":true}\n')
    _age_run(active_dir, age)
    runs["active"] = active_dir

    # 2. paused
    paused_id = str(uuid.uuid4())
    paused_dir = state_root / "runs" / paused_id
    paused_dir.mkdir(parents=True)
    (paused_dir / "run.json").write_text(
        json.dumps({"schemaVersion": 1, "dispatchId": paused_id, "state": "paused"}),
        encoding="utf-8",
    )
    (paused_dir / "stderr.log").write_bytes(b"paused stderr\n")
    (paused_dir / "harness-output.jsonl").write_bytes(b'{"paused":true}\n')
    _age_run(paused_dir, age)
    runs["paused"] = paused_dir

    # 3. pending-ledger (even if otherwise accepted!)
    pending_dir = _create_accepted_run(state_root, age_seconds=age)
    (pending_dir / "ledger-1-finished.json").write_text(
        json.dumps({"dispatch_id": pending_dir.name, "attempt": 1, "event": "finished"}),
        encoding="utf-8",
    )
    _age_run(pending_dir, age)
    runs["pending-ledger"] = pending_dir

    # 4. abandoned-retained (unconfirmed harness termination)
    abandoned_id = str(uuid.uuid4())
    abandoned_dir = state_root / "runs" / abandoned_id
    abandoned_dir.mkdir(parents=True)
    (abandoned_dir / "run.json").write_text(
        json.dumps(
            {
                "schemaVersion": 1,
                "dispatchId": abandoned_id,
                "state": "failed",
                "harnessProcess": {"pgid": 99999, "pidStartIdentity": "linux:1"},
            }
        ),
        encoding="utf-8",
    )
    (abandoned_dir / "abandoned.json").write_text(
        json.dumps({"schemaVersion": 1, "harnessTerminated": False}),
        encoding="utf-8",
    )
    (abandoned_dir / "stderr.log").write_bytes(b"abandoned stderr\n")
    _age_run(abandoned_dir, age)
    runs["abandoned-retained"] = abandoned_dir

    # 5. retained-workspace
    retained_ws = tmp_path / "worktrees" / "ws-1"
    retained_ws.mkdir(parents=True)
    ws_dir = _create_accepted_run(state_root, age_seconds=age)
    (ws_dir / "workspace.json").write_text(
        json.dumps({"mode": "isolated", "path": str(retained_ws)}),
        encoding="utf-8",
    )
    _age_run(ws_dir, age)
    runs["retained-workspace"] = ws_dir

    # 6. failed
    failed_id = str(uuid.uuid4())
    failed_dir = state_root / "runs" / failed_id
    failed_dir.mkdir(parents=True)
    (failed_dir / "run.json").write_text(
        json.dumps({"schemaVersion": 1, "dispatchId": failed_id, "state": "failed"}),
        encoding="utf-8",
    )
    failed_result = _build_valid_result(failed_id, status="failed", outcome="error", exit_code=1)
    (failed_dir / "result.json").write_text(json.dumps(failed_result), encoding="utf-8")
    (failed_dir / "stderr.log").write_bytes(b"failed stderr\n")
    (failed_dir / "harness-output.jsonl").write_bytes(b'{"error":"boom"}\n')
    _age_run(failed_dir, age)
    runs["failed"] = failed_dir

    # 7. disputed (strictIdentity mismatch -> identity-unconfirmed)
    disputed_id = str(uuid.uuid4())
    disputed_dir = state_root / "runs" / disputed_id
    disputed_dir.mkdir(parents=True)
    (disputed_dir / "run.json").write_text(
        json.dumps({"schemaVersion": 1, "dispatchId": disputed_id, "state": "succeeded"}),
        encoding="utf-8",
    )
    (disputed_dir / "stdout.log").write_bytes(b"disputed answer\n")
    (disputed_dir / "stderr.log").write_bytes(b"disputed stderr\n")
    disputed_result = _build_valid_result(disputed_id, stdout_bytes=b"disputed answer\n")
    (disputed_dir / "result.json").write_text(json.dumps(disputed_result), encoding="utf-8")
    (disputed_dir / result.EVIDENCE_FILE).write_text(
        json.dumps(
            _build_valid_outcome(
                disputed_result,
                stdout_bytes=b"disputed answer\n",
                identity="mismatch",
                reported_model="other-model",
                strict_identity=True,
            )
        ),
        encoding="utf-8",
    )
    (disputed_dir / "completion.json").write_text(
        json.dumps(result.completion(disputed_dir, 0)), encoding="utf-8"
    )
    _age_run(disputed_dir, age)
    runs["disputed"] = disputed_dir

    # 8. unconfirmed (missing outcome.json / completion.json -> awaiting-review/recorded)
    unconfirmed_id = str(uuid.uuid4())
    unconfirmed_dir = state_root / "runs" / unconfirmed_id
    unconfirmed_dir.mkdir(parents=True)
    (unconfirmed_dir / "run.json").write_text(
        json.dumps({"schemaVersion": 1, "dispatchId": unconfirmed_id, "state": "succeeded"}),
        encoding="utf-8",
    )
    (unconfirmed_dir / "stdout.log").write_bytes(b"unconfirmed answer\n")
    (unconfirmed_dir / "stderr.log").write_bytes(b"unconfirmed stderr\n")
    unconfirmed_result = _build_valid_result(unconfirmed_id, stdout_bytes=b"unconfirmed answer\n")
    (unconfirmed_dir / "result.json").write_text(json.dumps(unconfirmed_result), encoding="utf-8")
    _age_run(unconfirmed_dir, age)
    runs["unconfirmed"] = unconfirmed_dir

    return runs


def test_dry_run_makes_no_mutations_and_estimates_exact_bytes_for_both_modes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    state_root = tmp_path / "state"
    monkeypatch.setenv("PITWALL_AGENTS_STATE_HOME", str(state_root))
    monkeypatch.setenv("PITWALL_AGENTS_LEDGER", str(tmp_path / "ledger.jsonl"))

    accepted_old = _create_accepted_run(
        state_root,
        age_seconds=10 * 86400,
        stdout_bytes=b"accepted output\n",
        stderr_bytes=b"diagnostic stderr payload\n",
        harness_bytes=b'{"line":1}\n{"line":2}\n',
        rotated_attempts=[1, 2],
    )
    accepted_recent = _create_accepted_run(
        state_root,
        age_seconds=3600,
        stdout_bytes=b"recent output\n",
        stderr_bytes=b"recent stderr\n",
    )
    recovery = _create_recovery_suite(state_root, tmp_path)

    # Also add a managed launch sidecar with staged prompt to verify --dry-run does NOT scrub it.
    launch_dir = state_root / "launches" / accepted_old.name
    launch_dir.mkdir(parents=True)
    (launch_dir / "request.json").write_text(
        json.dumps({"dispatchId": accepted_old.name, "retainPrompt": False}),
        encoding="utf-8",
    )
    (launch_dir / "prompt.md").write_text("staged prompt", encoding="utf-8")
    (launch_dir / "launcher.json").write_text(json.dumps({"pid": -1}), encoding="utf-8")

    # Also add an unreconciled abandoned run with a dead supervisor pid to verify --dry-run does not reconcile.
    unreconciled_id = str(uuid.uuid4())
    unreconciled_dir = state_root / "runs" / unreconciled_id
    unreconciled_dir.mkdir(parents=True)
    (unreconciled_dir / "run.json").write_text(
        json.dumps(
            {
                "schemaVersion": 1,
                "dispatchId": unreconciled_id,
                "state": "running",
                "supervisor": {"pid": 999999, "pidStartIdentity": "exited"},
            }
        ),
        encoding="utf-8",
    )
    (unreconciled_dir / "stderr.log").write_bytes(b"unreconciled stderr\n")
    _age_run(unreconciled_dir, 10 * 86400)

    before_tree = _snapshot_tree(state_root)

    # 1. Dry-run for --class raw-diagnostics (JSON + text)
    assert (
        cli.main(
            [
                "runs",
                "cleanup",
                "--class",
                "raw-diagnostics",
                "--older-than",
                "7",
                "--dry-run",
                "--json",
            ]
        )
        == 0
    )
    dry_raw_json = json.loads(capsys.readouterr().out)
    assert _snapshot_tree(state_root) == before_tree
    assert not (tmp_path / "ledger.jsonl").exists()

    assert dry_raw_json["dryRun"] is True
    assert dry_raw_json["retentionClass"] == "raw-diagnostics"
    assert dry_raw_json["remove"]["runIds"] == [accepted_old.name]
    expected_diag_bytes = sum(
        (accepted_old / name).stat().st_size
        for name in (
            "harness-output.jsonl",
            "stderr.log",
            "stdout.attempt1.log",
            "stderr.attempt1.log",
            "stdout.attempt2.log",
            "stderr.attempt2.log",
        )
    )
    assert dry_raw_json["remove"]["totalBytes"] == expected_diag_bytes
    assert dry_raw_json["remove"]["bytesByClass"] == {
        "recovery": 0,
        "accepted": 0,
        "raw-diagnostic": expected_diag_bytes,
    }
    retained_by_id = {row["dispatchId"]: row for row in dry_raw_json["retained"]["runs"]}
    assert retained_by_id[accepted_recent.name]["reason"] == "within-age-threshold"
    assert retained_by_id[recovery["active"].name]["reason"] == "active"
    assert retained_by_id[recovery["paused"].name]["reason"] == "paused"
    assert retained_by_id[recovery["pending-ledger"].name]["reason"] == "pending-ledger"
    assert retained_by_id[recovery["abandoned-retained"].name]["reason"] == "abandoned-retained"
    assert retained_by_id[recovery["retained-workspace"].name]["reason"] == "retained-workspace"
    assert retained_by_id[recovery["failed"].name]["reason"] == "failed"
    assert retained_by_id[recovery["disputed"].name]["reason"] == "disputed"
    assert retained_by_id[recovery["unconfirmed"].name]["reason"] == "unconfirmed"
    assert retained_by_id[unreconciled_id]["reason"] == "active"

    # Text dry-run also performs zero mutations.
    assert (
        cli.main(
            ["runs", "cleanup", "--class", "raw-diagnostics", "--older-than", "7", "--dry-run"]
        )
        == 0
    )
    dry_raw_text = capsys.readouterr().out
    assert _snapshot_tree(state_root) == before_tree
    assert accepted_old.name in dry_raw_text
    assert str(expected_diag_bytes) in dry_raw_text
    assert "paused" in dry_raw_text

    # 2. Whole-run dry-run without --class, then execute the real whole-run cleanup?
    # First run real raw-diagnostics prune and verify removed bytes == dry-run estimate!
    before_files = {p.name: p.stat().st_size for p in accepted_old.iterdir() if p.is_file()}
    assert (
        cli.main(["runs", "cleanup", "--class", "raw-diagnostics", "--older-than", "7", "--json"])
        == 0
    )
    real_raw_json = json.loads(capsys.readouterr().out)
    assert real_raw_json["dryRun"] is False
    assert real_raw_json["remove"]["runIds"] == dry_raw_json["remove"]["runIds"]
    assert real_raw_json["remove"]["totalBytes"] == dry_raw_json["remove"]["totalBytes"]
    assert real_raw_json["remove"]["bytesByClass"] == dry_raw_json["remove"]["bytesByClass"]
    actually_removed_bytes = sum(
        size for name, size in before_files.items() if not (accepted_old / name).exists()
    )
    assert actually_removed_bytes == dry_raw_json["remove"]["totalBytes"]

    # 3. Whole-run --dry-run vs real whole-run cleanup on accepted_old + recovery suite
    before_whole_tree = _snapshot_tree(state_root)
    assert cli.main(["runs", "cleanup", "--older-than", "7", "--dry-run", "--json"]) == 0
    dry_whole_json = json.loads(capsys.readouterr().out)
    assert _snapshot_tree(state_root) == before_whole_tree
    assert dry_whole_json["retentionClass"] is None
    assert accepted_old.name in dry_whole_json["remove"]["runIds"]
    assert (
        sum(dry_whole_json["remove"]["bytesByClass"].values())
        == dry_whole_json["remove"]["totalBytes"]
    )

    pre_run_bytes = sum(
        sum(f.stat().st_size for f in (state_root / "runs" / rid).rglob("*") if f.is_file())
        for rid in dry_whole_json["remove"]["runIds"]
    )
    assert pre_run_bytes == dry_whole_json["remove"]["totalBytes"]

    assert cli.main(["runs", "cleanup", "--older-than", "7"]) == 0
    whole_stdout = capsys.readouterr().out.splitlines()
    assert set(whole_stdout) == set(dry_whole_json["remove"]["runIds"])
    for rid in dry_whole_json["remove"]["runIds"]:
        assert not (state_root / "runs" / rid).exists()
    # Active, paused, pending-ledger, abandoned-retained, and retained-workspace stay intact.
    for key in ("active", "paused", "pending-ledger", "abandoned-retained", "retained-workspace"):
        assert recovery[key].is_dir()


def test_raw_diagnostics_prune_preserves_acceptance_and_records_sha256(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    state_root = tmp_path / "state"
    monkeypatch.setenv("PITWALL_AGENTS_STATE_HOME", str(state_root))

    stdout_bytes = b"the authoritative answer\n"
    stderr_bytes = b"debug line 1\ndebug line 2\n"
    harness_bytes = b'{"msg":"one"}\n{"msg":"two"}\n'
    run_dir = _create_accepted_run(
        state_root,
        age_seconds=14 * 86400,
        stdout_bytes=stdout_bytes,
        stderr_bytes=stderr_bytes,
        harness_bytes=harness_bytes,
        rotated_attempts=[1],
    )
    expected_hashes = {
        "harness-output.jsonl": (len(harness_bytes), _sha256(harness_bytes)),
        "stderr.log": (len(stderr_bytes), _sha256(stderr_bytes)),
        "stdout.attempt1.log": (
            (run_dir / "stdout.attempt1.log").stat().st_size,
            _sha256((run_dir / "stdout.attempt1.log").read_bytes()),
        ),
        "stderr.attempt1.log": (
            (run_dir / "stderr.attempt1.log").stat().st_size,
            _sha256((run_dir / "stderr.attempt1.log").read_bytes()),
        ),
    }
    before_mtime_ns = run_dir.stat().st_mtime_ns

    assert cli.main(["runs", "cleanup", "--class", "raw-diagnostics", "--older-than", "7"]) == 0
    assert capsys.readouterr().out.strip() == run_dir.name

    # Accepted files preserved.
    for kept in (
        "stdout.log",
        "result.json",
        "timing.json",
        "run.json",
        "request.json",
        "outcome.json",
        "completion.json",
        "cleanup.json",
        "retention.json",
    ):
        assert (run_dir / kept).is_file(), kept
    # Raw-diagnostic files removed.
    for gone in expected_hashes:
        assert not (run_dir / gone).exists(), gone

    # Digest in result.json and outcome.json still matches stdout.log, and decision stays usable.
    result_doc = json.loads((run_dir / "result.json").read_text(encoding="utf-8"))
    actual_stdout = (run_dir / "stdout.log").read_bytes()
    assert result_doc["output"]["stdout"]["sha256"] == _sha256(actual_stdout)
    assert result.inspect_decision(run_dir) == "usable"

    # retention.json has exact names, bytes, and streamed sha256.
    retention = json.loads((run_dir / "retention.json").read_text(encoding="utf-8"))
    assert retention["schemaVersion"] == 1
    assert retention["dispatchId"] == run_dir.name
    assert retention["retentionClass"] == "raw-diagnostics"
    assert retention["decision"] == "usable"
    recorded = {
        entry["name"]: (entry["bytes"], entry["sha256"]) for entry in retention["prunedFiles"]
    }
    assert recorded == expected_hashes
    assert retention["totalBytes"] == sum(size for size, _ in expected_hashes.values())
    assert run_dir.stat().st_mtime_ns == before_mtime_ns

    # Second run is idempotent and leaves retention.json unchanged.
    retention_before = (run_dir / "retention.json").read_bytes()
    assert (
        cli.main(
            [
                "runs",
                "cleanup",
                "--class",
                "raw-diagnostics",
                "--older-than",
                "7",
                "--dry-run",
                "--json",
            ]
        )
        == 0
    )
    dry_again = json.loads(capsys.readouterr().out)
    assert dry_again["remove"]["runIds"] == []
    assert dry_again["retained"]["runs"][0]["reason"] == "already-pruned"

    assert cli.main(["runs", "cleanup", "--class", "raw-diagnostics", "--older-than", "7"]) == 0
    assert capsys.readouterr().out == ""
    assert (run_dir / "retention.json").read_bytes() == retention_before


def test_recovery_runs_untouched_by_raw_diagnostics_dry_run_and_prune(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    state_root = tmp_path / "state"
    monkeypatch.setenv("PITWALL_AGENTS_STATE_HOME", str(state_root))

    recovery = _create_recovery_suite(state_root, tmp_path)
    before = _snapshot_tree(state_root)

    # Mode 1: --class raw-diagnostics --dry-run --all
    assert (
        cli.main(["runs", "cleanup", "--class", "raw-diagnostics", "--all", "--dry-run", "--json"])
        == 0
    )
    dry_report = json.loads(capsys.readouterr().out)
    assert dry_report["remove"]["runIds"] == []
    assert dry_report["remove"]["totalBytes"] == 0
    assert set(dry_report["retained"]["runIds"]) == {p.name for p in recovery.values()}
    assert _snapshot_tree(state_root) == before

    # Mode 2: --class raw-diagnostics --all (real prune)
    assert cli.main(["runs", "cleanup", "--class", "raw-diagnostics", "--all", "--json"]) == 0
    prune_report = json.loads(capsys.readouterr().out)
    assert prune_report["remove"]["runIds"] == []
    assert prune_report["remove"]["totalBytes"] == 0
    assert _snapshot_tree(state_root) == before


def test_enospc_writing_retention_json_removes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    state_root = tmp_path / "state"
    monkeypatch.setenv("PITWALL_AGENTS_STATE_HOME", str(state_root))

    run_dir = _create_accepted_run(state_root, age_seconds=10 * 86400, rotated_attempts=[1])
    before_run = _snapshot_tree(run_dir)

    real_atomic_write_json = run_store.atomic_write_json

    def fail_enospc(path: Path, value: Any) -> None:
        if path.name == "retention.json":
            raise OSError(errno.ENOSPC, "No space left on device")
        real_atomic_write_json(path, value)

    monkeypatch.setattr(run_store, "atomic_write_json", fail_enospc)

    assert cli.main(["runs", "cleanup", "--class", "raw-diagnostics", "--all"]) == 1
    err = capsys.readouterr().err
    assert "No space left on device" in err
    assert not (run_dir / "retention.json").exists()
    assert _snapshot_tree(run_dir) == before_run

    # Also simulate ENOSPC inside atomic_write_bytes via os.fdopen write failure.
    monkeypatch.undo()
    monkeypatch.setenv("PITWALL_AGENTS_STATE_HOME", str(state_root))
    real_fdopen = run_store.os.fdopen

    def fail_fd_write(fd: int, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        handle = real_fdopen(fd, mode, *args, **kwargs)
        if "w" in mode:

            class _FullDiskWriter:
                def __init__(self, inner: Any) -> None:
                    self._inner = inner

                def __enter__(self) -> _FullDiskWriter:
                    self._inner.__enter__()
                    return self

                def __exit__(self, *exc: Any) -> Any:
                    return self._inner.__exit__(*exc)

                def write(self, _data: bytes) -> int:
                    raise OSError(errno.ENOSPC, "No space left on device")

                def __getattr__(self, name: str) -> Any:
                    return getattr(self._inner, name)

            return _FullDiskWriter(handle)
        return handle

    monkeypatch.setattr(run_store.os, "fdopen", fail_fd_write)
    with pytest.raises(OSError, match="No space left on device"):
        run_store.cleanup_runs(
            os.environ, older_than_seconds=None, remove_all=True, retention_class="raw-diagnostics"
        )
    assert not (run_dir / "retention.json").exists()
    assert _snapshot_tree(run_dir) == before_run


def test_interrupted_deletion_completes_on_rerun_without_losing_retention_records(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    state_root = tmp_path / "state"
    monkeypatch.setenv("PITWALL_AGENTS_STATE_HOME", str(state_root))

    run_dir, _wf_id = _create_verified_workflow_run(state_root, age_seconds=10 * 86400)
    expected_records = {
        name: ((run_dir / name).stat().st_size, _sha256((run_dir / name).read_bytes()))
        for name in (
            "harness-output.jsonl",
            "stderr.attempt1.log",
            "stderr.log",
            "stdout.attempt1.log",
        )
    }

    real_unlink = Path.unlink
    unlink_count = 0

    def fail_mid_deletion(self: Path, missing_ok: bool = False) -> None:
        nonlocal unlink_count
        if self.parent == run_dir and not self.name.startswith("."):
            unlink_count += 1
            if unlink_count == 3:
                raise OSError(errno.EIO, "simulated interruption mid-deletion")
        real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", fail_mid_deletion)
    with pytest.raises(OSError, match="interruption mid-deletion"):
        run_store.cleanup_runs(
            os.environ, older_than_seconds=None, remove_all=True, retention_class="raw-diagnostics"
        )

    # Two files deleted, two still on disk, retention.json already written with all 4.
    remaining = [name for name in expected_records if (run_dir / name).exists()]
    assert len(remaining) == 2
    assert (run_dir / "retention.json").is_file()

    monkeypatch.undo()
    monkeypatch.setenv("PITWALL_AGENTS_STATE_HOME", str(state_root))

    # Dry-run before rerun matches the exact remaining bytes.
    assert (
        cli.main(["runs", "cleanup", "--class", "raw-diagnostics", "--all", "--dry-run", "--json"])
        == 0
    )
    dry_resume = json.loads(capsys.readouterr().out)
    assert dry_resume["remove"]["runIds"] == [run_dir.name]
    assert dry_resume["remove"]["totalBytes"] == sum(
        expected_records[name][0] for name in remaining
    )

    # Rerun finishes removing remaining diagnostics and keeps all 4 records in retention.json.
    assert cli.main(["runs", "cleanup", "--class", "raw-diagnostics", "--all", "--json"]) == 0
    resumed = json.loads(capsys.readouterr().out)
    assert resumed["remove"]["runIds"] == [run_dir.name]
    assert resumed["remove"]["totalBytes"] == dry_resume["remove"]["totalBytes"]
    for name in expected_records:
        assert not (run_dir / name).exists()
    for kept in ("stdout.log", "result.json", "timing.json", "retention.json"):
        assert (run_dir / kept).is_file()

    retention = json.loads((run_dir / "retention.json").read_text(encoding="utf-8"))
    recorded = {
        entry["name"]: (entry["bytes"], entry["sha256"]) for entry in retention["prunedFiles"]
    }
    assert recorded == expected_records
    assert retention["totalBytes"] == sum(size for size, _ in expected_records.values())


def test_additional_recovery_categories_are_preserved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    state_root = tmp_path / "state"
    monkeypatch.setenv("PITWALL_AGENTS_STATE_HOME", str(state_root))
    age = 10 * 86400

    # 1. Stopped run via control="stopped"
    stopped_dir = _create_accepted_run(state_root, age_seconds=age)
    outcome_doc = json.loads((stopped_dir / result.EVIDENCE_FILE).read_text(encoding="utf-8"))
    outcome_doc["control"] = "stopped"
    (stopped_dir / result.EVIDENCE_FILE).write_text(json.dumps(outcome_doc), encoding="utf-8")
    _age_run(stopped_dir, age)

    # 2. Uncertain stop (project-stop.json without cleanupConfirmed)
    uncertain_dir = _create_accepted_run(state_root, age_seconds=age)
    (uncertain_dir / "project-stop.json").write_text(
        json.dumps({"requested": True}), encoding="utf-8"
    )
    _age_run(uncertain_dir, age)

    # 3. Legacy recorded-only v1 run without outcome.json
    recorded_id = str(uuid.uuid4())
    recorded_dir = state_root / "runs" / recorded_id
    recorded_dir.mkdir(parents=True)
    (recorded_dir / "run.json").write_text(
        json.dumps({"schemaVersion": 1, "dispatchId": recorded_id, "state": "succeeded"}),
        encoding="utf-8",
    )
    (recorded_dir / "result.json").write_text(
        json.dumps({"dispatchId": recorded_id, "status": "succeeded"}),
        encoding="utf-8",
    )
    (recorded_dir / "stderr.log").write_bytes(b"recorded stderr\n")
    _age_run(recorded_dir, age)

    # 4. Corrupt/unknown run.json
    unknown_id = str(uuid.uuid4())
    unknown_dir = state_root / "runs" / unknown_id
    unknown_dir.mkdir(parents=True)
    (unknown_dir / "run.json").write_text("{corrupt", encoding="utf-8")
    (unknown_dir / "stderr.log").write_bytes(b"unknown stderr\n")
    _age_run(unknown_dir, age)

    assert run_store.classify_run_retention(os.environ, stopped_dir).reason == "stopped"
    assert (
        run_store.classify_run_retention(os.environ, uncertain_dir).reason == "abandoned-retained"
    )
    assert run_store.classify_run_retention(os.environ, recorded_dir).reason == "unconfirmed"
    assert run_store.classify_run_retention(os.environ, unknown_dir).reason == "unknown"

    before = _snapshot_tree(state_root)
    assert (
        cli.main(["runs", "cleanup", "--class", "raw-diagnostics", "--all", "--dry-run", "--json"])
        == 0
    )
    dry = json.loads(capsys.readouterr().out)
    assert dry["remove"]["runIds"] == []
    assert cli.main(["runs", "cleanup", "--class", "raw-diagnostics", "--all"]) == 0
    assert capsys.readouterr().out == ""
    assert _snapshot_tree(state_root) == before


def test_cleanup_cli_flags_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("PITWALL_AGENTS_STATE_HOME", str(tmp_path / "state"))
    assert cli.main(["runs", "cleanup", "--class", "raw-diagnostics", "--dry-run"]) == 2
    assert "requires --older-than DAYS or --all" in capsys.readouterr().err
    with pytest.raises(ValueError, match="unsupported retention class"):
        run_store.cleanup_runs(
            os.environ, older_than_seconds=None, remove_all=True, retention_class="bogus"
        )


def test_dry_run_and_real_cleanup_parity_for_abandoned_and_terminal_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pitwall.agents import pids, process

    state_root = tmp_path / "state"
    monkeypatch.setenv("PITWALL_AGENTS_STATE_HOME", str(state_root))
    age = 10 * 86400

    # 1. Dead supervisor + live matching harness -> both dry-run and real cleanup remove it.
    live_harness_id = str(uuid.uuid4())
    live_harness_dir = state_root / "runs" / live_harness_id
    live_harness_dir.mkdir(parents=True)
    (live_harness_dir / "run.json").write_text(
        json.dumps(
            {
                "schemaVersion": 1,
                "dispatchId": live_harness_id,
                "state": "running",
                "supervisor": {"pid": 999991, "pidStartIdentity": "dead-sup"},
                "harnessProcess": {"pgid": 424242, "pidStartIdentity": "live-harness"},
            }
        ),
        encoding="utf-8",
    )
    (live_harness_dir / "stdout.log").write_bytes(b"evidence-bytes\n")
    _age_run(live_harness_dir, age)

    # 2. Dead supervisor + unsignalable harness -> both dry-run and real cleanup keep it.
    unsignalable_id = str(uuid.uuid4())
    unsignalable_dir = state_root / "runs" / unsignalable_id
    unsignalable_dir.mkdir(parents=True)
    (unsignalable_dir / "run.json").write_text(
        json.dumps(
            {
                "schemaVersion": 1,
                "dispatchId": unsignalable_id,
                "state": "running",
                "supervisor": {"pid": 999992, "pidStartIdentity": "dead-sup-2"},
                "harnessProcess": {"pgid": 535353, "pidStartIdentity": "reused-or-gone"},
            }
        ),
        encoding="utf-8",
    )
    (unsignalable_dir / "stdout.log").write_bytes(b"keep-bytes\n")
    _age_run(unsignalable_dir, age)

    # 3. Terminal aged run -> both dry-run and real cleanup remove it.
    terminal_dir = _create_accepted_run(
        state_root, age_seconds=age, stdout_bytes=b"terminal-bytes\n"
    )

    terminated_pgids: list[int] = []
    monkeypatch.setattr(
        pids,
        "pid_alive",
        lambda pid, identity=None: pid == 424242 and identity == "live-harness",
    )
    monkeypatch.setattr(
        pids,
        "process_identity",
        lambda pid: "live-harness" if pid == 424242 else None,
    )
    monkeypatch.setattr(
        pids.os,
        "getpgid",
        lambda pid: 424242 if pid == 424242 else 1,
    )
    monkeypatch.setattr(
        process,
        "_terminate_remaining_group",
        lambda pgid, grace_seconds=2.0: terminated_pgids.append(pgid),
    )

    before_tree = _snapshot_tree(state_root)
    dry_report = run_store.plan_cleanup_runs(os.environ, older_than_seconds=None, remove_all=True)
    assert _snapshot_tree(state_root) == before_tree
    assert terminated_pgids == []

    dry_remove_by_id = {row["dispatchId"]: row for row in dry_report["remove"]["runs"]}
    dry_retained_by_id = {row["dispatchId"]: row for row in dry_report["retained"]["runs"]}
    assert set(dry_remove_by_id) == {live_harness_id, terminal_dir.name}
    assert set(dry_retained_by_id) == {unsignalable_id}
    assert dry_retained_by_id[unsignalable_id]["reason"] == "abandoned-retained"
    live_reason = dry_remove_by_id[live_harness_id].get("reason", "")
    assert "harness" in live_reason and "terminated" in live_reason

    pre_run_bytes = sum(
        sum(f.stat().st_size for f in (state_root / "runs" / rid).rglob("*") if f.is_file())
        for rid in dry_report["remove"]["runIds"]
    )
    assert dry_report["remove"]["totalBytes"] == pre_run_bytes

    removed_paths, real_report = run_store.cleanup_runs_report(
        os.environ, older_than_seconds=None, remove_all=True
    )
    assert terminated_pgids == [424242]
    assert {p.name for p in removed_paths} == set(dry_remove_by_id)
    assert set(real_report["remove"]["runIds"]) == set(dry_report["remove"]["runIds"])
    real_remove_by_id = {row["dispatchId"]: row for row in real_report["remove"]["runs"]}
    assert (
        real_remove_by_id[terminal_dir.name]["bytes"]
        == dry_remove_by_id[terminal_dir.name]["bytes"]
    )
    assert real_remove_by_id[live_harness_id]["bytes"] >= dry_remove_by_id[live_harness_id]["bytes"]
    assert set(real_report["retained"]["runIds"]) == set(dry_report["retained"]["runIds"])
    assert not live_harness_dir.exists()
    assert not terminal_dir.exists()
    assert unsignalable_dir.is_dir()
