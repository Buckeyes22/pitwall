"""Unit tests for pitwall.agents.timing."""

from __future__ import annotations

import copy
import json
import subprocess
import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from pitwall.agents import timing
from pitwall.agents.timing import (
    FILE_NAME,
    PHASES,
    PRE_ENTRY_PHASES,
    SCHEMA_VERSION,
    PhaseClock,
    TimingError,
    _maxrss_kib,
    aggregate,
    artifact_sizes,
    build_record,
    process_age_ms,
    read_timing,
    resource_snapshot,
    validate_timing,
    write_timing,
)


class FakeClock:
    def __init__(self, start_ns: int = 1_000_000_000) -> None:
        self.now_ns = start_ns

    def __call__(self) -> int:
        return self.now_ns

    def advance_ns(self, delta_ns: int) -> None:
        self.now_ns += delta_ns

    def advance_ms(self, delta_ms: int) -> None:
        self.now_ns += delta_ms * 1_000_000


def _sample_record(
    *,
    dispatch_id: str | None = None,
    started: datetime | None = None,
    finished: datetime | None = None,
    end_to_end_ms: int = 2500,
    phases: dict[str, int] | None = None,
) -> dict[str, Any]:
    fake = FakeClock()
    clock = PhaseClock(clock=fake)
    for phase, ms in (phases or {"resolution": 100, "harnessRuntime": 2000}).items():
        clock.add(phase, ms)
    t0 = started or datetime(2026, 12, 13, 10, 0, 0, tzinfo=UTC)
    t1 = finished or (t0 + timedelta(milliseconds=end_to_end_ms))
    return build_record(
        clock=clock,
        dispatch_id=dispatch_id or str(uuid.uuid4()),
        wall_started_at=t0,
        wall_finished_at=t1,
        end_to_end_ms=end_to_end_ms,
        correlation={
            "workflowId": "wf-1",
            "taskId": "task-1",
            "group": "grp-a",
            "attempt": 1,
            "queueTaskId": None,
            "parentDispatchId": None,
        },
        resources={
            "cpuUserMs": 12,
            "cpuSystemMs": 3,
            "childCpuUserMs": 500,
            "childCpuSystemMs": 40,
            "peakRssKiB": 32768,
            "childPeakRssKiB": 65536,
        },
        run_dir_bytes=1024,
        artifact_bytes={"run.json": 512, "stdout.log": 512},
    )


def test_phase_clock_sub_ms_multi_s_repeated_and_unmeasured() -> None:
    fake = FakeClock(start_ns=10_000_000)
    clock = PhaseClock(clock=fake)
    assert clock.entry_ns == 10_000_000
    assert clock.elapsed_ms() == 0

    # Sub-millisecond phase rounds down to 0, not None.
    with clock.measure("resolution"):
        fake.advance_ns(750_000)
    assert clock.ms("resolution") == 0

    # Multi-second phase.
    clock.begin("harnessRuntime")
    fake.advance_ns(2_345_999_999)
    span_ms = clock.end("harnessRuntime")
    assert span_ms == 2345
    assert clock.ms("harnessRuntime") == 2345

    # Repeated channelWait measurements are summed (in ns, then floored to ms).
    with clock.measure("channelWait"):
        fake.advance_ns(600_000)  # 0.6 ms
    with clock.measure("channelWait"):
        fake.advance_ns(600_000)  # 0.6 ms -> total 1.2 ms -> 1 ms
    assert clock.ms("channelWait") == 1

    # Externally added phase.
    clock.add("queueWait", 42)
    assert clock.ms("queueWait") == 42

    # Unmeasured phase stays None, not 0.
    assert clock.ms("verification") is None
    assert clock.ms("workspace") is None

    # Elapsed ms since entry.
    assert clock.elapsed_ms() == (fake.now_ns - 10_000_000) // 1_000_000


def test_phase_clock_end_without_begin_raises() -> None:
    clock = PhaseClock(clock=FakeClock())
    with pytest.raises(ValueError, match="not begun"):
        clock.end("resolution")


def test_phase_clock_double_begin_and_unknown_phase_raise() -> None:
    clock = PhaseClock(clock=FakeClock())
    clock.begin("resolution")
    with pytest.raises(ValueError, match="already active"):
        clock.begin("resolution")
    clock.end("resolution")

    with pytest.raises(ValueError, match="unknown phase"):
        clock.begin("bogus")
    with pytest.raises(ValueError, match="unknown phase"):
        clock.ms("bogus")
    with pytest.raises(ValueError, match="non-negative int"):
        clock.add("resolution", -1)
    with pytest.raises(ValueError, match="non-negative int"):
        clock.add("resolution", True)


def test_process_age_ms_fixture_and_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(timing.sys, "platform", "linux")
    # Field 1: pid, Field 2: ((a) b (c)), Fields 3..21: 19 placeholders, Field 22: starttime=1000
    after_comm = ["S"] + ["0"] * 18 + ["1000"] + ["0"] * 5
    stat_line = f"12345 ((a) b (c)) {' '.join(after_comm)}\n"
    # starttime = 1000 ticks @ 100 Hz = 10.0s; uptime = 12.345s -> age = 2345 ms
    assert process_age_ms(proc_stat=stat_line, uptime_s=12.345, clk_tck=100) == 2345

    # Garbage input -> None.
    assert process_age_ms(proc_stat="not a stat line", uptime_s=12.0, clk_tck=100) is None
    assert process_age_ms(proc_stat="1 (a) S 1 2 3", uptime_s=12.0, clk_tck=100) is None
    assert (
        process_age_ms(
            proc_stat=f"1 (a) {' '.join(['S'] + ['0'] * 18 + ['notanint'])}",
            uptime_s=12.0,
            clk_tck=100,
        )
        is None
    )

    # Non-Linux path -> None.
    monkeypatch.setattr(timing.sys, "platform", "darwin")
    assert process_age_ms(proc_stat=stat_line, uptime_s=12.345, clk_tck=100) is None


def test_maxrss_kib_linux_vs_darwin() -> None:
    assert _maxrss_kib(4096, "linux") == 4096
    assert _maxrss_kib(4096 * 1024, "darwin") == 4096
    assert _maxrss_kib(1500, "darwin") == 1


def test_resource_snapshot_keys() -> None:
    snap = resource_snapshot()
    assert set(snap) == {
        "cpuUserMs",
        "cpuSystemMs",
        "childCpuUserMs",
        "childCpuSystemMs",
        "peakRssKiB",
        "childPeakRssKiB",
    }
    for value in snap.values():
        assert value is None or (type(value) is int and value >= 0)


def test_artifact_sizes_nested_symlink_and_excludes_timing_json(tmp_path: Path) -> None:
    (tmp_path / "run.json").write_bytes(b"12345")
    (tmp_path / "stdout.log").write_bytes(b"abcdefghij")
    (tmp_path / FILE_NAME).write_bytes(b"should-be-excluded-1234567890")

    nested = tmp_path / "mailbox" / "inbox"
    nested.mkdir(parents=True)
    (nested / "ask.json").write_bytes(b"xyz")

    outside = tmp_path.parent / "outside_target.txt"
    outside.write_bytes(b"X" * 1000)
    (tmp_path / "link.txt").symlink_to(outside)

    outside_dir = tmp_path.parent / "outside_dir"
    outside_dir.mkdir(exist_ok=True)
    (outside_dir / "big.bin").write_bytes(b"Y" * 2000)
    (tmp_path / "link_dir").symlink_to(outside_dir)

    total, top_level = artifact_sizes(tmp_path)
    assert total == 5 + 10 + 3
    assert top_level == {"run.json": 5, "stdout.log": 10}
    assert FILE_NAME not in top_level
    assert "link.txt" not in top_level


def test_build_record_and_validate_round_trip_with_pre_entry_phases() -> None:
    record = _sample_record(
        end_to_end_ms=2500,
        phases={
            "queueWait": 5000,
            "cliStartup": 150,
            "resolution": 100,
            "harnessRuntime": 2000,
        },
    )
    assert record["schemaVersion"] == SCHEMA_VERSION
    assert record["wallStartedAt"].endswith("Z")
    assert record["wallFinishedAt"].endswith("Z")
    # Pre-entry phases (queueWait, cliStartup) are excluded from otherMs calculation.
    assert set(PRE_ENTRY_PHASES) == {"queueWait", "cliStartup"}
    assert record["otherMs"] == 2500 - (100 + 2000)
    assert record["unmeasured"] == sorted(
        p for p in PHASES if p not in {"queueWait", "cliStartup", "resolution", "harnessRuntime"}
    )
    validate_timing(record)


@pytest.mark.parametrize(
    "mutator",
    [
        lambda d: d.__setitem__("extraKey", 1),
        lambda d: d.pop("otherMs"),
        lambda d: d.__setitem__("endToEndMs", True),
        lambda d: d.__setitem__("endToEndMs", -1),
        lambda d: d["phasesMs"].__setitem__("resolution", False),
        lambda d: d["phasesMs"].__setitem__("resolution", -5),
        lambda d: d.__setitem__("wallFinishedAt", "2026-12-13T09:59:59.000Z"),
        lambda d: d.__setitem__("dispatchId", "not-a-uuid"),
        lambda d: d.__setitem__("unmeasured", []),
        lambda d: d.__setitem__("schemaVersion", 2),
        lambda d: d["resources"].__setitem__("cpuUserMs", True),
    ],
)
def test_validate_timing_rejects_invalid_records(mutator: Any) -> None:
    doc = copy.deepcopy(_sample_record())
    mutator(doc)
    with pytest.raises(TimingError):
        validate_timing(doc)


def test_write_and_read_timing_round_trip_and_error_reasons(tmp_path: Path) -> None:
    # Missing
    rec, reason = read_timing(tmp_path)
    assert rec is None
    assert reason == "missing"

    # Valid round trip
    valid = _sample_record()
    write_timing(tmp_path, valid)
    rec, reason = read_timing(tmp_path)
    assert reason is None
    assert rec == valid

    # Invalid JSON -> unreadable
    (tmp_path / FILE_NAME).write_text("{broken json", encoding="utf-8")
    rec, reason = read_timing(tmp_path)
    assert rec is None
    assert reason == "unreadable"

    # Directory named timing.json -> unreadable
    (tmp_path / FILE_NAME).unlink()
    (tmp_path / FILE_NAME).mkdir()
    rec, reason = read_timing(tmp_path)
    assert rec is None
    assert reason == "unreadable"

    # Structurally valid JSON but fails contract -> invalid: <detail>
    (tmp_path / FILE_NAME).rmdir()
    bad = copy.deepcopy(valid)
    bad["endToEndMs"] = -10
    (tmp_path / FILE_NAME).write_text(json.dumps(bad), encoding="utf-8")
    rec, reason = read_timing(tmp_path)
    assert rec is None
    assert reason is not None
    assert reason.startswith("invalid: ")


def test_aggregate_overlapping_parallel_attempts() -> None:
    t0 = datetime(2026, 12, 13, 10, 0, 0, tzinfo=UTC)
    id1 = str(uuid.uuid4())
    id2 = str(uuid.uuid4())
    # Attempt 1: [0s, 10s], Attempt 2: [4s, 14s] -> union is 14s (14000 ms), sum is 20000 ms.
    r1 = _sample_record(
        dispatch_id=id1,
        started=t0,
        finished=t0 + timedelta(seconds=10),
        end_to_end_ms=10_000,
        phases={"resolution": 100, "harnessRuntime": 9000},
    )
    r2 = _sample_record(
        dispatch_id=id2,
        started=t0 + timedelta(seconds=4),
        finished=t0 + timedelta(seconds=14),
        end_to_end_ms=10_000,
        phases={"resolution": 200, "harnessRuntime": 8000},
    )
    agg = aggregate([r1, r2], states={id1: "succeeded", id2: "succeeded"})
    assert agg["attempts"] == 2
    assert agg["measured"] == 2
    assert agg["unfinished"] == []
    assert agg["elapsedMs"] == 14_000
    assert agg["workerMs"] == 20_000
    assert agg["elapsedMs"] < agg["workerMs"]
    assert agg["counts"] == {"succeeded": 2}
    assert agg["phasesMs"]["resolution"] == 300
    assert agg["phasesMs"]["harnessRuntime"] == 17_000
    assert agg["phasesMs"]["verification"] is None
    assert agg["phasesUnmeasured"]["resolution"] == 0
    assert agg["phasesUnmeasured"]["verification"] == 2


def test_aggregate_sequential_with_gap_states_and_unfinished() -> None:
    t0 = datetime(2026, 12, 13, 10, 0, 0, tzinfo=UTC)
    id1 = str(uuid.uuid4())
    id2 = str(uuid.uuid4())
    # Attempt 1: [0s, 5s], gap [5s, 10s], Attempt 2: [10s, 13s] -> union is 8s (8000 ms).
    r1 = _sample_record(
        dispatch_id=id1,
        started=t0,
        finished=t0 + timedelta(seconds=5),
        end_to_end_ms=5_000,
        phases={"resolution": 50},
    )
    r2 = _sample_record(
        dispatch_id=id2,
        started=t0 + timedelta(seconds=10),
        finished=t0 + timedelta(seconds=13),
        end_to_end_ms=3_000,
        phases={"harnessRuntime": 2500},
    )
    agg = aggregate(
        [r1, r2],
        unfinished=["u-2", "u-1"],
        states={id1: "failed", id2: "retried"},
    )
    assert agg["attempts"] == 4
    assert agg["measured"] == 2
    assert agg["unfinished"] == ["u-1", "u-2"]
    assert agg["elapsedMs"] == 8_000
    assert agg["workerMs"] == 8_000
    assert agg["counts"] == {"failed": 1, "retried": 1}
    assert agg["phasesMs"]["resolution"] == 50
    assert agg["phasesUnmeasured"]["resolution"] == 1
    assert agg["phasesMs"]["harnessRuntime"] == 2500
    assert agg["phasesUnmeasured"]["harnessRuntime"] == 1


def test_aggregate_empty_and_unfinished_only() -> None:
    empty = aggregate([])
    assert empty["attempts"] == 0
    assert empty["measured"] == 0
    assert empty["unfinished"] == []
    assert empty["elapsedMs"] is None
    assert empty["workerMs"] is None
    assert empty["counts"] == {}
    assert all(v is None for v in empty["phasesMs"].values())
    assert all(v == 0 for v in empty["phasesUnmeasured"].values())

    only_unfinished = aggregate([], unfinished=["pending-1"])
    assert only_unfinished["attempts"] == 1
    assert only_unfinished["measured"] == 0
    assert only_unfinished["unfinished"] == ["pending-1"]
    assert only_unfinished["elapsedMs"] is None
    assert only_unfinished["workerMs"] is None


def test_import_weight_stays_stdlib_lightweight() -> None:
    code = (
        "import sys, pitwall.agents.timing; "
        "bad=[m for m in ('fastapi','uvicorn','asyncpg','redis','arq','textual',"
        "'runpod','mcp','prometheus_client') if m in sys.modules]; "
        "print(bad)"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        check=True,
        capture_output=True,
        text=True,
    )
    assert proc.stdout.strip() == "[]"
