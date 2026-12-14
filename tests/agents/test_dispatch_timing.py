"""Tests for per-dispatch timing.json emission, phase accounting, resume merge, and fault isolation."""

from __future__ import annotations

import contextlib
import importlib
import io
import json
import subprocess
import sys
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

import pitwall.agents.endpoints as endpoint_slots
from pitwall.agents import dispatch, profiles_resolve, rests, run_store, timing
from pitwall.agents.failure import Failure
from pitwall.agents.mailbox import Mailbox
from pitwall.agents.process import ProcessResult, run_process
from tests.agents.shim_test_support import PITWALL, ShimSandbox
from tests.agents.test_failure import F1_CODEX
from tests.agents.test_runs_resume import _FAKE_HARNESS as RESUME_FAKE_HARNESS

ROOT = Path(__file__).resolve().parents[2]


class FakeNsClock:
    """Deterministic nanosecond clock for PhaseClock tests."""

    def __init__(self, start_ns: int = 1_000_000_000) -> None:
        self.now_ns = start_ns

    def __call__(self) -> int:
        return self.now_ns

    def advance_ms(self, delta_ms: int) -> None:
        self.now_ns += delta_ms * 1_000_000


class _CaptureStdout(io.TextIOWrapper):
    """Text stdout wrapper exposing a BytesIO `.buffer` for _emit_sentinel."""

    def __init__(self) -> None:
        self._raw = io.BytesIO()
        super().__init__(self._raw, encoding="utf-8")

    def captured_bytes(self) -> bytes:
        self.flush()
        return self._raw.getvalue()


def _in_process_dispatch(
    harness_id: str,
    argv: list[str],
    *,
    environ: dict[str, str],
    clock: timing.PhaseClock | None = None,
    wall_started_at: datetime | None = None,
) -> tuple[int, bytes, str]:
    stdout_capture = _CaptureStdout()
    stderr_capture = io.StringIO()
    with (
        contextlib.redirect_stdout(stdout_capture),
        contextlib.redirect_stderr(stderr_capture),
    ):
        code = dispatch.dispatch_legacy(
            harness_id,
            argv,
            environ=environ,
            clock=clock,
            wall_started_at=wall_started_at,
        )
    return code, stdout_capture.captured_bytes(), stderr_capture.getvalue()


def _in_process_resume(
    dispatch_id: str,
    *,
    environ: dict[str, str],
    clock: timing.PhaseClock | None = None,
    wall_started_at: datetime | None = None,
) -> tuple[int, bytes, str]:
    stdout_capture = _CaptureStdout()
    stderr_capture = io.StringIO()
    with (
        contextlib.redirect_stdout(stdout_capture),
        contextlib.redirect_stderr(stderr_capture),
    ):
        code = dispatch.resume_legacy(
            dispatch_id,
            environ=environ,
            clock=clock,
            wall_started_at=wall_started_at,
        )
    return code, stdout_capture.captured_bytes(), stderr_capture.getvalue()


def _in_process_phase_sum(record: dict[str, Any]) -> int:
    return sum(
        value
        for phase, value in record["phasesMs"].items()
        if value is not None and phase not in timing.PRE_ENTRY_PHASES
    )


def test_successful_dispatch_writes_valid_timing_record_via_shim() -> None:
    sandbox = ShimSandbox()
    try:
        sandbox.install_harness("codex")
        prompt = sandbox.prompt("hello timing\n")
        completed = sandbox.run(
            "codex",
            [str(prompt)],
            env=sandbox.environment(PITWALL_AGENTS_UNRESTRICTED="1"),
        )
        assert completed.returncode == 0, completed.stderr.decode(errors="replace")
        (run_dir,) = sandbox.run_directories()

        timing_path = run_dir / timing.FILE_NAME
        assert timing_path.is_file()
        assert timing_path.stat().st_mode & 0o777 == 0o600

        record, reason = timing.read_timing(run_dir)
        assert reason is None
        assert record is not None
        timing.validate_timing(record)

        result_json = json.loads((run_dir / "result.json").read_text(encoding="utf-8"))
        phases = record["phasesMs"]

        assert record["dispatchId"] == run_dir.name
        assert phases["harnessRuntime"] == result_json["wallMs"]
        for phase in ("resolution", "workspace", "harnessRuntime", "postprocess", "persistence"):
            assert type(phases[phase]) is int and phases[phase] >= 0, phase
        assert phases["verification"] is None
        assert phases["queueWait"] is None
        assert phases["channelWait"] is None
        if sys.platform.startswith("linux"):
            assert type(phases["cliStartup"]) is int and phases["cliStartup"] >= 0
        else:
            assert phases["cliStartup"] is None

        for unmeasured_phase in ("verification", "queueWait", "channelWait"):
            assert unmeasured_phase in record["unmeasured"]

        in_process_sum = _in_process_phase_sum(record)
        assert record["endToEndMs"] >= in_process_sum
        assert record["otherMs"] == record["endToEndMs"] - in_process_sum

        resources = record["resources"]
        assert type(resources["runDirBytes"]) is int and resources["runDirBytes"] > 0
        artifact_bytes = resources["artifactBytes"]
        assert "result.json" in artifact_bytes
        assert "run.json" in artifact_bytes
        assert "outcome.json" in artifact_bytes
        assert "completion.json" in artifact_bytes
        assert timing.FILE_NAME not in artifact_bytes

        ledger_rows = sandbox.ledger_records()
        started, finished = ledger_rows[0], ledger_rows[-1]
        assert "wall_ms" not in started
        assert type(finished["wall_ms"]) is int and finished["wall_ms"] >= 0
        assert type(finished["wall_s"]) is int and finished["wall_s"] >= 0
    finally:
        sandbox.cleanup()


def test_successful_dispatch_with_injected_fake_ns_clock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sandbox = ShimSandbox()
    try:
        sandbox.install_harness("codex")
        prompt = sandbox.prompt("fake clock test\n")
        fake_ns = FakeNsClock(start_ns=5_000_000_000)
        clock = timing.PhaseClock(clock=fake_ns)
        wall_t0 = datetime(2026, 12, 13, 10, 0, 0, tzinfo=UTC)
        wall_t1 = wall_t0 + timedelta(milliseconds=125)
        wall_times = iter([wall_t1])
        monkeypatch.setattr(dispatch, "_wall_now", lambda: next(wall_times, wall_t1))
        monkeypatch.setattr(timing, "process_age_ms", lambda: 17)

        orig_open_run = dispatch._LegacyDispatch.open_run
        orig_prepare_ws = dispatch._LegacyDispatch.prepare_workspace
        orig_render = dispatch._LegacyDispatch.render_output
        orig_write_terminal = dispatch._LegacyDispatch._write_terminal

        def timed_open_run(self_: Any) -> int | None:
            fake_ns.advance_ms(11)
            return orig_open_run(self_)

        def timed_prepare_ws(self_: Any) -> int | None:
            fake_ns.advance_ms(7)
            return orig_prepare_ws(self_)

        def timed_render(self_: Any) -> None:
            fake_ns.advance_ms(5)
            orig_render(self_)

        def timed_write_terminal(self_: Any, *args: Any, **kwargs: Any) -> None:
            fake_ns.advance_ms(9)
            orig_write_terminal(self_, *args, **kwargs)

        def fake_run_process(argv: Any, **kwargs: Any) -> ProcessResult:
            del argv
            kwargs["stdout_path"].write_bytes(b"answer\n")
            kwargs["stderr_path"].write_bytes(b"")
            fake_ns.advance_ms(83)
            return ProcessResult(
                exit_code=0,
                signal=None,
                timed_out=False,
                cancelled=False,
                wall_ms=80,
                stdout_bytes=7,
                stderr_bytes=0,
            )

        monkeypatch.setattr(dispatch._LegacyDispatch, "open_run", timed_open_run)
        monkeypatch.setattr(dispatch._LegacyDispatch, "prepare_workspace", timed_prepare_ws)
        monkeypatch.setattr(dispatch._LegacyDispatch, "render_output", timed_render)
        monkeypatch.setattr(dispatch._LegacyDispatch, "_write_terminal", timed_write_terminal)
        monkeypatch.setattr(dispatch, "run_process", fake_run_process)

        code, stdout, stderr = _in_process_dispatch(
            "codex",
            [str(prompt)],
            environ=sandbox.environment(),
            clock=clock,
            wall_started_at=wall_t0,
        )
        assert code == 0, stderr
        assert b"SHIM-DONE exit=0\n" in stdout

        (run_dir,) = sandbox.run_directories()
        record, reason = timing.read_timing(run_dir)
        assert reason is None and record is not None
        result_json = json.loads((run_dir / "result.json").read_text(encoding="utf-8"))

        phases = record["phasesMs"]
        assert phases["cliStartup"] == 17
        assert phases["resolution"] == 11
        assert phases["workspace"] == 7
        assert phases["harnessRuntime"] == 80 == result_json["wallMs"]
        assert phases["postprocess"] == 5
        assert phases["persistence"] == 9
        assert phases["verification"] is None
        assert phases["queueWait"] is None
        assert phases["channelWait"] is None
        assert record["endToEndMs"] == 11 + 7 + 83 + 5 + 9
        assert record["endToEndMs"] >= _in_process_phase_sum(record)
        assert record["otherMs"] == 3
        assert record["wallStartedAt"] == "2026-12-13T10:00:00.000Z"
        assert record["wallFinishedAt"] == "2026-12-13T10:00:00.125Z"
    finally:
        sandbox.cleanup()


def test_provider_failure_and_early_finishes_keep_unexecuted_phases_none() -> None:
    # 1. Provider failure (non-zero harness exit)
    sandbox = ShimSandbox()
    try:
        sandbox.install_harness("codex")
        completed = sandbox.run(
            "codex",
            [str(sandbox.prompt())],
            env=sandbox.environment(FAKE_EXIT="7", PITWALL_AGENTS_UNRESTRICTED="1"),
        )
        assert completed.returncode == 7
        (run_dir,) = sandbox.run_directories()
        record, reason = timing.read_timing(run_dir)
        assert reason is None and record is not None
        result_json = json.loads((run_dir / "result.json").read_text(encoding="utf-8"))
        phases = record["phasesMs"]
        assert phases["harnessRuntime"] == result_json["wallMs"]
        for phase in ("resolution", "workspace", "postprocess", "persistence"):
            assert type(phases[phase]) is int and phases[phase] >= 0
        for phase in ("queueWait", "channelWait", "verification"):
            assert phases[phase] is None
            assert phase in record["unmeasured"]
    finally:
        sandbox.cleanup()

    # 2. Missing-binary early finish (preflight_binary=True: qwen, no ledger row)
    sandbox = ShimSandbox()
    try:
        completed = sandbox.run(
            "qwen",
            [str(sandbox.prompt())],
            env=sandbox.environment(PITWALL_AGENTS_UNRESTRICTED="1"),
        )
        assert completed.returncode == 127
        (run_dir,) = sandbox.run_directories()
        record, reason = timing.read_timing(run_dir)
        assert reason is None and record is not None
        phases = record["phasesMs"]
        assert type(phases["resolution"]) is int and phases["resolution"] >= 0
        assert type(phases["persistence"]) is int and phases["persistence"] >= 0
        for unexecuted in (
            "workspace",
            "harnessRuntime",
            "postprocess",
            "channelWait",
            "verification",
            "queueWait",
        ):
            assert phases[unexecuted] is None, unexecuted
            assert unexecuted in record["unmeasured"]
    finally:
        sandbox.cleanup()

    # 3. Missing-binary early finish with finished ledger row (opencode)
    sandbox = ShimSandbox()
    try:
        completed = sandbox.run(
            "opencode",
            ["provider/model", str(sandbox.prompt())],
            env=sandbox.environment(PITWALL_AGENTS_UNRESTRICTED="1"),
        )
        assert completed.returncode == 127
        (run_dir,) = sandbox.run_directories()
        record, reason = timing.read_timing(run_dir)
        assert reason is None and record is not None
        phases = record["phasesMs"]
        assert type(phases["resolution"]) is int and phases["resolution"] >= 0
        assert type(phases["persistence"]) is int and phases["persistence"] >= 0
        for unexecuted in ("workspace", "harnessRuntime", "postprocess", "verification"):
            assert phases[unexecuted] is None, unexecuted
        finished = sandbox.ledger_records()[-1]
        assert finished["event"] == "finished"
        assert type(finished["wall_ms"]) is int and finished["wall_ms"] >= 0
    finally:
        sandbox.cleanup()

    # 4. Unreadable prompt early finish (exit 66)
    sandbox = ShimSandbox()
    try:
        sandbox.install_harness("codex")
        completed = sandbox.run(
            "codex",
            [str(sandbox.root / "missing-prompt.md")],
            env=sandbox.environment(PITWALL_AGENTS_UNRESTRICTED="1"),
        )
        assert completed.returncode == 66
        (run_dir,) = sandbox.run_directories()
        record, reason = timing.read_timing(run_dir)
        assert reason is None and record is not None
        phases = record["phasesMs"]
        assert type(phases["resolution"]) is int and phases["resolution"] >= 0
        assert type(phases["persistence"]) is int and phases["persistence"] >= 0
        for unexecuted in ("workspace", "harnessRuntime", "postprocess", "verification"):
            assert phases[unexecuted] is None, unexecuted
    finally:
        sandbox.cleanup()

    # 5. Active rest early finish (check_rest -> preflight_failed)
    sandbox = ShimSandbox()
    try:
        sandbox.install_harness("codex")
        env = sandbox.environment(PITWALL_AGENTS_UNRESTRICTED="1")
        subject = rests.subject_for(
            harness="codex",
            model="codex-default",
            endpoint=None,
            env=env,
            home=sandbox.home,
        )
        now = datetime.now(UTC)
        rests.record_failure(
            env,
            subject,
            Failure("rate", None, "429 rate limited"),
            now=now,
            started_at=now - timedelta(seconds=1),
            dispatch_id=str(uuid.uuid4()),
            harness="codex",
            route=None,
        )
        completed = sandbox.run("codex", [str(sandbox.prompt())], env=env)
        assert completed.returncode == rests.REST_EXIT
        (run_dir,) = sandbox.run_directories()
        record, reason = timing.read_timing(run_dir)
        assert reason is None and record is not None
        phases = record["phasesMs"]
        assert type(phases["resolution"]) is int and phases["resolution"] >= 0
        assert type(phases["persistence"]) is int and phases["persistence"] >= 0
        for unexecuted in ("workspace", "harnessRuntime", "postprocess", "verification"):
            assert phases[unexecuted] is None, unexecuted
    finally:
        sandbox.cleanup()


def test_timeout_and_cancellation_write_valid_timing_records(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sandbox = ShimSandbox()
    try:
        sandbox.install_harness("codex")
        prompt = sandbox.prompt("timeout test\n")

        def timed_out_process(argv: Any, **kwargs: Any) -> ProcessResult:
            del argv
            kwargs["stdout_path"].write_bytes(b"")
            kwargs["stderr_path"].write_bytes(b"")
            return ProcessResult(
                exit_code=124,
                signal=15,
                timed_out=True,
                cancelled=False,
                wall_ms=1000,
                stdout_bytes=0,
                stderr_bytes=0,
            )

        monkeypatch.setattr(dispatch, "run_process", timed_out_process)
        code, _stdout, stderr = _in_process_dispatch(
            "codex",
            [str(prompt)],
            environ=sandbox.environment(),
        )
        assert code == 124, stderr
        (run_dir,) = sandbox.run_directories()
        record, reason = timing.read_timing(run_dir)
        assert reason is None and record is not None
        assert record["phasesMs"]["harnessRuntime"] == 1000
        assert record["phasesMs"]["verification"] is None
    finally:
        sandbox.cleanup()

    sandbox = ShimSandbox()
    try:
        sandbox.install_harness("codex")
        prompt = sandbox.prompt("cancel test\n")

        def cancelled_process(argv: Any, **kwargs: Any) -> ProcessResult:
            del argv
            kwargs["stdout_path"].write_bytes(b"")
            kwargs["stderr_path"].write_bytes(b"")
            return ProcessResult(
                exit_code=130,
                signal=2,
                timed_out=False,
                cancelled=True,
                wall_ms=250,
                stdout_bytes=0,
                stderr_bytes=0,
            )

        monkeypatch.setattr(dispatch, "run_process", cancelled_process)
        code, _stdout, stderr = _in_process_dispatch(
            "codex",
            [str(prompt)],
            environ=sandbox.environment(),
        )
        assert code == 130, stderr
        (run_dir,) = sandbox.run_directories()
        record, reason = timing.read_timing(run_dir)
        assert reason is None and record is not None
        assert record["phasesMs"]["harnessRuntime"] == 250
        assert record["phasesMs"]["verification"] is None
    finally:
        sandbox.cleanup()


def test_queued_at_computes_queue_wait_and_malformed_is_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entry_wall = datetime(2026, 12, 13, 14, 0, 1, 500_000, tzinfo=UTC)
    finish_wall = entry_wall + timedelta(milliseconds=40)
    monkeypatch.setattr(dispatch, "_wall_now", lambda: finish_wall)

    sandbox = ShimSandbox()
    try:
        sandbox.install_harness("codex")
        prompt = sandbox.prompt("queued prompt\n")
        env = sandbox.environment(
            PITWALL_AGENTS_QUEUED_AT="2026-12-13T14:00:00.000Z",
            PITWALL_AGENTS_QUEUE_TASK_ID="T-042",
        )
        code, _stdout, stderr = _in_process_dispatch(
            "codex",
            [str(prompt)],
            environ=env,
            wall_started_at=entry_wall,
        )
        assert code == 0, stderr
        (run_dir,) = sandbox.run_directories()
        record, reason = timing.read_timing(run_dir)
        assert reason is None and record is not None
        assert record["phasesMs"]["queueWait"] == 1500
        assert "queueWait" not in record["unmeasured"]
        assert record["queueTaskId"] == "T-042"
        # Queue env vars must not leak into the child harness environment.
        captured_env = sandbox.captured_env()
        assert "PITWALL_AGENTS_QUEUED_AT" not in captured_env
        assert "PITWALL_AGENTS_QUEUE_TASK_ID" not in captured_env
    finally:
        sandbox.cleanup()

    for bad_value in ("not-a-timestamp", "2026-12-13T14:00:00", ""):
        sandbox = ShimSandbox()
        try:
            sandbox.install_harness("codex")
            env = sandbox.environment(PITWALL_AGENTS_QUEUED_AT=bad_value)
            code, _stdout, stderr = _in_process_dispatch(
                "codex",
                [str(sandbox.prompt())],
                environ=env,
                wall_started_at=entry_wall,
            )
            assert code == 0, stderr
            (run_dir,) = sandbox.run_directories()
            record, reason = timing.read_timing(run_dir)
            assert reason is None and record is not None
            assert record["phasesMs"]["queueWait"] is None, bad_value
            assert "queueWait" in record["unmeasured"], bad_value
        finally:
            sandbox.cleanup()


def test_pause_then_resume_merges_timing_record(monkeypatch: pytest.MonkeyPatch) -> None:
    sandbox = ShimSandbox()
    try:
        target = sandbox.bin / "codex"
        target.write_text(RESUME_FAKE_HARNESS.format(runtime=str(ROOT / "src")), encoding="utf-8")
        target.chmod(0o755)

        dispatch_id = str(uuid.uuid4())
        t0 = datetime(2026, 12, 13, 15, 0, 0, tzinfo=UTC)
        t1 = t0 + timedelta(milliseconds=120)
        t2 = t1 + timedelta(milliseconds=2500)  # 2.5s paused waiting on operator answer
        t3 = t2 + timedelta(milliseconds=150)

        fake_clock_1 = FakeNsClock(start_ns=1_000_000_000)
        clock_1 = timing.PhaseClock(clock=fake_clock_1)

        monkeypatch.setattr(dispatch, "_wall_now", lambda: t1)
        monkeypatch.setattr(timing, "process_age_ms", lambda: 12)

        def run_without_wall(argv: Any, **kwargs: Any) -> ProcessResult:
            # Pin harness wall so otherMs is the unphased fake-clock remainder.
            return replace(run_process(argv, **kwargs), wall_ms=0)

        monkeypatch.setattr(dispatch, "run_process", run_without_wall)

        env_pause = sandbox.environment(
            PITWALL_AGENTS_DISPATCH_ID=dispatch_id,
            PITWALL_AGENTS_ASK_SUPPORT="1",
            PITWALL_AGENTS_QUEUE_TASK_ID="T-099",
            PITWALL_AGENTS_WORKFLOW_ID="wf-resume",
            PITWALL_AGENTS_TASK_ID="task-resume",
            PITWALL_AGENTS_QUEUED_AT="2026-12-13T14:59:59.200Z",
            FAKE_RESUME_MODE="ask",
            CAPTURE_FILE=str(sandbox.root / "captured.json"),
        )
        orig_finish = dispatch._LegacyDispatch.finish

        def advance_before_finish_1(self_: Any) -> int:
            fake_clock_1.advance_ms(120)
            return orig_finish(self_)

        monkeypatch.setattr(dispatch._LegacyDispatch, "finish", advance_before_finish_1)
        code_1, _stdout_1, stderr_1 = _in_process_dispatch(
            "codex",
            [str(sandbox.prompt())],
            environ=env_pause,
            clock=clock_1,
            wall_started_at=t0,
        )
        assert code_1 == 75, stderr_1

        run_dir = sandbox.state / "pitwall" / "agents" / "runs" / dispatch_id
        first_record, reason_1 = timing.read_timing(run_dir)
        assert reason_1 is None and first_record is not None
        assert first_record["wallStartedAt"] == "2026-12-13T15:00:00.000Z"
        assert first_record["wallFinishedAt"] == "2026-12-13T15:00:00.120Z"
        assert first_record["phasesMs"]["channelWait"] is None
        assert first_record["phasesMs"]["queueWait"] == 800
        assert first_record["phasesMs"]["cliStartup"] == 12
        assert first_record["endToEndMs"] == 120

        # Answer the pending ask while paused.
        Mailbox(run_dir, dispatch_id).write_answer(
            "0001", choice="a", answered_by="operator", note="proceed"
        )

        # Resume in a second process context at t2 (2.5s after t1), finishing at t3.
        fake_clock_2 = FakeNsClock(start_ns=9_000_000_000)
        clock_2 = timing.PhaseClock(clock=fake_clock_2)
        monkeypatch.setattr(dispatch, "_wall_now", lambda: t3)
        monkeypatch.setattr(timing, "process_age_ms", lambda: 15)

        def advance_before_finish_2(self_: Any) -> int:
            fake_clock_2.advance_ms(150)
            return orig_finish(self_)

        monkeypatch.setattr(dispatch._LegacyDispatch, "finish", advance_before_finish_2)

        # Deliberately omit queue/workflow env vars on resume to prove prior correlation is kept.
        env_resume = sandbox.environment(
            FAKE_RESUME_MODE="done",
            CAPTURE_FILE=str(sandbox.root / "captured.json"),
        )
        code_2, _stdout_2, stderr_2 = _in_process_resume(
            dispatch_id,
            environ=env_resume,
            clock=clock_2,
            wall_started_at=t2,
        )
        assert code_2 == 0, stderr_2

        merged, reason_2 = timing.read_timing(run_dir)
        assert reason_2 is None and merged is not None
        timing.validate_timing(merged)

        assert merged["dispatchId"] == dispatch_id
        assert merged["wallStartedAt"] == first_record["wallStartedAt"]
        assert merged["wallFinishedAt"] == "2026-12-13T15:00:02.770Z"
        assert merged["phasesMs"]["channelWait"] == 2500
        assert merged["phasesMs"]["channelWait"] > 0
        assert merged["phasesMs"]["queueWait"] == 800
        assert merged["phasesMs"]["cliStartup"] == 27
        assert merged["phasesMs"]["verification"] is None
        assert "verification" in merged["unmeasured"]
        assert "channelWait" not in merged["unmeasured"]
        # Pause gap is part of dispatch entry to terminal persistence (R16).
        pause_gap_ms = 2500
        assert merged["endToEndMs"] == first_record["endToEndMs"] + pause_gap_ms + 150
        in_process = _in_process_phase_sum(merged)
        assert merged["endToEndMs"] >= in_process
        assert merged["otherMs"] == merged["endToEndMs"] - in_process
        assert merged["otherMs"] == first_record["endToEndMs"] + 150
        assert merged["phasesMs"]["harnessRuntime"] >= first_record["phasesMs"]["harnessRuntime"]
        assert merged["attempt"] == 2
        assert merged["workflowId"] == "wf-resume"
        assert merged["taskId"] == "task-resume"
        assert merged["queueTaskId"] == "T-099"
    finally:
        sandbox.cleanup()


def test_pause_then_resume_subprocess_cli_entry_merges_timing() -> None:
    sandbox = ShimSandbox()
    try:
        target = sandbox.bin / "codex"
        target.write_text(RESUME_FAKE_HARNESS.format(runtime=str(ROOT / "src")), encoding="utf-8")
        target.chmod(0o755)
        dispatch_id = str(uuid.uuid4())
        base_env = sandbox.environment(
            PITWALL_AGENTS_DISPATCH_ID=dispatch_id,
            PITWALL_AGENTS_ASK_SUPPORT="1",
            CAPTURE_FILE=str(sandbox.root / "captured.json"),
        )
        paused = subprocess.run(
            [str(PITWALL), "agents", "dispatch", "codex", str(sandbox.prompt())],
            capture_output=True,
            env={**base_env, "FAKE_RESUME_MODE": "ask"},
            check=False,
        )
        assert paused.returncode == 75, paused.stderr.decode(errors="replace")
        run_dir = sandbox.state / "pitwall" / "agents" / "runs" / dispatch_id
        first, first_reason = timing.read_timing(run_dir)
        assert first_reason is None and first is not None

        Mailbox(run_dir, dispatch_id).write_answer("0001", choice="a", answered_by="operator")
        resumed = subprocess.run(
            [str(PITWALL), "agents", "runs", "resume", dispatch_id],
            capture_output=True,
            env={**base_env, "FAKE_RESUME_MODE": "done"},
            check=False,
        )
        assert resumed.returncode == 0, resumed.stderr.decode(errors="replace")
        merged, merged_reason = timing.read_timing(run_dir)
        assert merged_reason is None and merged is not None
        assert merged["wallStartedAt"] == first["wallStartedAt"]
        assert merged["phasesMs"]["channelWait"] is not None
        assert merged["phasesMs"]["channelWait"] > 0
        assert merged["endToEndMs"] >= first["endToEndMs"]
    finally:
        sandbox.cleanup()


def test_timing_write_failure_leaves_outputs_byte_identical(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixed_dispatch_id = "11111111-1111-4111-8111-111111111111"
    fixed_wall = datetime(2026, 12, 13, 16, 0, 0, tzinfo=UTC)
    fixed_utc = "2026-12-13T16:00:00.000Z"
    fixed_legacy_ts = "2026-12-13T16:00:00"

    monkeypatch.setattr(dispatch, "_wall_now", lambda: fixed_wall)
    monkeypatch.setattr(dispatch, "utc_now", lambda: fixed_utc)
    monkeypatch.setattr(run_store, "utc_now", lambda: fixed_utc)
    monkeypatch.setattr(dispatch, "_legacy_timestamp", lambda: fixed_legacy_ts)
    monkeypatch.setattr(timing, "process_age_ms", lambda: 10)

    def deterministic_run_process(argv: Any, **kwargs: Any) -> ProcessResult:
        del argv
        kwargs["stdout_path"].write_bytes(b"stable answer\n")
        kwargs["stderr_path"].write_bytes(b"")
        return ProcessResult(
            exit_code=0,
            signal=None,
            timed_out=False,
            cancelled=False,
            wall_ms=42,
            stdout_bytes=14,
            stderr_bytes=0,
        )

    monkeypatch.setattr(dispatch, "run_process", deterministic_run_process)

    def run_once(*, fail_timing: bool) -> dict[str, Any]:
        sandbox = ShimSandbox()
        try:
            sandbox.install_harness("codex")
            prompt = sandbox.prompt("identical prompt\n")
            env = sandbox.environment(
                PITWALL_AGENTS_DISPATCH_ID=fixed_dispatch_id,
                PITWALL_AGENTS_SESSION="claude:fixed-session",
                SHIM_RESULT="1",
            )
            fake_ns = FakeNsClock(start_ns=2_000_000_000)
            clock = timing.PhaseClock(clock=fake_ns)
            if fail_timing:

                def boom(run_dir: Path, record: Any) -> None:
                    del run_dir, record
                    raise OSError("sensitive /secret/path disk full")

                monkeypatch.setattr(timing, "write_timing", boom)

            code, stdout, stderr = _in_process_dispatch(
                "codex",
                [str(prompt)],
                environ=env,
                clock=clock,
                wall_started_at=fixed_wall,
            )
            (run_dir,) = sandbox.run_directories()
            # Normalize temp sandbox paths inside result.json artifacts for comparison.
            result_raw = (
                (run_dir / "result.json")
                .read_bytes()
                .replace(str(sandbox.root).encode("utf-8"), b"<SANDBOX>")
            )
            ledger_raw = sandbox.ledger.read_bytes()
            events = [
                json.loads(line)
                for line in (run_dir / "events.jsonl").read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            has_timing = (run_dir / timing.FILE_NAME).exists()
            return {
                "code": code,
                "stdout": stdout,
                "stderr": stderr,
                "result": result_raw,
                "ledger": ledger_raw,
                "events": events,
                "has_timing": has_timing,
            }
        finally:
            sandbox.cleanup()

    control = run_once(fail_timing=False)
    failed = run_once(fail_timing=True)

    assert control["has_timing"] is True
    assert failed["has_timing"] is False

    assert failed["code"] == control["code"] == 0
    assert failed["stdout"] == control["stdout"]
    assert failed["stderr"] == control["stderr"]
    assert failed["result"] == control["result"]
    assert failed["ledger"] == control["ledger"]

    timing_errors = [event for event in failed["events"] if event["event"] == "timing.error"]
    assert len(timing_errors) == 1
    assert timing_errors[0]["data"] == {"errorType": "OSError"}
    assert "secret" not in json.dumps(timing_errors[0])


def test_group_context_and_correlation_populate_timing_record() -> None:
    sandbox = ShimSandbox()
    try:
        sandbox.install_harness("codex")
        parent_id = str(uuid.uuid4())
        group_context = {
            "name": "coding-fast",
            "member": "glm@opencode",
            "position": 2,
            "skipped": [],
            "attempts": [
                {
                    "route": "kimi@opencode",
                    "dispatchId": str(uuid.uuid4()),
                    "exitCode": 1,
                    "failureKind": "rate",
                }
            ],
        }
        env = sandbox.environment(
            PITWALL_AGENTS_GROUP_CONTEXT=json.dumps(group_context),
            PITWALL_AGENTS_WORKFLOW_ID="wf-123",
            PITWALL_AGENTS_TASK_ID="task-abc",
            PITWALL_AGENTS_QUEUE_TASK_ID="T-007",
            PITWALL_AGENTS_CHANNEL_DISPATCH_ID=parent_id,
            PITWALL_AGENTS_UNRESTRICTED="1",
        )
        completed = sandbox.run("codex", [str(sandbox.prompt())], env=env)
        assert completed.returncode == 0, completed.stderr.decode(errors="replace")
        (run_dir,) = sandbox.run_directories()
        record, reason = timing.read_timing(run_dir)
        assert reason is None and record is not None
        timing.validate_timing(record)

        assert record["group"] == "coding-fast"
        assert record["attempt"] == 2
        assert record["workflowId"] == "wf-123"
        assert record["taskId"] == "task-abc"
        assert record["queueTaskId"] == "T-007"
        assert record["parentDispatchId"] == parent_id
    finally:
        sandbox.cleanup()


def _git_repository(sandbox: ShimSandbox) -> Path:
    """The isolated git repo helper from test_dispatch_rests.

    Loaded by module name so mypy does not follow that module. A static import
    pulls tests that are not strict-clean into this file's typecheck.
    """
    module = importlib.import_module("tests.agents.test_dispatch_rests")
    repository = module.git_repository(sandbox)
    assert isinstance(repository, Path)
    return repository


def _capture_profile_dispatch(argv: list[str], env: dict[str, str]) -> tuple[int, str]:
    stdout_capture = _CaptureStdout()
    stderr_capture = io.StringIO()
    with (
        contextlib.redirect_stdout(stdout_capture),
        contextlib.redirect_stderr(stderr_capture),
    ):
        code = profiles_resolve.dispatch_profile(argv, environ=env)
    return code, stderr_capture.getvalue()


def _controllable_phase_clock(monkeypatch: pytest.MonkeyPatch, state: dict[str, int]) -> None:
    """Phase clocks created during dispatch read one controllable monotonic clock."""

    def fake_ns() -> int:
        return state["ns"]

    # Bind the base before the patch so Wrapped stays a real PhaseClock subclass
    # that mypy can see. Subclassing the name `real` is not a statically known base.
    real_cls: type[timing.PhaseClock] = timing.PhaseClock

    class Wrapped(timing.PhaseClock):
        def __init__(self, clock: Any = None) -> None:
            super().__init__(clock=fake_ns if clock is None else clock)

    assert Wrapped.__bases__ == (real_cls,)
    monkeypatch.setattr(timing, "PhaseClock", Wrapped)


def test_pre_dispatch_route_work_is_resolution_not_cli_startup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sandbox = ShimSandbox()
    try:
        sandbox.install_harness("qwen")
        sandbox.write_routes(
            {
                "schemaVersion": 1,
                "defaults": {"harness": "opencode", "endpointHarness": "qwen"},
                "endpoints": {
                    "local-ep": {
                        "baseUrl": "http://127.0.0.1:8000/v1",
                        "apiKeyEnv": "ROUTE_LOCAL_KEY",
                    },
                },
                "models": {
                    "local-b": {
                        "model": "qwen3-coder",
                        "harness": "qwen",
                        "endpoint": "local-ep",
                    },
                },
            }
        )
        state = {"ns": 5_000_000_000}
        _controllable_phase_clock(monkeypatch, state)
        ages = {"n": 0}

        def fake_age() -> int:
            ages["n"] += 1
            return 40 if ages["n"] == 1 else 9_000

        monkeypatch.setattr(timing, "process_age_ms", fake_age)
        orig_resolve = profiles_resolve.resolve_profile

        def slow_resolve(*args: Any, **kwargs: Any) -> Any:
            state["ns"] += 300 * 1_000_000
            return orig_resolve(*args, **kwargs)

        def slow_heal(*args: Any, **kwargs: Any) -> tuple[Any, bool]:
            state["ns"] += 120 * 1_000_000
            return args[2], False

        @contextlib.contextmanager
        def slow_slot(*args: Any, **kwargs: Any) -> Any:
            state["ns"] += 250 * 1_000_000
            yield

        def run_without_wall(argv: Any, **kwargs: Any) -> ProcessResult:
            # Real harness wall must not outrun the fake clock's endToEndMs.
            return replace(run_process(argv, **kwargs), wall_ms=0)

        monkeypatch.setattr(dispatch, "run_process", run_without_wall)
        monkeypatch.setattr(profiles_resolve, "resolve_profile", slow_resolve)
        monkeypatch.setattr(profiles_resolve, "_needs_self_heal", lambda entry, now=None: True)
        monkeypatch.setattr(profiles_resolve, "_self_heal", slow_heal)
        monkeypatch.setattr(
            profiles_resolve,
            "_model_studio_preflight",
            lambda resolved, env: ("slot-ep", {"concurrency": 2}),
        )
        monkeypatch.setattr(endpoint_slots, "acquire_slot", slow_slot)

        code, stderr = _capture_profile_dispatch(
            ["local-b", str(sandbox.prompt("resolution clock\n"))],
            sandbox.environment(ROUTE_LOCAL_KEY="sk-local"),
        )
        assert code == 0, stderr
        (run_dir,) = sandbox.run_directories()
        record, reason = timing.read_timing(run_dir)
        assert reason is None and record is not None
        phases = record["phasesMs"]
        # Self-heal (120) + route resolve (300) + slot wait (250) are resolution,
        # and cliStartup stays the stamp from dispatch entry.
        assert phases["cliStartup"] == 40
        assert phases["resolution"] >= 670
        assert record["endToEndMs"] >= phases["resolution"]
        assert record["endToEndMs"] >= _in_process_phase_sum(record)
    finally:
        sandbox.cleanup()


def test_group_failover_clock_and_resources_cover_only_the_attempt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sandbox = ShimSandbox()
    try:
        sandbox.install_harness("qwen")
        sandbox.write_routes(
            {
                "schemaVersion": 1,
                "defaults": {"harness": "opencode", "endpointHarness": "qwen"},
                "endpoints": {
                    "ea": {"baseUrl": "http://gpu-1:8000/v1", "apiKeyEnv": "ROUTE_A_KEY"},
                    "eb": {"baseUrl": "http://gpu-2:8000/v1", "apiKeyEnv": "ROUTE_B_KEY"},
                },
                "models": {
                    "a": {
                        "model": "meta-models/Muse-Glimmer-30B",
                        "endpoint": "ea",
                        "env": {"FAKE_STDOUT": F1_CODEX, "FAKE_EXIT": "1"},
                    },
                    "b": {
                        "model": "meta-models/Muse-Glimmer-30B",
                        "endpoint": "eb",
                    },
                },
                "groups": {"cheap-read": {"members": ["a", "b"]}},
            }
        )
        repo = _git_repository(sandbox)
        base = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
        monkeypatch.chdir(repo)
        ages = {"n": 0}

        def fake_age() -> int:
            ages["n"] += 1
            return 80 if ages["n"] == 1 else 8_000

        cell = {
            "cpuUserMs": 10,
            "cpuSystemMs": 1,
            "childCpuUserMs": 0,
            "childCpuSystemMs": 0,
            "peakRssKiB": 100,
            "childPeakRssKiB": 50,
        }

        def fake_snapshot() -> dict[str, int]:
            return dict(cell)

        calls = {"n": 0}

        def bump_rusage(argv: Any, **kwargs: Any) -> ProcessResult:
            calls["n"] += 1
            if calls["n"] == 1:
                cell.update(
                    cpuUserMs=400,
                    cpuSystemMs=40,
                    childCpuUserMs=200,
                    childCpuSystemMs=20,
                    peakRssKiB=1_000,
                    childPeakRssKiB=800,
                )
            else:
                cell.update(
                    cpuUserMs=450,
                    cpuSystemMs=55,
                    childCpuUserMs=260,
                    childCpuSystemMs=30,
                    peakRssKiB=1_000,
                    childPeakRssKiB=900,
                )
            return run_process(argv, **kwargs)

        monkeypatch.setattr(timing, "process_age_ms", fake_age)
        monkeypatch.setattr(timing, "resource_snapshot", fake_snapshot)
        monkeypatch.setattr(dispatch, "run_process", bump_rusage)

        env = sandbox.environment(
            ROUTE_A_KEY="sk-a",
            ROUTE_B_KEY="sk-b",
            PITWALL_AGENTS_REPLAY_BASE=base,
        )
        code, stderr = _capture_profile_dispatch(
            [
                "cheap-read",
                str(sandbox.prompt("group clock\n")),
                "--routing-task-mode=read",
                "--routing-workspace=isolated",
                f"--routing-base={base}",
            ],
            env,
        )
        assert code == 0, stderr
        runs = sandbox.run_directories()
        assert len(runs) == 2, runs
        records = []
        for run in runs:
            record, reason = timing.read_timing(run)
            assert reason is None and record is not None
            records.append(record)
        records.sort(key=lambda item: int(item["attempt"]))
        first, second = records
        # The entry stamp is shared. The earlier member's runtime is not
        # recomputed into the next member's cliStartup.
        assert first["phasesMs"]["cliStartup"] == 80
        assert second["phasesMs"]["cliStartup"] == 80
        assert second["endToEndMs"] < first["endToEndMs"] + second["phasesMs"]["cliStartup"]
        # Rusage is the delta for that attempt, not the process cumulative.
        assert second["resources"]["cpuUserMs"] == 50
        assert second["resources"]["cpuSystemMs"] == 15
        assert second["resources"]["childCpuUserMs"] == 60
        assert second["resources"]["childCpuSystemMs"] == 10
        assert second["resources"]["peakRssKiB"] == 0
        assert second["resources"]["childPeakRssKiB"] == 100
        assert first["resources"]["cpuUserMs"] == 390
        assert first["resources"]["childCpuUserMs"] == 200
    finally:
        sandbox.cleanup()
