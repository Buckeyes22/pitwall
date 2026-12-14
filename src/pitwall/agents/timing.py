"""Stdlib-only timing record, validation, and aggregation for Agent Routing dispatches."""

from __future__ import annotations

import contextlib
import json
import math
import os
import re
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

_ISO_MS_Z_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$")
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
        "acceptedAt",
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
        # Set for one in-process attempt. Unset clocks keep cumulative rusage
        # (direct dispatch and a later process resuming the same run).
        self.resource_baseline: dict[str, int | None] | None = None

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

    def end_if_active(self, phase: str) -> None:
        if phase in self._active:
            self.end(phase)

    def mark_resources(self) -> None:
        self.resource_baseline = resource_snapshot()

    def attempt_resources(self) -> dict[str, int | None]:
        current = resource_snapshot()
        baseline = self.resource_baseline
        if baseline is None:
            return current
        return _resource_delta(current, baseline)

    def spawn_attempt(self) -> PhaseClock:
        """A later in-process attempt: own entry, copied cliStartup, fresh rusage baseline."""
        later = PhaseClock(clock=self._clock)
        startup = self.ms("cliStartup")
        if startup is not None:
            later.add("cliStartup", startup)
        later.mark_resources()
        return later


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


_RESOURCE_DELTA_FIELDS = (
    "cpuUserMs",
    "cpuSystemMs",
    "childCpuUserMs",
    "childCpuSystemMs",
    "peakRssKiB",
    "childPeakRssKiB",
)


def _resource_delta(
    current: Mapping[str, int | None], baseline: Mapping[str, int | None]
) -> dict[str, int | None]:
    """Per-attempt rusage. CPU fields are intervals; RSS fields are high-water deltas."""
    delta: dict[str, int | None] = {}
    for field in _RESOURCE_DELTA_FIELDS:
        cur = current.get(field)
        base = baseline.get(field)
        if type(cur) is int and type(base) is int:
            delta[field] = max(0, cur - base)
        else:
            delta[field] = cur if type(cur) is int or cur is None else None
    return delta


def adopt_entry_clock(clock: PhaseClock | None) -> PhaseClock:
    """Use the CLI entry clock, or stamp a new one with interpreter age.

    cliStartup stays the age at first dispatch entry. Resolution, slot wait,
    and self-heal are measured afterwards and must not recompute process age.
    """
    if clock is None:
        clock = PhaseClock()
    if clock.ms("cliStartup") is None:
        startup_ms = process_age_ms()
        if startup_ms is not None:
            clock.add("cliStartup", startup_ms)
    if clock.resource_baseline is None:
        clock.mark_resources()
    return clock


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


def _parse_iso_ms_z(value: Any, field: str) -> datetime:
    if not isinstance(value, str) or not _ISO_MS_Z_RE.fullmatch(value):
        raise TimingError(f"{field} must be a UTC ISO-8601 timestamp with milliseconds and Z")
    return _parse_iso_datetime(value, field)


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
    accepted_at: datetime | None = None,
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
        "acceptedAt": _format_utc(accepted_at) if accepted_at is not None else None,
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

    accepted_raw = doc["acceptedAt"]
    if accepted_raw is not None:
        accepted = _parse_iso_ms_z(accepted_raw, "acceptedAt")
        if accepted < started:
            raise TimingError("acceptedAt must not precede wallStartedAt")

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


def record_acceptance(
    run_dir: Path,
    *,
    verification_ms: int,
    accepted_at: datetime | None,
) -> bool:
    """Add verification duration and optional acceptance timestamp to ``timing.json``.

    Reads and validates the existing timing record, adds ``verification_ms`` to
    ``phasesMs.verification`` (``None + x = x``), sets ``acceptedAt`` when
    ``accepted_at`` is given, recomputes ``unmeasured``, and rewrites the file
    atomically. Returns ``False`` without raising if the record is missing,
    invalid, or cannot be updated.
    """
    if not _is_non_negative_int(verification_ms):
        return False

    record, _reason = read_timing(run_dir)
    if record is None:
        return False

    current_verification = record["phasesMs"]["verification"]
    record["phasesMs"]["verification"] = (
        verification_ms if current_verification is None else current_verification + verification_ms
    )
    if accepted_at is not None:
        record["acceptedAt"] = _format_utc(accepted_at)
    record["unmeasured"] = sorted(phase for phase in PHASES if record["phasesMs"][phase] is None)

    try:
        write_timing(run_dir, record)
    except TimingError, OSError, ValueError:
        return False
    return True


def _read_json_object(path: Path) -> dict[str, Any] | None:
    try:
        if path.is_symlink():
            return None
        doc = json.loads(path.read_text(encoding="utf-8"))
    except OSError, ValueError:
        return None
    return doc if isinstance(doc, dict) else None


def _workflow_dispatch_ids(state_root: Path, workflow_id: str) -> set[str]:
    workflows_dir = state_root / "workflows"
    if not workflows_dir.is_dir() or workflows_dir.is_symlink():
        return set()
    ids: set[str] = set()
    try:
        with os.scandir(workflows_dir) as entries:
            for entry in entries:
                if (
                    entry.name != workflow_id
                    or entry.is_symlink()
                    or not entry.is_dir(follow_symlinks=False)
                ):
                    continue
                doc = _read_json_object(Path(entry.path) / "state.json")
                if doc is None:
                    continue
                tasks = doc.get("tasks")
                if not isinstance(tasks, dict):
                    continue
                for task_record in tasks.values():
                    if not isinstance(task_record, dict):
                        continue
                    attempts = task_record.get("attempts")
                    if not isinstance(attempts, list):
                        continue
                    for attempt in attempts:
                        if isinstance(attempt, dict) and isinstance(attempt.get("dispatchId"), str):
                            ids.add(attempt["dispatchId"])
    except OSError:
        return set()
    return ids


def _group_dispatch_ids(state_root: Path, group: str) -> set[str]:
    groups_dir = state_root / "groups"
    if not groups_dir.is_dir() or groups_dir.is_symlink():
        return set()
    ids: set[str] = set()
    try:
        with os.scandir(groups_dir) as entries:
            for entry in entries:
                if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                    continue
                if not entry.name.endswith(".json"):
                    continue
                doc = _read_json_object(Path(entry.path))
                if doc is None:
                    continue
                if doc.get("groupId") != group and doc.get("name") != group:
                    continue
                attempts = doc.get("attempts")
                if not isinstance(attempts, list):
                    continue
                for attempt in attempts:
                    if isinstance(attempt, dict) and isinstance(attempt.get("dispatchId"), str):
                        ids.add(attempt["dispatchId"])
    except OSError:
        return set()
    return ids


def _queue_task_dispatch_ids(state_root: Path, queue_task_id: str) -> set[str]:
    queues_dir = state_root / "queues"
    if not queues_dir.is_dir() or queues_dir.is_symlink():
        return set()
    ids: set[str] = set()
    try:
        with os.scandir(queues_dir) as entries:
            for entry in entries:
                if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
                    continue
                doc = _read_json_object(Path(entry.path) / "queue.json")
                if doc is None:
                    continue
                tasks = doc.get("tasks")
                if not isinstance(tasks, list):
                    continue
                for task_record in tasks:
                    if not isinstance(task_record, dict) or task_record.get("id") != queue_task_id:
                        continue
                    attempts = task_record.get("attempts")
                    if not isinstance(attempts, list):
                        continue
                    for attempt in attempts:
                        if isinstance(attempt, dict) and isinstance(attempt.get("dispatchId"), str):
                            ids.add(attempt["dispatchId"])
    except OSError:
        return set()
    return ids


def _extract_group_name(doc: Mapping[str, Any] | None) -> str | None:
    if doc is None:
        return None
    raw = doc.get("group")
    if isinstance(raw, str):
        return raw
    if isinstance(raw, Mapping):
        name = raw.get("name")
        if isinstance(name, str):
            return name
    return None


def _run_matches_fallback(
    run_dir: Path,
    dispatch_id: str,
    *,
    workflow_id: str | None,
    group: str | None,
    queue_task_id: str | None,
    wf_ids: set[str],
    grp_ids: set[str],
    qt_ids: set[str],
) -> bool:
    run_doc: dict[str, Any] | None = None
    result_doc: dict[str, Any] | None = None
    loaded = False

    def load_docs() -> None:
        nonlocal run_doc, result_doc, loaded
        if loaded:
            return
        loaded = True
        run_doc = _read_json_object(run_dir / "run.json")
        result_doc = _read_json_object(run_dir / "result.json")

    if workflow_id is not None and dispatch_id not in wf_ids:
        load_docs()
        wf_match = (run_doc is not None and run_doc.get("workflowId") == workflow_id) or (
            result_doc is not None and result_doc.get("workflowId") == workflow_id
        )
        if not wf_match:
            return False

    if group is not None and dispatch_id not in grp_ids:
        load_docs()
        if _extract_group_name(result_doc) != group and _extract_group_name(run_doc) != group:
            return False

    if queue_task_id is not None and dispatch_id not in qt_ids:
        load_docs()
        qt_match = (run_doc is not None and run_doc.get("queueTaskId") == queue_task_id) or (
            result_doc is not None and result_doc.get("queueTaskId") == queue_task_id
        )
        if not qt_match:
            return False

    return True


def scan_timing(
    state_root: Path,
    *,
    workflow_id: str | None = None,
    group: str | None = None,
    queue_task_id: str | None = None,
) -> Iterator[tuple[str, dict[str, Any] | None, str | None]]:
    """Lazily walk run directories under ``state_root`` and yield matching timing records.

    Yields ``(dispatch_id, record, None)`` for matching runs with a valid
    ``timing.json``, and ``(dispatch_id, None, reason)`` for matching runs that
    lack a valid ``timing.json`` so callers can list them as unfinished.
    """
    root = Path(state_root)
    runs_dir = root / "runs"
    if not runs_dir.is_dir() or runs_dir.is_symlink():
        return

    wf_ids = _workflow_dispatch_ids(root, workflow_id) if workflow_id is not None else set()
    grp_ids = _group_dispatch_ids(root, group) if group is not None else set()
    qt_ids = _queue_task_dispatch_ids(root, queue_task_id) if queue_task_id is not None else set()
    has_filter = workflow_id is not None or group is not None or queue_task_id is not None

    try:
        with os.scandir(runs_dir) as entries:
            for entry in entries:
                try:
                    if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
                        continue
                except OSError:
                    continue
                dispatch_id = entry.name
                run_dir = Path(entry.path)
                record, reason = read_timing(run_dir)
                if record is not None:
                    if (
                        workflow_id is not None
                        and record["workflowId"] != workflow_id
                        and dispatch_id not in wf_ids
                    ):
                        continue
                    if (
                        group is not None
                        and record["group"] != group
                        and dispatch_id not in grp_ids
                    ):
                        continue
                    if (
                        queue_task_id is not None
                        and record["queueTaskId"] != queue_task_id
                        and dispatch_id not in qt_ids
                    ):
                        continue
                    yield dispatch_id, record, None
                else:
                    if not has_filter or _run_matches_fallback(
                        run_dir,
                        dispatch_id,
                        workflow_id=workflow_id,
                        group=group,
                        queue_task_id=queue_task_id,
                        wf_ids=wf_ids,
                        grp_ids=grp_ids,
                        qt_ids=qt_ids,
                    ):
                        yield dispatch_id, None, reason
    except OSError:
        return


def _task_attempt_key(record: Mapping[str, Any]) -> tuple[Any, ...]:
    workflow_id = record.get("workflowId")
    task_id = record.get("taskId")
    queue_task_id = record.get("queueTaskId")
    group = record.get("group")
    if any(isinstance(value, str) for value in (workflow_id, task_id, queue_task_id, group)):
        return ("task", workflow_id, task_id, queue_task_id, group)
    return ("dispatch", record.get("dispatchId"))


def _retried_attempts(records: Sequence[Mapping[str, Any]]) -> int:
    """How many measured attempts were followed by a later attempt of the same task.

    A run whose status is the word "retried" is counted in ``counts`` instead.
    Unfinished attempts have no attempt number and are not included.
    """
    grouped: dict[tuple[Any, ...], list[int]] = {}
    for record in records:
        attempt = record.get("attempt")
        if type(attempt) is not int:
            continue
        grouped.setdefault(_task_attempt_key(record), []).append(attempt)
    retried = 0
    for attempts in grouped.values():
        latest = max(attempts)
        retried += sum(1 for attempt in attempts if attempt < latest)
    return retried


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
    earliest_origin: datetime | None = None
    latest_accepted: datetime | None = None

    for rec in records:
        dispatch_id = str(rec["dispatchId"])
        state = states.get(dispatch_id, "unknown") if states is not None else "unknown"
        counts[state] = counts.get(state, 0) + 1

        start = _parse_iso_datetime(rec["wallStartedAt"], "wallStartedAt")
        end = _parse_iso_datetime(rec["wallFinishedAt"], "wallFinishedAt")
        intervals.append((start, end))

        queue_wait = rec["phasesMs"].get("queueWait")
        origin = (
            start - timedelta(milliseconds=int(queue_wait)) if queue_wait is not None else start
        )
        if earliest_origin is None or origin < earliest_origin:
            earliest_origin = origin

        accepted_raw = rec.get("acceptedAt")
        if accepted_raw is not None:
            accepted = _parse_iso_ms_z(accepted_raw, "acceptedAt")
            if latest_accepted is None or accepted > latest_accepted:
                latest_accepted = accepted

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

    time_to_acceptance_ms: int | None
    if latest_accepted is None or earliest_origin is None:
        time_to_acceptance_ms = None
    else:
        time_to_acceptance_ms = max(
            0, int((latest_accepted - earliest_origin) // timedelta(milliseconds=1))
        )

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
        "timeToAcceptanceMs": time_to_acceptance_ms,
        "counts": counts,
        "retried": _retried_attempts(records),
        "phasesMs": phases_ms,
        "phasesUnmeasured": phases_unmeasured,
    }
