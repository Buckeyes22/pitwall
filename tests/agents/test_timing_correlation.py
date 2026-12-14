"""Correlation, verification timing, and failure-isolation tests for R16-U3."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from pitwall.agents import timing
from pitwall.agents.queue_runner import run_queue
from pitwall.agents.queue_store import QueueStore
from pitwall.agents.run_store import state_root
from pitwall.agents.scheduler import AttemptOutcome, _ProductionRunner, run_workflow
from tests.agents.test_scheduler_delivery import (
    GREEN_GATE,
    DeliveryRunner,
    write_change,
)
from tests.agents.test_workflow import make_registry


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
    (repo / "seed.txt").write_text("seed\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "seed.txt"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "seed"], check=True)


def _write_dispatch_timing(
    env: Mapping[str, str],
    dispatch_id: str,
    *,
    workflow_id: str | None = None,
    task_id: str | None = None,
    group: str | None = None,
    queue_task_id: str | None = None,
    attempt: int = 1,
    started_at: datetime | None = None,
    queue_wait_ms: int | None = None,
) -> Path:
    run_dir = state_root(env) / "runs" / dispatch_id
    run_dir.mkdir(parents=True, exist_ok=True)
    t0 = started_at or (datetime.now(UTC) - timedelta(seconds=1))
    t1 = t0 + timedelta(milliseconds=250)
    clock = timing.PhaseClock()
    if queue_wait_ms is not None:
        clock.add("queueWait", queue_wait_ms)
    clock.add("harnessRuntime", 200)
    record = timing.build_record(
        clock=clock,
        dispatch_id=dispatch_id,
        wall_started_at=t0,
        wall_finished_at=t1,
        end_to_end_ms=250,
        correlation={
            "workflowId": workflow_id,
            "taskId": task_id,
            "group": group,
            "attempt": attempt,
            "queueTaskId": queue_task_id,
            "parentDispatchId": None,
        },
        resources={},
        run_dir_bytes=0,
        artifact_bytes={},
    )
    timing.write_timing(run_dir, record)
    return run_dir


def _make_env(tmp_path: Path, name: str = "state") -> dict[str, str]:
    return {
        "PITWALL_AGENTS_STATE_HOME": str(tmp_path / name),
        "HOME": str(tmp_path / f"{name}-home"),
        "PATH": os.environ.get("PATH", ""),
    }


def test_scheduler_sets_queued_at_and_records_verification_pass_and_fail(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    env = _make_env(tmp_path)
    registry = make_registry()

    seen_envs: dict[str, dict[str, str]] = {}
    dispatches: dict[str, str] = {}

    class CapturingRunner:
        def __call__(
            self,
            task_id: str,
            task: Mapping[str, Any],
            prompt: bytes,
            attempt: int,
            dispatch_id: str,
            workflow_id: str,
            workflow_dir: Path,
            run_env: Mapping[str, str],
            repo_root: Path,
        ) -> AttemptOutcome:
            seen_envs[task_id] = dict(run_env)
            dispatches[task_id] = dispatch_id
            _write_dispatch_timing(
                run_env,
                dispatch_id,
                workflow_id=workflow_id,
                task_id=task_id,
                attempt=attempt,
            )
            return AttemptOutcome(dispatch_id=dispatch_id, status="succeeded", exit_code=0)

        def resume(
            self,
            task_id: str,
            task: Mapping[str, Any],
            attempt: int,
            dispatch_id: str,
            workflow_id: str,
            workflow_dir: Path,
            run_env: Mapping[str, str],
            repo_root: Path,
        ) -> AttemptOutcome:
            return AttemptOutcome(dispatch_id=dispatch_id, status="succeeded", exit_code=0)

    workflow_path = tmp_path / "workflow.json"
    workflow_path.write_text(
        json.dumps(
            {
                "schemaVersion": 1,
                "name": "timing-corr",
                "defaults": {"failurePolicy": "continue"},
                "tasks": {
                    "ok": {
                        "route": {"provider": "opencode", "model": "test/model-1"},
                        "mode": "read",
                        "prompt": {"text": "pass"},
                        "verify": [[sys.executable, "-c", "pass"]],
                    },
                    "bad": {
                        "route": {"provider": "opencode", "model": "test/model-1"},
                        "mode": "read",
                        "prompt": {"text": "fail"},
                        "verify": [[sys.executable, "-c", "import sys; sys.exit(1)"]],
                    },
                },
            }
        ),
        encoding="utf-8",
    )

    state = run_workflow(
        workflow_path,
        host="copilot",
        repo_root=repo,
        env=env,
        registry=registry,
        runner=CapturingRunner(),
    )
    assert state["tasks"]["ok"]["state"] == "verified"
    assert state["tasks"]["bad"]["state"] == "verification_failed"

    for tid in ("ok", "bad"):
        queued_at = seen_envs[tid].get("PITWALL_AGENTS_QUEUED_AT")
        assert isinstance(queued_at, str)
        assert queued_at.endswith("Z")

    ok_rec, ok_reason = timing.read_timing(state_root(env) / "runs" / dispatches["ok"])
    assert ok_reason is None
    assert ok_rec is not None
    assert ok_rec["phasesMs"]["verification"] is not None
    assert ok_rec["phasesMs"]["verification"] >= 0
    assert ok_rec["acceptedAt"] is not None
    assert ok_rec["acceptedAt"].endswith("Z")
    assert "verification" not in ok_rec["unmeasured"]

    bad_rec, bad_reason = timing.read_timing(state_root(env) / "runs" / dispatches["bad"])
    assert bad_reason is None
    assert bad_rec is not None
    assert bad_rec["phasesMs"]["verification"] is not None
    assert bad_rec["phasesMs"]["verification"] >= 0
    assert bad_rec["acceptedAt"] is None
    assert "verification" not in bad_rec["unmeasured"]


def test_accepted_read_task_without_verify_records_accepted_at(tmp_path: Path) -> None:
    """An accepted read task with no verify commands still records acceptedAt."""
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    env = _make_env(tmp_path)
    registry = make_registry()
    dispatches: dict[str, str] = {}

    class CapturingRunner:
        def __call__(
            self,
            task_id: str,
            task: Mapping[str, Any],
            prompt: bytes,
            attempt: int,
            dispatch_id: str,
            workflow_id: str,
            workflow_dir: Path,
            run_env: Mapping[str, str],
            repo_root: Path,
        ) -> AttemptOutcome:
            dispatches[task_id] = dispatch_id
            _write_dispatch_timing(
                run_env,
                dispatch_id,
                workflow_id=workflow_id,
                task_id=task_id,
                attempt=attempt,
            )
            return AttemptOutcome(dispatch_id=dispatch_id, status="succeeded", exit_code=0)

        def resume(
            self,
            task_id: str,
            task: Mapping[str, Any],
            attempt: int,
            dispatch_id: str,
            workflow_id: str,
            workflow_dir: Path,
            run_env: Mapping[str, str],
            repo_root: Path,
        ) -> AttemptOutcome:
            return AttemptOutcome(dispatch_id=dispatch_id, status="succeeded", exit_code=0)

    workflow_path = tmp_path / "workflow.json"
    workflow_path.write_text(
        json.dumps(
            {
                "schemaVersion": 1,
                "name": "accept-without-verify",
                "tasks": {
                    "plain": {
                        "route": {"provider": "opencode", "model": "test/model-1"},
                        "mode": "read",
                        "prompt": {"text": "answer"},
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    state = run_workflow(
        workflow_path,
        host="copilot",
        repo_root=repo,
        env=env,
        registry=registry,
        runner=CapturingRunner(),
    )
    assert state["tasks"]["plain"]["state"] == "succeeded"
    record, reason = timing.read_timing(state_root(env) / "runs" / dispatches["plain"])
    assert reason is None
    assert record is not None
    assert record["acceptedAt"] is not None
    assert str(record["acceptedAt"]).endswith("Z")
    assert record["phasesMs"]["verification"] is None
    assert "verification" in record["unmeasured"]
    aggregate = timing.aggregate([record], states={dispatches["plain"]: "succeeded"})
    assert aggregate["timeToAcceptanceMs"] is not None


def test_queue_read_task_without_gates_records_accepted_at(tmp_path: Path) -> None:
    """An accepted queue read task with no gates or merge still records acceptedAt."""
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    env = _make_env(tmp_path)
    store = QueueStore(env, repo)
    [task_id] = store.add(
        [
            {
                "title": "read answer",
                "brief": "answer the question",
                "route": {"provider": "opencode", "model": "test/model-1"},
                "mode": "read",
            }
        ]
    )
    dispatches: dict[str, str] = {}

    class CapturingRunner:
        def __call__(
            self,
            tid: str,
            task: Mapping[str, Any],
            prompt: bytes,
            attempt: int,
            dispatch_id: str,
            workflow_id: str,
            workflow_dir: Path,
            run_env: Mapping[str, str],
            repo_root: Path,
        ) -> AttemptOutcome:
            dispatches[tid] = dispatch_id
            _write_dispatch_timing(
                run_env,
                dispatch_id,
                workflow_id=workflow_id,
                task_id=tid,
                queue_task_id=run_env.get("PITWALL_AGENTS_QUEUE_TASK_ID"),
                attempt=attempt,
            )
            return AttemptOutcome(dispatch_id=dispatch_id, status="succeeded", exit_code=0)

        def resume(
            self,
            tid: str,
            task: Mapping[str, Any],
            attempt: int,
            dispatch_id: str,
            workflow_id: str,
            workflow_dir: Path,
            run_env: Mapping[str, str],
            repo_root: Path,
        ) -> AttemptOutcome:
            return AttemptOutcome(dispatch_id=dispatch_id, status="succeeded", exit_code=0)

    snap = run_queue(env, repo, runner=CapturingRunner())
    assert snap["tasks"][task_id]["state"] == "succeeded"
    record, reason = timing.read_timing(state_root(env) / "runs" / dispatches[task_id])
    assert reason is None
    assert record is not None
    assert record["acceptedAt"] is not None
    assert str(record["acceptedAt"]).endswith("Z")
    assert record["phasesMs"]["verification"] is None
    assert "verification" in record["unmeasured"]
    aggregate = timing.aggregate([record], states={dispatches[task_id]: "succeeded"})
    assert aggregate["timeToAcceptanceMs"] is not None


def test_production_runner_child_env_stamps_queued_at_and_keeps_queue_task_id(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    env = _make_env(tmp_path)
    runner = _ProductionRunner(make_registry(), env)
    task = {
        "route": {"provider": "opencode", "model": "test/model-1"},
        "mode": "read",
        "timeoutSeconds": 60,
    }
    child_env = runner._child_env(
        task,
        {**env, "PITWALL_AGENTS_QUEUE_TASK_ID": "T-042"},
        str(uuid.uuid4()),
        "wf-1",
        "T-042",
        1,
        repo_root=repo,
    )
    assert child_env["PITWALL_AGENTS_QUEUE_TASK_ID"] == "T-042"
    assert child_env["PITWALL_AGENTS_QUEUED_AT"].endswith("Z")

    # An existing QUEUED_AT from the scheduler is preserved.
    preset = "2026-12-13T10:00:00.000Z"
    preserved = runner._child_env(
        task,
        {**env, "PITWALL_AGENTS_QUEUED_AT": preset},
        str(uuid.uuid4()),
        "wf-1",
        "T-042",
        1,
        repo_root=repo,
    )
    assert preserved["PITWALL_AGENTS_QUEUED_AT"] == preset


def test_queue_runner_sets_env_on_attempt_and_fix_round_and_records_gate_timing(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    env = _make_env(tmp_path)
    store = QueueStore(env, repo)

    # Gate fails on attempt 1 (file contains "broken"), passes on fix round ("fixed").
    gate_script = (
        "from pathlib import Path; import sys; "
        "sys.exit(0 if Path('work.txt').read_text(encoding='utf-8').strip() == 'fixed' else 1)"
    )
    store.set_config("gates", {"quick": [[sys.executable, "-c", gate_script]]})
    [task_id] = store.add(
        [
            {
                "title": "fixable task",
                "brief": "write work.txt",
                "route": {"provider": "opencode", "model": "test/model-1"},
                "mode": "write",
                "merge": True,
                "maxFixRounds": 2,
            }
        ]
    )

    recorded_envs: list[tuple[int, str, dict[str, str]]] = []

    class TimingDeliveryRunner(DeliveryRunner):
        def __call__(
            self,
            tid: str,
            task: Mapping[str, Any],
            prompt: bytes,
            attempt: int,
            dispatch_id: str,
            workflow_id: str,
            workflow_dir: Path,
            run_env: Mapping[str, str],
            repo_root: Path,
        ) -> AttemptOutcome:
            recorded_envs.append((attempt, dispatch_id, dict(run_env)))
            outcome = super().__call__(
                tid,
                task,
                prompt,
                attempt,
                dispatch_id,
                workflow_id,
                workflow_dir,
                run_env,
                repo_root,
            )
            _write_dispatch_timing(
                run_env,
                dispatch_id,
                workflow_id=workflow_id,
                task_id=tid,
                queue_task_id=run_env.get("PITWALL_AGENTS_QUEUE_TASK_ID"),
                attempt=attempt,
            )
            return outcome

    def broken_then_fixed(
        _runner: Any,
        _tid: str,
        _task: Mapping[str, Any],
        _did: str,
        worktree: Path,
        _wf: str,
        index: int,
    ) -> None:
        write_change(worktree, "work.txt", "broken\n" if index == 0 else "fixed\n")

    snap = run_queue(
        env,
        repo,
        runner=TimingDeliveryRunner(env, repo, behaviors={task_id: [broken_then_fixed]}),
    )
    assert snap["tasks"][task_id]["state"] == "merged"
    assert len(recorded_envs) == 2

    # Both the initial attempt and the fix round receive QUEUED_AT and QUEUE_TASK_ID.
    for attempt_num, _did, run_env in recorded_envs:
        assert run_env.get("PITWALL_AGENTS_QUEUE_TASK_ID") == task_id
        assert isinstance(run_env.get("PITWALL_AGENTS_QUEUED_AT"), str)
        assert run_env["PITWALL_AGENTS_QUEUED_AT"].endswith("Z")
        assert attempt_num in (1, 2)

    # Attempt 1 failed the gate: verification recorded, acceptedAt stays null.
    rec1, reason1 = timing.read_timing(state_root(env) / "runs" / recorded_envs[0][1])
    assert reason1 is None
    assert rec1 is not None
    assert rec1["queueTaskId"] == task_id
    assert rec1["phasesMs"]["verification"] is not None
    assert rec1["acceptedAt"] is None

    # Attempt 2 (fix round) passed the gate and merged: verification recorded and acceptedAt set.
    rec2, reason2 = timing.read_timing(state_root(env) / "runs" / recorded_envs[1][1])
    assert reason2 is None
    assert rec2 is not None
    assert rec2["queueTaskId"] == task_id
    assert rec2["phasesMs"]["verification"] is not None
    assert rec2["acceptedAt"] is not None


def test_record_acceptance_missing_and_invalid_returns_false(tmp_path: Path) -> None:
    missing_dir = tmp_path / "does-not-exist"
    assert timing.record_acceptance(missing_dir, verification_ms=25, accepted_at=None) is False

    invalid_dir = tmp_path / "invalid"
    invalid_dir.mkdir()
    (invalid_dir / timing.FILE_NAME).write_text("not-valid-json", encoding="utf-8")
    assert (
        timing.record_acceptance(
            invalid_dir,
            verification_ms=25,
            accepted_at=datetime.now(UTC),
        )
        is False
    )


def test_timing_failure_injection_leaves_scheduler_outcome_identical(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    registry = make_registry()

    def run_once(state_name: str, *, fail_timing: bool) -> dict[str, Any]:
        env = _make_env(tmp_path, state_name)
        workflow_path = tmp_path / f"{state_name}-wf.json"
        workflow_path.write_text(
            json.dumps(
                {
                    "schemaVersion": 1,
                    "name": "fault-check",
                    "tasks": {
                        "t1": {
                            "route": {"provider": "opencode", "model": "test/model-1"},
                            "mode": "read",
                            "prompt": {"text": "hello"},
                            "verify": [[sys.executable, "-c", "pass"]],
                        }
                    },
                }
            ),
            encoding="utf-8",
        )

        class SimpleRunner:
            def __call__(
                self,
                task_id: str,
                task: Mapping[str, Any],
                prompt: bytes,
                attempt: int,
                dispatch_id: str,
                workflow_id: str,
                workflow_dir: Path,
                run_env: Mapping[str, str],
                repo_root: Path,
            ) -> AttemptOutcome:
                _write_dispatch_timing(
                    run_env, dispatch_id, workflow_id=workflow_id, task_id=task_id
                )
                return AttemptOutcome(dispatch_id=dispatch_id, status="succeeded", exit_code=0)

            def resume(
                self,
                task_id: str,
                task: Mapping[str, Any],
                attempt: int,
                dispatch_id: str,
                workflow_id: str,
                workflow_dir: Path,
                run_env: Mapping[str, str],
                repo_root: Path,
            ) -> AttemptOutcome:
                return AttemptOutcome(dispatch_id=dispatch_id, status="succeeded", exit_code=0)

        if fail_timing:

            def boom(*_args: Any, **_kwargs: Any) -> bool:
                raise RuntimeError("injected timing failure")

            monkeypatch.setattr(timing, "record_acceptance", boom)

        return run_workflow(
            workflow_path,
            host="copilot",
            repo_root=repo,
            env=env,
            registry=registry,
            runner=SimpleRunner(),
        )

    clean = run_once("clean", fail_timing=False)
    faulted = run_once("faulted", fail_timing=True)

    assert clean["status"] == "succeeded"
    assert faulted["status"] == clean["status"]
    assert faulted["tasks"]["t1"]["state"] == clean["tasks"]["t1"]["state"] == "verified"
    assert len(faulted["tasks"]["t1"]["attempts"]) == len(clean["tasks"]["t1"]["attempts"]) == 1


def test_timing_failure_injection_leaves_queue_outcome_identical(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def run_once(name: str, *, fail_timing: bool) -> dict[str, Any]:
        repo = tmp_path / f"repo-{name}"
        _init_git_repo(repo)
        env = _make_env(tmp_path, name)
        store = QueueStore(env, repo)
        store.set_config("gates", {"quick": [[sys.executable, "-c", GREEN_GATE]]})
        [tid] = store.add(
            [
                {
                    "title": "queue fault check",
                    "brief": "write file",
                    "route": {"provider": "opencode", "model": "test/model-1"},
                    "mode": "write",
                    "merge": True,
                }
            ]
        )

        def boom(*_args: Any, **_kwargs: Any) -> bool:
            raise RuntimeError("injected queue timing failure")

        if fail_timing:
            monkeypatch.setattr(timing, "record_acceptance", boom)

        snap = run_queue(
            env,
            repo,
            runner=DeliveryRunner(env, repo),
        )
        return snap["tasks"][tid]

    clean = run_once("qclean", fail_timing=False)
    faulted = run_once("qfault", fail_timing=True)

    assert clean["state"] == "merged"
    assert faulted["state"] == clean["state"]
    assert len(faulted["attempts"]) == len(clean["attempts"]) == 1
    assert faulted["mergeState"]["status"] == clean["mergeState"]["status"] == "merged"


def test_aggregate_overlapping_group_members_retry_and_unfinished(tmp_path: Path) -> None:
    t0 = datetime(2026, 12, 13, 12, 0, 0, tzinfo=UTC)
    env = _make_env(tmp_path)
    id1 = str(uuid.uuid4())
    id2 = str(uuid.uuid4())
    id_unfinished = str(uuid.uuid4())

    # Member 1: queued at t0 (queueWait=2000ms), ran [t0+2s, t0+12s], failed (no acceptance).
    r1_dir = _write_dispatch_timing(
        env,
        id1,
        group="grp-parallel",
        started_at=t0 + timedelta(seconds=2),
        queue_wait_ms=2000,
    )
    rec1, _ = timing.read_timing(r1_dir)
    assert rec1 is not None
    rec1["wallFinishedAt"] = timing._format_utc(t0 + timedelta(seconds=12))
    rec1["endToEndMs"] = 10_000
    timing.write_timing(r1_dir, rec1)

    # Member 2 overlaps Member 1: ran [t0+6s, t0+16s], accepted at t0+18s.
    r2_dir = _write_dispatch_timing(
        env,
        id2,
        group="grp-parallel",
        started_at=t0 + timedelta(seconds=6),
        queue_wait_ms=1000,
    )
    rec2, _ = timing.read_timing(r2_dir)
    assert rec2 is not None
    rec2["wallFinishedAt"] = timing._format_utc(t0 + timedelta(seconds=16))
    rec2["endToEndMs"] = 10_000
    timing.write_timing(r2_dir, rec2)
    assert (
        timing.record_acceptance(
            r2_dir,
            verification_ms=2_000,
            accepted_at=t0 + timedelta(seconds=18),
        )
        is True
    )

    # Member 3 is unfinished (result.json names the group, no timing.json).
    u_dir = state_root(env) / "runs" / id_unfinished
    u_dir.mkdir(parents=True)
    (u_dir / "result.json").write_text(
        json.dumps({"dispatchId": id_unfinished, "group": {"name": "grp-parallel"}}),
        encoding="utf-8",
    )

    records: list[dict[str, Any]] = []
    unfinished: list[str] = []
    for did, rec, _reason in timing.scan_timing(state_root(env), group="grp-parallel"):
        if rec is None:
            unfinished.append(did)
        else:
            records.append(rec)

    agg = timing.aggregate(
        records,
        unfinished=unfinished,
        states={id1: "failed", id2: "succeeded"},
    )
    assert agg["attempts"] == 3
    assert agg["measured"] == 2
    assert agg["unfinished"] == [id_unfinished]
    # Union of [t0+2s, t0+12s] and [t0+6s, t0+16s] is 14s < sum 20s.
    assert agg["elapsedMs"] == 14_000
    assert agg["workerMs"] == 20_000
    assert agg["elapsedMs"] < agg["workerMs"]
    # Latest acceptedAt (t0+18s) minus earliest (wallStartedAt - queueWait = t0) = 18000ms.
    assert agg["timeToAcceptanceMs"] == 18_000
