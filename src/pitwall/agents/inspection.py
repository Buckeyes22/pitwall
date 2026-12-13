"""Inspection scan: turn repeated gate failures into proposed guard tasks (spec 9.1 to 9.4).

The scan reads the append-only ``gate-runs.jsonl`` log in the queue directory
and the queue itself. It never edits ``queue.json`` directly: every proposal is
an ordinary task added through :class:`QueueStore`, in the ``proposed`` state
with ``source: "inspection"``. Its own small state (snoozes, rejections and the
last scan time) lives next to the queue in ``inspection.json``.

Everything here is standard library plus ``pitwall.agents`` modules; the module
must stay importable on the startup and dispatch paths.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from .evidence import GateRunLog
from .queue_store import (
    QueueNotFoundError,
    QueueStateError,
    QueueStore,
    _normalize_task,
)
from .run_store import atomic_write_bytes, atomic_write_json, utc_now

__all__ = ["Incident", "InspectionError", "incidents", "scan", "snooze"]

_SCHEMA_VERSION = 1
_STATE_NAME = "inspection.json"
_HOUR = timedelta(hours=1)
_SECRET_PATTERNS = (
    re.compile(r"\bsk-[A-Za-z0-9_-]{6,}\b"),
    re.compile(r"(?i)\bBearer\s+\S+"),
)

_DEFAULT_INSPECTION: dict[str, Any] = {
    "mode": "on",
    "minRepeats": 2,
    "windowDays": 30,
    "classMinRepeats": 2,
    "classWindowDays": 90,
    "classProjectRepeats": 3,
    "maxProposed": 3,
    "registryPath": ".pitwall/guards.json",
}


class InspectionError(ValueError):
    """The inspection state on disk is not a document this module writes."""


@dataclass(frozen=True, slots=True)
class Incident:
    """One task's red gate loop, counted once however many rounds it took."""

    signature: str
    task_id: str
    command: str
    area: str | None
    at: str


@dataclass(frozen=True, slots=True)
class _Config:
    mode: str
    min_repeats: int
    window_days: int
    class_min_repeats: int
    class_window_days: int
    class_project_repeats: int
    max_proposed: int
    registry_path: str


@dataclass(slots=True)
class _State:
    snoozed: dict[str, str]
    rejected: dict[str, int]
    last_scan: str


@dataclass(frozen=True, slots=True)
class _Due:
    key: str
    count: int
    task: dict[str, Any]


def _moment(value: Any) -> datetime | None:
    """Parse an ISO timestamp, treating a missing offset as UTC; ``None`` if invalid."""

    if not isinstance(value, str) or not value:
        return None
    text = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _redact(text: str) -> str:
    for pattern in _SECRET_PATTERNS:
        text = pattern.sub("<secret>", text)
    return text.replace("\n", " ").strip()


def _area(row: Mapping[str, Any]) -> str | None:
    """The top-level path with the most changed files; ties break alphabetically."""

    counts = row.get("pathCounts")
    if not isinstance(counts, Mapping):
        return None
    best: str | None = None
    best_count = -1
    for key in sorted(counts):
        value = counts[key]
        if not isinstance(key, str) or isinstance(value, bool) or not isinstance(value, int):
            continue
        if value < 0:
            continue
        if value > best_count:
            best = key
            best_count = value
    return best


def _group_incidents(rows: Iterable[Mapping[str, Any]]) -> list[Incident]:
    """Red rows only, one incident per (signature, task), earliest row kept."""

    chosen: dict[tuple[str, str], tuple[datetime, Incident]] = {}
    for row in rows:
        if not isinstance(row, Mapping) or row.get("green") is not False:
            continue
        sig = row.get("signature")
        task_id = row.get("taskId")
        command = row.get("command")
        at = row.get("at")
        if not (
            isinstance(sig, str)
            and sig
            and isinstance(task_id, str)
            and task_id
            and isinstance(command, str)
            and command
            and isinstance(at, str)
            and at
        ):
            continue
        moment = _moment(at)
        if moment is None:
            continue
        incident = Incident(
            signature=sig,
            task_id=task_id,
            command=command,
            area=_area(row),
            at=at,
        )
        key = (sig, task_id)
        existing = chosen.get(key)
        if existing is None or moment < existing[0]:
            chosen[key] = (moment, incident)
    ordered = sorted(
        chosen.values(),
        key=lambda item: (item[0], item[1].signature, item[1].task_id),
    )
    return [incident for _moment, incident in ordered]


def incidents(rows: Iterable[Mapping[str, Any]], *, now: str, window_days: int) -> list[Incident]:
    """Red incidents inside the window, one per (signature, task)."""

    if isinstance(window_days, bool) or not isinstance(window_days, int) or window_days < 0:
        raise ValueError("window_days must be a non-negative integer")
    now_moment = _moment(now)
    if now_moment is None:
        raise ValueError(f"now is not an ISO timestamp: {now!r}")
    cutoff = now_moment - timedelta(days=window_days)
    found: list[Incident] = []
    for incident in _group_incidents(rows):
        moment = _moment(incident.at)
        if moment is not None and cutoff <= moment <= now_moment:
            found.append(incident)
    return found


def _config(store: QueueStore) -> _Config:
    raw = store.config().get("inspection")
    if not isinstance(raw, Mapping):
        raise InspectionError("configuration section inspection must be an object")
    values = {**_DEFAULT_INSPECTION, **dict(raw)}
    mode = values["mode"]
    if mode not in {"on", "off"}:
        raise InspectionError("inspection.mode must be on or off")
    minimums = {
        "minRepeats": 1,
        "windowDays": 1,
        "classMinRepeats": 1,
        "classWindowDays": 1,
        "classProjectRepeats": 1,
        "maxProposed": 0,
    }
    numbers: dict[str, int] = {}
    for name, minimum in minimums.items():
        value = values[name]
        if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
            raise InspectionError(f"inspection.{name} must be an integer of at least {minimum}")
        numbers[name] = value
    registry = values["registryPath"]
    if not isinstance(registry, str) or not registry:
        raise InspectionError("inspection.registryPath must be a non-empty string")
    return _Config(
        mode=str(mode),
        min_repeats=numbers["minRepeats"],
        window_days=numbers["windowDays"],
        class_min_repeats=numbers["classMinRepeats"],
        class_window_days=numbers["classWindowDays"],
        class_project_repeats=numbers["classProjectRepeats"],
        max_proposed=numbers["maxProposed"],
        registry_path=registry,
    )


def _state_path(store: QueueStore) -> Path:
    return store.directory / _STATE_NAME


def _state_prev_path(store: QueueStore) -> Path:
    return store.directory / f"{_STATE_NAME}.prev"


def _validate_state(value: Any) -> _State:
    if not isinstance(value, dict):
        raise ValueError("inspection state must be an object")
    if value.get("schemaVersion") != _SCHEMA_VERSION:
        raise ValueError(f"inspection state must have schemaVersion {_SCHEMA_VERSION}")
    raw_snoozed = value.get("snoozed", {})
    if not isinstance(raw_snoozed, Mapping):
        raise ValueError("inspection snoozed must be an object")
    snoozed: dict[str, str] = {}
    for task_id, until in raw_snoozed.items():
        if not isinstance(task_id, str) or not task_id:
            raise ValueError("inspection snoozed keys must be task ids")
        if not isinstance(until, str) or _moment(until) is None:
            raise ValueError(f"inspection snoozed[{task_id}] must be an ISO timestamp")
        snoozed[task_id] = until
    raw_rejected = value.get("rejected", {})
    if not isinstance(raw_rejected, Mapping):
        raise ValueError("inspection rejected must be an object")
    rejected: dict[str, int] = {}
    for key, count in raw_rejected.items():
        if not isinstance(key, str) or not key:
            raise ValueError("inspection rejected keys must be non-empty strings")
        if isinstance(count, bool) or not isinstance(count, int) or count < 0:
            raise ValueError(f"inspection rejected[{key}] must be a non-negative integer")
        rejected[key] = count
    last_scan = value.get("lastScan", "")
    if not isinstance(last_scan, str):
        raise ValueError("inspection lastScan must be an ISO timestamp string")
    return _State(snoozed=snoozed, rejected=rejected, last_scan=last_scan)


def _corrupt(store: QueueStore, detail: str) -> InspectionError:
    path = _state_path(store)
    previous = _state_prev_path(store)
    try:
        usable = _validate_state(json.loads(previous.read_bytes()))
    except OSError, ValueError:
        usable = None
    if usable is not None:
        return InspectionError(
            f"corrupt inspection state {path}: {detail}; restore it from {previous}"
        )
    return InspectionError(
        f"corrupt inspection state {path}: {detail}; no usable {previous} copy to restore from"
    )


def _load_state(store: QueueStore) -> _State:
    path = _state_path(store)
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return _State(snoozed={}, rejected={}, last_scan="")
    try:
        value = json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise _corrupt(store, str(exc)) from exc
    try:
        return _validate_state(value)
    except ValueError as exc:
        raise _corrupt(store, str(exc)) from exc


def _save_state(store: QueueStore, state: _State) -> None:
    path = _state_path(store)
    try:
        previous = path.read_bytes()
    except FileNotFoundError:
        previous = None
    if previous is not None:
        atomic_write_bytes(_state_prev_path(store), previous)
    atomic_write_json(
        path,
        {
            "schemaVersion": _SCHEMA_VERSION,
            "snoozed": dict(state.snoozed),
            "rejected": dict(state.rejected),
            "lastScan": state.last_scan,
        },
    )


def _proposal_key(task: Mapping[str, Any]) -> str | None:
    key = task.get("inspectionKey")
    if isinstance(key, str) and key:
        return key
    sig = task.get("signature")
    if isinstance(sig, str) and sig:
        return sig
    command = task.get("failureClass")
    area = task.get("area")
    if isinstance(command, str) and command and isinstance(area, str) and area:
        return f"class:{command}:{area}"
    return None


def _proposal(
    *,
    title: str,
    prompt: str,
    signature: str | None,
    command: str,
    area: str | None,
    key: str,
) -> dict[str, Any]:
    return {
        "title": title,
        "prompt": prompt,
        "state": "proposed",
        "source": "inspection",
        "signature": signature,
        "failureClass": command,
        "area": area,
        "inspectionKey": key,
        "inspection": {"signature": signature, "class": command, "area": area},
    }


def _guard_prompt(
    config: _Config,
    *,
    heading: str,
    command: str,
    area: str | None,
    count: int,
    window_days: int,
) -> str:
    return (
        f"{heading}\n\n"
        f"Failing command: {command}\n"
        f"Area: {area or 'unknown'}\n"
        f"Incidents: {count} in {window_days} days\n\n"
        "Build the cheapest guard that works: a gate test written red first, an "
        "instruction line in the file this brief names, or nothing.\n"
        "Write guard-report.json in your task directory with exactly this shape:\n"
        '{"kind": "gate" | "instruction" | "nothing", "explanation": "<one sentence>", '
        '"gateArgv": [...] | null, "test": "<test id>" | null}\n'
        "For a gate guard, gateArgv must be the gate command that runs your new test "
        "and test must be that test's id.\n"
        f"Do not edit the guard registry ({config.registry_path}); the runtime records "
        "the guard after the task merges.\n"
    )


def _signature_due(config: _Config, sig: str, incs: list[Incident], count: int) -> _Due:
    representative = max(
        incs, key=lambda incident: _moment(incident.at) or datetime.min.replace(tzinfo=UTC)
    )
    command = _redact(representative.command)
    area = representative.area
    title = f"Inspection: repeated failure {sig} ({command})"
    prompt = _guard_prompt(
        config,
        heading=f"A gate failure with signature {sig} has repeated.",
        command=command,
        area=area,
        count=count,
        window_days=config.window_days,
    )
    return _Due(
        key=sig,
        count=count,
        task=_proposal(
            title=title,
            prompt=prompt,
            signature=sig,
            command=command,
            area=area,
            key=sig,
        ),
    )


def _class_due(config: _Config, command: str, area: str, incs: list[Incident], count: int) -> _Due:
    command = _redact(command)
    key = f"class:{command}:{area}"
    title = f"Inspection: repeated {command} failures in {area}"
    prompt = _guard_prompt(
        config,
        heading=f"The failure class {command} has repeated in {area}.",
        command=command,
        area=area,
        count=count,
        window_days=config.class_window_days,
    )
    return _Due(
        key=key,
        count=count,
        task=_proposal(
            title=title,
            prompt=prompt,
            signature=None,
            command=command,
            area=area,
            key=key,
        ),
    )


def _window_count(incs: list[Incident], now_moment: datetime, days: int) -> int:
    cutoff = now_moment - timedelta(days=days)
    total = 0
    for incident in incs:
        moment = _moment(incident.at)
        if moment is not None and cutoff <= moment <= now_moment:
            total += 1
    return total


def _due_items(grouped: list[Incident], now_moment: datetime, config: _Config) -> list[_Due]:
    by_signature: dict[str, list[Incident]] = {}
    by_class: dict[tuple[str, str], list[Incident]] = {}
    for incident in grouped:
        by_signature.setdefault(incident.signature, []).append(incident)
        if incident.area is not None:
            by_class.setdefault((incident.command, incident.area), []).append(incident)

    due: dict[str, _Due] = {}
    for sig, incs in by_signature.items():
        count = _window_count(incs, now_moment, config.window_days)
        if count >= config.min_repeats:
            due[sig] = _signature_due(config, sig, incs, count)
    for (command, area), incs in by_class.items():
        window = _window_count(incs, now_moment, config.class_window_days)
        project = len(incs)
        if window >= config.class_min_repeats or project >= config.class_project_repeats:
            item = _class_due(config, command, area, incs, project)
            due[item.key] = item
    return [due[key] for key in sorted(due)]


def _prune_snoozes(
    raw: Mapping[str, str], tasks: Sequence[Mapping[str, Any]], now_moment: datetime
) -> dict[str, str]:
    by_id = {str(task.get("id")): task for task in tasks if isinstance(task.get("id"), str)}
    active: dict[str, str] = {}
    for task_id, until in raw.items():
        task = by_id.get(task_id)
        if task is None or task.get("state") != "held":
            continue
        moment = _moment(until)
        if moment is None or moment <= now_moment:
            continue
        active[task_id] = until
    return active


def _blocked_keys(tasks: Sequence[Mapping[str, Any]], snoozed: Mapping[str, str]) -> set[str]:
    blocked: set[str] = set()
    for task in tasks:
        if task.get("source") != "inspection":
            continue
        key = _proposal_key(task)
        if key is None:
            continue
        state = task.get("state")
        if state == "cancelled":
            continue
        if state == "held":
            task_id = task.get("id")
            if isinstance(task_id, str) and task_id in snoozed:
                blocked.add(key)
            continue
        blocked.add(key)
    return blocked


def _count_for_key(key: str, grouped: list[Incident], now_moment: datetime, config: _Config) -> int:
    if key.startswith("class:"):
        return sum(
            1
            for incident in grouped
            if incident.area is not None and f"class:{incident.command}:{incident.area}" == key
        )
    return _window_count(
        [incident for incident in grouped if incident.signature == key],
        now_moment,
        config.window_days,
    )


def scan(
    env: Mapping[str, str],
    repo_root: Path,
    *,
    now: str | None = None,
    force: bool = False,
) -> list[str]:
    """Add due inspection proposals; return their task ids.

    At most ``maxProposed`` inspection tasks are ``proposed`` at once. A due
    signature beyond the cap waits for a later scan and nothing is dropped.

    The queue mutation and the read-modify-write of ``inspection.json`` happen
    inside one queue lock, so a concurrent :func:`snooze` cannot overwrite the
    state this scan saved (or the reverse).
    """

    store = QueueStore(env, repo_root)
    config = _config(store)
    if config.mode == "off":
        return []

    now_text = utc_now() if now is None else now
    now_moment = _moment(now_text)
    if now_moment is None:
        raise ValueError(f"now is not an ISO timestamp: {now_text!r}")

    preview = _load_state(store)
    last_scan = _moment(preview.last_scan)
    if not force and last_scan is not None and now_moment - last_scan < _HOUR:
        return []

    grouped = _group_incidents(GateRunLog(store.directory).rows())
    due_by_key = {item.key: item for item in _due_items(grouped, now_moment, config)}
    added: list[str] = []

    def mutate(document: dict[str, Any]) -> None:
        state = _load_state(store)
        tasks: list[dict[str, Any]] = document["tasks"]

        snoozed = _prune_snoozes(state.snoozed, tasks, now_moment)
        expired = set(state.snoozed) - set(snoozed)
        by_id = {task["id"]: task for task in tasks if isinstance(task.get("id"), str)}
        for task_id in sorted(expired):
            task = by_id.get(task_id)
            if task is None or task.get("state") != "held":
                continue
            key = _proposal_key(task)
            if key is not None and key in due_by_key:
                # Still repeating at the due threshold: the same task goes
                # back to proposed, so it counts toward the cap and no
                # duplicate is added for the same key.
                task["state"] = "proposed"
            else:
                # No longer repeating: cancel quietly. The marker keeps this
                # cancellation from counting as a rejection, so the key can
                # be proposed again as soon as it starts repeating.
                task["state"] = "cancelled"
                task["inspectionCancelled"] = "snooze-expired"

        blocked = _blocked_keys(tasks, snoozed)

        rejected = dict(state.rejected)
        for task in tasks:
            if task.get("source") != "inspection" or task.get("state") != "cancelled":
                continue
            if task.get("inspectionCancelled") == "snooze-expired":
                continue
            key = _proposal_key(task)
            if key is None or key in blocked or key in rejected:
                continue
            count = _count_for_key(key, grouped, now_moment, config)
            if count > 0:
                rejected[key] = count

        proposed = sum(
            1
            for task in tasks
            if task.get("source") == "inspection" and task.get("state") == "proposed"
        )
        room = max(0, config.max_proposed - proposed)
        chosen: list[_Due] = []
        for item in due_by_key.values():
            if len(chosen) >= room:
                break
            if item.key in blocked:
                continue
            recorded = rejected.get(item.key)
            if recorded is not None:
                if item.count < 2 * recorded:
                    continue
                rejected.pop(item.key, None)
            chosen.append(item)

        if chosen:
            next_number = 1 + max((int(task["id"].split("-", 1)[1]) for task in tasks), default=0)
            records = [
                _normalize_task(item.task, f"T-{next_number + offset:03d}")
                for offset, item in enumerate(chosen)
            ]
            tasks.extend(records)
            document["nextId"] = next_number + len(records)
            added.extend(record["id"] for record in records)

        _save_state(
            store,
            _State(snoozed=snoozed, rejected=rejected, last_scan=now_text),
        )

    store.edit(mutate)
    return added


def snooze(env: Mapping[str, str], repo_root: Path, task_id: str, days: int = 14) -> None:
    """Hold a proposed inspection task; a later scan proposes it again if it repeats."""

    if isinstance(days, bool) or not isinstance(days, int) or days < 1:
        raise ValueError("days must be a positive integer")
    store = QueueStore(env, repo_root)
    now_moment = _moment(utc_now())
    if now_moment is None:  # pragma: no cover - utc_now always parses
        raise InspectionError("cannot read the current time")
    until = _iso(now_moment + timedelta(days=days))

    def mutate(document: dict[str, Any]) -> None:
        state = _load_state(store)
        for task in document["tasks"]:
            if task.get("id") != task_id:
                continue
            if task.get("state") != "proposed":
                raise QueueStateError(
                    f"task {task_id} is {task.get('state')}, not proposed; nothing to snooze"
                )
            task["state"] = "held"
            state.snoozed[task_id] = until
            _save_state(store, state)
            return
        raise QueueNotFoundError(f"no task {task_id} in the queue")

    store.edit(mutate)
