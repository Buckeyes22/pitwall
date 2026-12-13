"""Stdlib-only timing record, validation, and aggregation for Agent Routing dispatches."""

from __future__ import annotations

import contextlib
import json
import math
import os
import sys
import time
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from .run_store import atomic_write_json

SCHEMA_VERSION = 1
FILE_NAME = "timing.json"
PHASES = (
    "queueWait",
    "cliStartup",
    "resolution",
    "workspace",
    "harnessRuntime",
    "channelWait",
    "postprocess",
    "verification",
    "persistence",
)
PRE_ENTRY_PHASES = ("queueWait", "cliStartup")

_PHASE_SET = frozenset(PHASES)
_CORRELATION_STR_FIELDS = ("workflowId", "taskId", "group", "queueTaskId", "parentDispatchId")
_RESOURCE_NUMERIC_FIELDS = (
    "cpuUserMs",
    "cpuSystemMs",
    "childCpuUserMs",
    "childCpuSystemMs",
    "peakRssKiB",
    "childPeakRssKiB",
    "runDirBytes",
)
_RESOURCE_KEYS = frozenset((*_RESOURCE_NUMERIC_FIELDS, "artifactBytes"))
_RECORD_KEYS = frozenset(
    {
        "schemaVersion",
        "dispatchId",
        "workflowId",
        "taskId",
        "group",
        "attempt",
        "queueTaskId",
        "parentDispatchId",
        "wallStartedAt",
        "wallFinishedAt",
        "phasesMs",
        "endToEndMs",
        "otherMs",
        "resources",
        "unmeasured",
    }
)


class TimingError(ValueError):
    """Raised when a timing record violates the R16 measurement contract."""


class PhaseClock:
    """Monotonic phase timer with nanosecond resolution and millisecond reporting."""

    def __init__(self, clock: Callable[[], int] = time.monotonic_ns) -> None:
        self._clock = clock
        self.entry_ns: int = self._clock()
        self._active: dict[str, int] = {}
        self._totals_ns: dict[str, int] = {}

    def _require_phase(self, phase: str) -> None:
        if phase not in _PHASE_SET:
            raise ValueError(f"unknown phase: {phase!r}")

    def begin(self, phase: str) -> None:
        self._require_phase(phase)
        if phase in self._active:
            raise ValueError(f"phase already active: {phase!r}")
        self._active[phase] = self._clock()

    def end(self, phase: str) -> int:
        self._require_phase(phase)
        if phase not in self._active:
            raise ValueError(f"phase not begun: {phase!r}")
        start_ns = self._active.pop(phase)
        delta_ns = max(0, self._clock() - start_ns)
        self._totals_ns[phase] = self._totals_ns.get(phase, 0) + delta_ns
        return delta_ns // 1_000_000

    @contextlib.contextmanager
    def measure(self, phase: str) -> Iterator[None]:
        self.begin(phase)
        try:
            yield
        finally:
            self.end(phase)

    def add(self, phase: str, ms: int) -> None:
        self._require_phase(phase)
        if type(ms) is not int or ms < 0:
            raise ValueError(f"phase duration must be a non-negative int, got {ms!r}")
        self._totals_ns[phase] = self._totals_ns.get(phase, 0) + ms * 1_000_000

    def ms(self, phase: str) -> int | None:
        self._require_phase(phase)
        total_ns = self._totals_ns.get(phase)
        if total_ns is None:
            return None
        return total_ns // 1_000_000

    def elapsed_ms(self) -> int:
        return max(0, self._clock() - self.entry_ns) // 1_000_000


def process_age_ms(
    *,
    proc_stat: str | None = None,
    uptime_s: float | None = None,
    clk_tck: int | None = None,
) -> int | None:
    """Return process age in whole milliseconds on Linux, else None."""
    if not sys.platform.startswith("linux"):
        return None
    try:
        stat_text = (
            proc_stat
            if proc_stat is not None
            else Path("/proc/self/stat").read_text(encoding="utf-8")
        )
        rparen = stat_text.rfind(")")
        if rparen == -1:
            return None
        fields = stat_text[rparen + 1 :].split()
        if len(fields) <= 19:
            return None
        start_ticks = int(fields[19])
        if start_ticks < 0:
            return None

        ticks_per_sec = clk_tck if clk_tck is not None else os.sysconf("SC_CLK_TCK")
        if ticks_per_sec <= 0:
            return None

        if uptime_s is not None:
            uptime = float(uptime_s)
        else:
            uptime = float(Path("/proc/uptime").read_text(encoding="utf-8").split()[0])
        if not math.isfinite(uptime) or uptime < 0:
            return None

        age_s = uptime - (start_ticks / ticks_per_sec)
        return max(0, int(age_s * 1000))
    except OSError, ValueError, IndexError, TypeError:
        return None


def _maxrss_kib(value: int, platform: str) -> int:
    """Normalize getrusage().ru_maxrss to KiB (bytes on macOS, KiB on Linux)."""
    if platform == "darwin":
        return max(0, int(value) // 1024)
    return max(0, int(value))


def resource_snapshot() -> dict[str, int | None]:
    """Capture CPU time (ms) and peak RSS (KiB) for self and children."""
    try:
        import resource

        self_usage = resource.getrusage(resource.RUSAGE_SELF)
        child_usage = resource.getrusage(resource.RUSAGE_CHILDREN)
    except ImportError, OSError, AttributeError:
        return {
            "cpuUserMs": None,
            "cpuSystemMs": None,
            "childCpuUserMs": None,
            "childCpuSystemMs": None,
            "peakRssKiB": None,
            "childPeakRssKiB": None,
        }
    return {
        "cpuUserMs": max(0, int(self_usage.ru_utime * 1000)),
        "cpuSystemMs": max(0, int(self_usage.ru_stime * 1000)),
        "childCpuUserMs": max(0, int(child_usage.ru_utime * 1000)),
        "childCpuSystemMs": max(0, int(child_usage.ru_stime * 1000)),
        "peakRssKiB": _maxrss_kib(self_usage.ru_maxrss, sys.platform),
        "childPeakRssKiB": _maxrss_kib(child_usage.ru_maxrss, sys.platform),
    }


def artifact_sizes(run_dir: Path) -> tuple[int, dict[str, int]]:
    """Return total logical bytes under run_dir and top-level regular file sizes.

    Does not follow symlinks, ignores files that vanish during the walk, and
    excludes ``timing.json`` itself so the record is stable.
    """
    if not run_dir.is_dir() or run_dir.is_symlink():
        return 0, {}

    total_bytes = 0
    top_level: dict[str, int] = {}
    stack: list[Path] = [run_dir]

    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    try:
                        if entry.is_symlink():
                            continue
                        if current == run_dir and entry.name == FILE_NAME:
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(Path(entry.path))
                        elif entry.is_file(follow_symlinks=False):
                            size = entry.stat(follow_symlinks=False).st_size
                            total_bytes += size
                            if current == run_dir:
                                top_level[entry.name] = size
                    except OSError:
                        continue
        except OSError:
            continue

    return total_bytes, dict(sorted(top_level.items()))


def _format_utc(dt: datetime) -> str:
    utc_dt = dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
    return utc_dt.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _parse_iso_datetime(value: Any, field: str) -> datetime:
    if not isinstance(value, str) or not value:
        raise TimingError(f"{field} must be a non-empty ISO-8601 string")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise TimingError(f"{field} is not a valid ISO-8601 timestamp") from exc
    if parsed.tzinfo is None:
        raise TimingError(f"{field} must include a timezone offset")
    return parsed


def _is_non_negative_int(value: Any) -> bool:
    return type(value) is int and value >= 0


def build_record(
    *,
    clock: PhaseClock,
    dispatch_id: str,
    wall_started_at: datetime,
    wall_finished_at: datetime,
    end_to_end_ms: int,
    correlation: Mapping[str, Any],
    resources: Mapping[str, Any],
    run_dir_bytes: int | None,
    artifact_bytes: Mapping[str, int],
) -> dict[str, Any]:
    """Assemble a schemaVersion 1 timing record."""
    phases_ms: dict[str, int | None] = {phase: clock.ms(phase) for phase in PHASES}
    in_process_sum = sum(
        value
        for phase, value in phases_ms.items()
        if value is not None and phase not in PRE_ENTRY_PHASES
    )
    other_ms = max(0, end_to_end_ms - in_process_sum)
    unmeasured = sorted(phase for phase in PHASES if phases_ms[phase] is None)

    return {
        "schemaVersion": SCHEMA_VERSION,
        "dispatchId": dispatch_id,
        "workflowId": correlation.get("workflowId"),
        "taskId": correlation.get("taskId"),
        "group": correlation.get("group"),
        "attempt": correlation.get("attempt"),
        "queueTaskId": correlation.get("queueTaskId"),
        "parentDispatchId": correlation.get("parentDispatchId"),
        "wallStartedAt": _format_utc(wall_started_at),
        "wallFinishedAt": _format_utc(wall_finished_at),
        "phasesMs": phases_ms,
        "endToEndMs": end_to_end_ms,
        "otherMs": other_ms,
        "resources": {
            "cpuUserMs": resources.get("cpuUserMs"),
            "cpuSystemMs": resources.get("cpuSystemMs"),
            "childCpuUserMs": resources.get("childCpuUserMs"),
            "childCpuSystemMs": resources.get("childCpuSystemMs"),
            "peakRssKiB": resources.get("peakRssKiB"),
            "childPeakRssKiB": resources.get("childPeakRssKiB"),
            "runDirBytes": run_dir_bytes,
            "artifactBytes": dict(artifact_bytes),
        },
        "unmeasured": unmeasured,
    }


def validate_timing(doc: Any) -> None:
    """Validate a timing record against the R16 measurement contract."""
    if not isinstance(doc, dict):
        raise TimingError("timing record must be an object")

    keys = set(doc)
    missing = _RECORD_KEYS - keys
    extra = keys - _RECORD_KEYS
    if missing or extra:
        raise TimingError(f"timing field mismatch: missing={sorted(missing)} extra={sorted(extra)}")

    if type(doc["schemaVersion"]) is not int or doc["schemaVersion"] != SCHEMA_VERSION:
        raise TimingError("unsupported timing schemaVersion")

    dispatch_id = doc["dispatchId"]
    if not isinstance(dispatch_id, str):
        raise TimingError("dispatchId must be a UUID string")
    try:
        uuid.UUID(dispatch_id)
    except (ValueError, TypeError, AttributeError) as exc:
        raise TimingError("dispatchId must be a valid UUID") from exc

    for field in _CORRELATION_STR_FIELDS:
        val = doc[field]
        if val is not None and not isinstance(val, str):
            raise TimingError(f"{field} must be a string or null")

    attempt = doc["attempt"]
    if attempt is not None and not _is_non_negative_int(attempt):
        raise TimingError("attempt must be a non-negative integer or null")

    started = _parse_iso_datetime(doc["wallStartedAt"], "wallStartedAt")
    finished = _parse_iso_datetime(doc["wallFinishedAt"], "wallFinishedAt")
    if finished < started:
        raise TimingError("wallFinishedAt must not precede wallStartedAt")

    phases_ms = doc["phasesMs"]
    if not isinstance(phases_ms, dict) or set(phases_ms) != _PHASE_SET:
        raise TimingError("phasesMs must contain exactly the canonical phase keys")
    for phase in PHASES:
        val = phases_ms[phase]
        if val is not None and not _is_non_negative_int(val):
            raise TimingError(f"phasesMs.{phase} must be a non-negative integer or null")

    for field in ("endToEndMs", "otherMs"):
        if not _is_non_negative_int(doc[field]):
            raise TimingError(f"{field} must be a non-negative integer")

    resources = doc["resources"]
    if not isinstance(resources, dict) or set(resources) != _RESOURCE_KEYS:
        raise TimingError("resources must contain exactly the canonical resource keys")
    for field in _RESOURCE_NUMERIC_FIELDS:
        val = resources[field]
        if val is not None and not _is_non_negative_int(val):
            raise TimingError(f"resources.{field} must be a non-negative integer or null")
    artifact_bytes = resources["artifactBytes"]
    if not isinstance(artifact_bytes, dict):
        raise TimingError("resources.artifactBytes must be an object")
    for name, size in artifact_bytes.items():
        if not isinstance(name, str) or not _is_non_negative_int(size):
            raise TimingError("resources.artifactBytes must map strings to non-negative integers")

    unmeasured = doc["unmeasured"]
    expected_unmeasured = sorted(phase for phase in PHASES if phases_ms[phase] is None)
    if (
        not isinstance(unmeasured, list)
        or not all(isinstance(item, str) for item in unmeasured)
        or unmeasured != expected_unmeasured
    ):
        raise TimingError("unmeasured must match sorted list of null phasesMs keys")


def write_timing(run_dir: Path, record: Mapping[str, Any]) -> None:
    """Validate and atomically write ``timing.json`` inside ``run_dir``."""
    validate_timing(record)
    atomic_write_json(run_dir / FILE_NAME, record)


def read_timing(run_dir: Path) -> tuple[dict[str, Any] | None, str | None]:
    """Read and validate ``timing.json`` from ``run_dir`` without raising."""
    path = run_dir / FILE_NAME
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None, "missing"
    except OSError, ValueError:
        return None, "unreadable"

    try:
        doc = json.loads(raw)
    except ValueError:
        return None, "unreadable"

    try:
        validate_timing(doc)
    except TimingError as exc:
        return None, f"invalid: {exc}"

    return doc, None


def aggregate(
    records: Sequence[Mapping[str, Any]],
    *,
    unfinished: Sequence[str] = (),
    states: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Aggregate timing records for a workflow, route group, or queue task."""
    unfinished_sorted = sorted(unfinished)
    measured = len(records)
    attempts = measured + len(unfinished_sorted)

    counts: dict[str, int] = {}
    intervals: list[tuple[datetime, datetime]] = []
    worker_ms: int | None = 0 if measured > 0 else None

    for rec in records:
        dispatch_id = str(rec["dispatchId"])
        state = states.get(dispatch_id, "unknown") if states is not None else "unknown"
        counts[state] = counts.get(state, 0) + 1

        start = _parse_iso_datetime(rec["wallStartedAt"], "wallStartedAt")
        end = _parse_iso_datetime(rec["wallFinishedAt"], "wallFinishedAt")
        intervals.append((start, end))

        if worker_ms is not None:
            worker_ms += int(rec["endToEndMs"])

    elapsed_ms: int | None
    if not intervals:
        elapsed_ms = None
    else:
        merged: list[tuple[datetime, datetime]] = []
        for start, end in sorted(intervals):
            if not merged or start > merged[-1][1]:
                merged.append((start, end))
            elif end > merged[-1][1]:
                merged[-1] = (merged[-1][0], end)
        total_td = sum((end - start for start, end in merged), timedelta(0))
        elapsed_ms = max(0, int(total_td // timedelta(milliseconds=1)))

    phases_ms: dict[str, int | None] = {}
    phases_unmeasured: dict[str, int] = {}
    for phase in PHASES:
        values = [rec["phasesMs"][phase] for rec in records if rec["phasesMs"][phase] is not None]
        phases_ms[phase] = sum(values) if values else None
        phases_unmeasured[phase] = measured - len(values)

    return {
        "attempts": attempts,
        "measured": measured,
        "unfinished": unfinished_sorted,
        "elapsedMs": elapsed_ms,
        "workerMs": worker_ms,
        "counts": counts,
        "phasesMs": phases_ms,
        "phasesUnmeasured": phases_unmeasured,
    }
