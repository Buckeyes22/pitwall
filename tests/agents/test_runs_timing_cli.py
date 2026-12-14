"""CLI tests for `pitwall agents runs timing`."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from pitwall.agents import cli, timing


def _write_run(
    state_root: Path,
    dispatch_id: str,
    *,
    workflow_id: str | None = None,
    task_id: str | None = None,
    group: str | None = None,
    queue_task_id: str | None = None,
    started: datetime | None = None,
    finished: datetime | None = None,
    accepted_at: datetime | None = None,
    end_to_end_ms: int = 2500,
    phases: dict[str, int] | None = None,
    status: str = "succeeded",
    attempt: int = 1,
) -> dict[str, Any]:
    run_dir = state_root / "runs" / dispatch_id
    run_dir.mkdir(parents=True, exist_ok=True)
    t0 = started or datetime(2026, 12, 13, 10, 0, 0, tzinfo=UTC)
    t1 = finished or (t0 + timedelta(milliseconds=end_to_end_ms))
    clock = timing.PhaseClock()
    for phase, ms in (phases or {"resolution": 120, "harnessRuntime": 2000}).items():
        clock.add(phase, ms)
    record = timing.build_record(
        clock=clock,
        dispatch_id=dispatch_id,
        wall_started_at=t0,
        wall_finished_at=t1,
        end_to_end_ms=end_to_end_ms,
        correlation={
            "workflowId": workflow_id,
            "taskId": task_id,
            "group": group,
            "attempt": attempt,
            "queueTaskId": queue_task_id,
            "parentDispatchId": None,
        },
        resources={
            "cpuUserMs": 15,
            "cpuSystemMs": 5,
            "childCpuUserMs": 400,
            "childCpuSystemMs": 30,
            "peakRssKiB": 16384,
            "childPeakRssKiB": 32768,
        },
        run_dir_bytes=2048,
        artifact_bytes={"run.json": 512, "stdout.log": 1536},
        accepted_at=accepted_at,
    )
    timing.write_timing(run_dir, record)
    (run_dir / "result.json").write_text(
        json.dumps({"dispatchId": dispatch_id, "status": status}),
        encoding="utf-8",
    )
    return record


def test_runs_timing_single_run_text_and_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("PITWALL_AGENTS_STATE_HOME", str(tmp_path))
    dispatch_id = str(uuid.uuid4())
    t0 = datetime(2026, 12, 13, 10, 0, 0, tzinfo=UTC)
    record = _write_run(
        tmp_path,
        dispatch_id,
        workflow_id="wf-1",
        started=t0,
        finished=t0 + timedelta(milliseconds=2500),
        accepted_at=t0 + timedelta(milliseconds=3100),
        end_to_end_ms=2500,
        phases={"resolution": 120, "harnessRuntime": 2000, "verification": 600},
    )

    rc = cli.main(["runs", "timing", dispatch_id])
    assert rc == 0
    out = capsys.readouterr().out
    assert f"dispatch: {dispatch_id}" in out
    assert "  resolution: 120ms" in out
    assert "  harnessRuntime: 2000ms" in out
    assert "  verification: 600ms" in out
    assert "  queueWait: -" in out
    assert "  channelWait: -" in out
    assert "endToEndMs: 2500ms" in out
    assert "otherMs: 0ms" in out
    assert "acceptedAt: 2026-12-13T10:00:03.100Z" in out
    assert "resources:" in out
    assert "  runDirBytes: 2048" in out
    assert "  artifactBytes: run.json=512, stdout.log=1536" in out

    rc_json = cli.main(["runs", "timing", dispatch_id, "--json"])
    assert rc_json == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload == record


def test_runs_timing_workflow_aggregate_text_and_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("PITWALL_AGENTS_STATE_HOME", str(tmp_path))
    t0 = datetime(2026, 12, 13, 11, 0, 0, tzinfo=UTC)
    id1 = str(uuid.uuid4())
    id2 = str(uuid.uuid4())
    id_unfinished = str(uuid.uuid4())

    _write_run(
        tmp_path,
        id1,
        workflow_id="wf-agg",
        started=t0 + timedelta(seconds=2),
        finished=t0 + timedelta(seconds=7),
        end_to_end_ms=5000,
        phases={"queueWait": 2000, "resolution": 100, "harnessRuntime": 4500},
        status="failed",
    )
    _write_run(
        tmp_path,
        id2,
        workflow_id="wf-agg",
        started=t0 + timedelta(seconds=8),
        finished=t0 + timedelta(seconds=12),
        accepted_at=t0 + timedelta(seconds=14),
        end_to_end_ms=4000,
        phases={"resolution": 200, "harnessRuntime": 3500, "verification": 1500},
        status="succeeded",
    )
    u_dir = tmp_path / "runs" / id_unfinished
    u_dir.mkdir(parents=True)
    (u_dir / "run.json").write_text(
        json.dumps({"dispatchId": id_unfinished, "workflowId": "wf-agg", "state": "running"}),
        encoding="utf-8",
    )

    rc = cli.main(["runs", "timing", "--workflow", "wf-agg"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "selector: workflow=wf-agg" in out
    assert "attempts: 3 (measured: 2, unfinished: 1)" in out
    assert f"unfinished: {id_unfinished}" in out
    assert "elapsedMs: 9000ms" in out
    assert "workerMs: 9000ms" in out
    assert "timeToAcceptanceMs: 14000ms" in out
    assert "  resolution: 300ms (unmeasured: 0)" in out
    assert "  verification: 1500ms (unmeasured: 1)" in out

    rc_json = cli.main(["runs", "timing", "--workflow", "wf-agg", "--json"])
    assert rc_json == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["attempts"] == 3
    assert payload["measured"] == 2
    assert payload["unfinished"] == [id_unfinished]
    assert payload["elapsedMs"] == 9000
    assert payload["workerMs"] == 9000
    assert payload["timeToAcceptanceMs"] == 14_000
    assert payload["counts"] == {"failed": 1, "succeeded": 1}
    assert payload["phasesMs"]["resolution"] == 300
    assert payload["phasesUnmeasured"]["verification"] == 1


def test_runs_timing_group_and_queue_task_aggregates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("PITWALL_AGENTS_STATE_HOME", str(tmp_path))
    t0 = datetime(2026, 12, 13, 12, 0, 0, tzinfo=UTC)
    g1 = str(uuid.uuid4())
    g2 = str(uuid.uuid4())
    q1 = str(uuid.uuid4())

    # Overlapping group attempts: [0s, 10s] and [4s, 14s] -> union 14000ms < sum 20000ms.
    _write_run(
        tmp_path,
        g1,
        group="grp-x",
        started=t0,
        finished=t0 + timedelta(seconds=10),
        end_to_end_ms=10_000,
        phases={"harnessRuntime": 9_000},
        status="failed",
    )
    _write_run(
        tmp_path,
        g2,
        group="grp-x",
        started=t0 + timedelta(seconds=4),
        finished=t0 + timedelta(seconds=14),
        accepted_at=t0 + timedelta(seconds=15),
        end_to_end_ms=10_000,
        phases={"harnessRuntime": 8_000, "verification": 1_000},
        status="succeeded",
    )
    _write_run(
        tmp_path,
        q1,
        queue_task_id="T-007",
        started=t0,
        finished=t0 + timedelta(seconds=3),
        accepted_at=t0 + timedelta(seconds=4),
        end_to_end_ms=3_000,
        phases={"queueWait": 500, "harnessRuntime": 2_500, "verification": 1_000},
        status="succeeded",
    )

    rc_grp = cli.main(["runs", "timing", "--group", "grp-x", "--json"])
    assert rc_grp == 0
    grp_payload = json.loads(capsys.readouterr().out)
    assert grp_payload["attempts"] == 2
    assert grp_payload["elapsedMs"] == 14_000
    assert grp_payload["workerMs"] == 20_000
    assert grp_payload["timeToAcceptanceMs"] == 15_000

    rc_qt = cli.main(["runs", "timing", "--queue-task", "T-007", "--json"])
    assert rc_qt == 0
    qt_payload = json.loads(capsys.readouterr().out)
    assert qt_payload["attempts"] == 1
    assert qt_payload["elapsedMs"] == 3_000
    assert qt_payload["timeToAcceptanceMs"] == 4_500


def test_runs_timing_reports_retried_in_text_and_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("PITWALL_AGENTS_STATE_HOME", str(tmp_path))
    t0 = datetime(2026, 12, 13, 13, 0, 0, tzinfo=UTC)
    failed_id = str(uuid.uuid4())
    succeeded_id = str(uuid.uuid4())
    _write_run(
        tmp_path,
        failed_id,
        workflow_id="wf-r",
        task_id="task-r",
        started=t0,
        finished=t0 + timedelta(seconds=2),
        end_to_end_ms=2_000,
        phases={"harnessRuntime": 1_500},
        status="failed",
        attempt=1,
    )
    _write_run(
        tmp_path,
        succeeded_id,
        workflow_id="wf-r",
        task_id="task-r",
        started=t0 + timedelta(seconds=3),
        finished=t0 + timedelta(seconds=5),
        end_to_end_ms=2_000,
        phases={"harnessRuntime": 1_500},
        status="succeeded",
        attempt=2,
    )

    rc = cli.main(["runs", "timing", "--workflow", "wf-r"])
    assert rc == 0
    text = capsys.readouterr().out
    assert "counts: failed=1 succeeded=1" in text
    assert "retried: 1" in text

    rc_json = cli.main(["runs", "timing", "--workflow", "wf-r", "--json"])
    assert rc_json == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["counts"] == {"failed": 1, "succeeded": 1}
    assert payload["retried"] == 1
    assert payload["unfinished"] == []


def test_runs_timing_missing_dispatch_exits_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("PITWALL_AGENTS_STATE_HOME", str(tmp_path))
    rc = cli.main(["runs", "timing", "00000000-0000-0000-0000-000000000000"])
    assert rc == 1
    err = capsys.readouterr().err
    assert "not found" in err


def test_runs_timing_no_timing_file_exits_zero_with_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("PITWALL_AGENTS_STATE_HOME", str(tmp_path))
    dispatch_id = str(uuid.uuid4())
    run_dir = tmp_path / "runs" / dispatch_id
    run_dir.mkdir(parents=True)
    (run_dir / "run.json").write_text(
        json.dumps({"dispatchId": dispatch_id, "state": "succeeded"}),
        encoding="utf-8",
    )

    rc = cli.main(["runs", "timing", dispatch_id])
    assert rc == 0
    out = capsys.readouterr().out
    assert "no timing record" in out
    assert "older build or interrupted" in out

    rc_json = cli.main(["runs", "timing", dispatch_id, "--json"])
    assert rc_json == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["dispatchId"] == dispatch_id
    assert payload["timing"] is None
    assert payload["reason"] == "missing"


def test_runs_timing_mutually_exclusive_selectors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("PITWALL_AGENTS_STATE_HOME", str(tmp_path))

    # No selector given -> exit 2
    rc_none = cli.main(["runs", "timing"])
    assert rc_none == 2
    assert "exactly one" in capsys.readouterr().err

    # Positional dispatch_id combined with --workflow -> exit 2
    rc_both = cli.main(["runs", "timing", str(uuid.uuid4()), "--workflow", "wf-1"])
    assert rc_both == 2
    assert "exactly one" in capsys.readouterr().err

    # Two flag selectors -> argparse mutually exclusive group exits 2
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["runs", "timing", "--workflow", "wf-1", "--group", "grp-1"])
    assert excinfo.value.code == 2
