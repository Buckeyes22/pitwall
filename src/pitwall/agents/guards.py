"""The guard registry: entries, gate measures and "did not hold" (spec 9.3, 9.4).

The registry is one tracked JSON file (``config.inspection.registryPath``,
default ``.pitwall/guards.json``). This module is the pure half of the guard
work: it validates and renders the document, builds one entry, adds entries
and retires them in memory, computes a gate guard's measures from
``gate-runs.jsonl`` rows, and reports guards that did not hold. The runtime
commit that writes the file is a later task; nothing here runs git or touches
the merge path.

Standard library only, like the rest of ``pitwall.agents``.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

__all__ = [
    "GuardsError",
    "did_not_hold",
    "guard_measures",
    "read_registry",
    "registry_entry",
    "render_registry",
    "with_entry",
    "with_state",
]

_SCHEMA_VERSION = 1
_DEFAULT_PATH = ".pitwall/guards.json"
_EXPLANATION_LIMIT = 300
_KINDS = frozenset({"gate", "instruction", "nothing"})
_STATES = frozenset({"active", "retired"})


class GuardsError(ValueError):
    """The guard registry on disk (or a value about to go into it) is invalid."""


class _IncidentLike(Protocol):
    """The fields of ``inspection.Incident`` that matching reads."""

    signature: str
    command: str
    area: str | None
    at: str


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


def _text(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise GuardsError(f"guard {field} must be a non-empty string")
    if "\n" in value or "\r" in value:
        raise GuardsError(f"guard {field} must be one line")
    return value


def _optional_text(value: Any, field: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise GuardsError(f"guard {field} must be a non-empty string or null")
    if "\n" in value or "\r" in value:
        raise GuardsError(f"guard {field} must be one line")
    return value


def _explanation(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise GuardsError("guard explanation must be one non-empty sentence")
    if len(value) > _EXPLANATION_LIMIT:
        raise GuardsError(
            f"guard explanation must be at most {_EXPLANATION_LIMIT} characters, got {len(value)}"
        )
    if "\n" in value or "\r" in value:
        raise GuardsError("guard explanation must be one sentence on one line")
    return value


def _timestamp(value: Any, field: str) -> str:
    text = _text(value, field)
    if _moment(text) is None:
        raise GuardsError(f"guard {field} must be an ISO timestamp")
    return text


def _validate_gate(value: Any) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise GuardsError("guard gate must be an object with argv and test")
    argv = value.get("argv")
    if (
        not isinstance(argv, list)
        or not argv
        or not all(isinstance(item, str) and item for item in argv)
    ):
        raise GuardsError("guard gate argv must be a non-empty array of strings")
    test = _text(value.get("test"), "gate test")
    return {"argv": list(argv), "test": test}


def _validate_entry(value: Any) -> dict[str, Any]:
    """Return a normalized copy of one entry; raise ``GuardsError`` if it is invalid."""

    if not isinstance(value, Mapping):
        raise GuardsError("guard entry must be an object")
    guard_id = _text(value.get("id"), "id")
    title = _text(value.get("title"), "title")
    explanation = _explanation(value.get("explanation"))
    kind = value.get("kind")
    if not isinstance(kind, str) or kind not in _KINDS:
        raise GuardsError(f"guard kind must be one of {', '.join(sorted(_KINDS))}")

    guards = value.get("guards")
    if not isinstance(guards, Mapping):
        raise GuardsError("guard guards must be an object naming a signature or a class and area")
    signature = _optional_text(guards.get("signature"), "signature")
    failure_class = _optional_text(guards.get("class"), "class")
    area = _optional_text(guards.get("area"), "area")
    if signature is None and (failure_class is None or area is None):
        raise GuardsError("guard entry must name a signature or a class and an area")

    gate = value.get("gate")
    if kind == "gate":
        gate = _validate_gate(gate)
    elif gate is not None:
        raise GuardsError(f"guard gate must be null for a {kind} guard")

    task_id = _text(value.get("taskId"), "taskId")
    date = _timestamp(value.get("date"), "date")
    state = value.get("state")
    if not isinstance(state, str) or state not in _STATES:
        raise GuardsError(f"guard state must be one of {', '.join(sorted(_STATES))}")

    return {
        "id": guard_id,
        "title": title,
        "explanation": explanation,
        "kind": kind,
        "guards": {"signature": signature, "class": failure_class, "area": area},
        "gate": gate,
        "taskId": task_id,
        "date": date,
        "state": state,
    }


def _validate_document(value: Any) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise GuardsError("guard registry must be an object")
    if type(value.get("schemaVersion")) is not int or value.get("schemaVersion") != _SCHEMA_VERSION:
        raise GuardsError(f"guard registry must have schemaVersion {_SCHEMA_VERSION}")
    raw_guards = value.get("guards")
    if not isinstance(raw_guards, list):
        raise GuardsError("guard registry guards must be an array")
    entries: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in raw_guards:
        entry = _validate_entry(item)
        if entry["id"] in seen:
            raise GuardsError(f"duplicate guard id {entry['id']!r}")
        seen.add(entry["id"])
        entries.append(entry)
    return {"schemaVersion": _SCHEMA_VERSION, "guards": entries}


def _registry_path(repo_root: Path, relative_path: str) -> Path:
    """Resolve the registry path and refuse anything that leaves ``repo_root``."""

    if not isinstance(relative_path, str) or not relative_path.strip():
        raise GuardsError("guard registry path must be a non-empty string")
    root = Path(repo_root).resolve()
    candidate = Path(relative_path)
    if candidate.is_absolute():
        raise GuardsError(f"guard registry path {relative_path!r} must be relative to {root}")
    try:
        target = (root / candidate).resolve()
    except OSError as exc:  # pragma: no cover - resolve rarely fails
        raise GuardsError(f"cannot resolve guard registry path {relative_path!r}: {exc}") from exc
    if target == root or not target.is_relative_to(root):
        raise GuardsError(f"guard registry path {relative_path!r} leaves the repository {root}")
    return target


def _corrupt(path: Path, detail: str) -> GuardsError:
    return GuardsError(
        f"corrupt guard registry {path}: {detail}; "
        f"restore it with git checkout -- {path} (or from version control)"
    )


def read_registry(repo_root: Path, relative_path: str = _DEFAULT_PATH) -> dict[str, Any]:
    """Read and validate the registry; a missing file is an empty document.

    A corrupt file raises :class:`GuardsError` naming the path and a restore
    hint, and repairs nothing.
    """

    path = _registry_path(repo_root, relative_path)
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return {"schemaVersion": _SCHEMA_VERSION, "guards": []}
    except OSError as exc:
        raise GuardsError(f"cannot read guard registry {path}: {exc}") from exc
    try:
        document = json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise _corrupt(path, str(exc)) from exc
    try:
        return _validate_document(document)
    except GuardsError as exc:
        raise _corrupt(path, str(exc)) from exc


def registry_entry(
    *,
    guard_id: str,
    title: str,
    explanation: str,
    kind: str,
    signature: str | None,
    command: str | None,
    area: str | None,
    gate: Mapping[str, Any] | None,
    task_id: str,
    date: str,
) -> dict[str, Any]:
    """Build and validate one active entry; ``command`` is stored as ``class``."""

    entry = {
        "id": guard_id,
        "title": title,
        "explanation": explanation,
        "kind": kind,
        "guards": {"signature": signature, "class": command, "area": area},
        "gate": dict(gate) if gate is not None else None,
        "taskId": task_id,
        "date": date,
        "state": "active",
    }
    return _validate_entry(entry)


def with_entry(document: Mapping[str, Any], entry: Mapping[str, Any]) -> dict[str, Any]:
    """Return a new document with ``entry`` appended; a duplicate id raises."""

    current = _validate_document(document)
    fresh = _validate_entry(entry)
    if any(existing["id"] == fresh["id"] for existing in current["guards"]):
        raise GuardsError(f"duplicate guard id {fresh['id']!r}")
    return {
        "schemaVersion": _SCHEMA_VERSION,
        "guards": [*current["guards"], fresh],
    }


def with_state(document: Mapping[str, Any], guard_id: str, state: str) -> dict[str, Any]:
    """Return a new document with one entry's state changed; the entry is kept."""

    if state not in _STATES:
        raise GuardsError(f"guard state must be one of {', '.join(sorted(_STATES))}")
    current = _validate_document(document)
    entries: list[dict[str, Any]] = []
    found = False
    for existing in current["guards"]:
        if existing["id"] == guard_id:
            entries.append({**existing, "state": state})
            found = True
        else:
            entries.append(existing)
    if not found:
        raise GuardsError(f"no guard {guard_id!r} in the registry")
    return {"schemaVersion": _SCHEMA_VERSION, "guards": entries}


def render_registry(document: Mapping[str, Any]) -> str:
    """Stable JSON text so a registry change is a minimal diff."""

    return json.dumps(_validate_document(document), indent=2, sort_keys=True) + "\n"


def guard_measures(entry: Mapping[str, Any], rows: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """Compute a gate guard's measures from gate-run rows; never written back.

    Every row after the entry's date counts as a run. A caught failure is a red
    row after the date whose failing command is the guard's own gate command
    and whose error text names the guard's test id. Other kinds measure zero.
    """

    validated = _validate_entry(entry)
    gate = validated["gate"]
    if validated["kind"] != "gate" or gate is None:
        return {"caughtSinceBuilt": 0, "runsSinceBuilt": 0, "lastRed": None}

    built = _moment(validated["date"])
    if built is None:  # pragma: no cover - validated above
        raise GuardsError("guard date must be an ISO timestamp")
    command = " ".join(gate["argv"])
    test = gate["test"]

    runs = 0
    caught = 0
    last_red: str | None = None
    last_red_moment: datetime | None = None
    for row in rows:
        at = row.get("at")
        moment = _moment(at)
        if moment is None or moment <= built:
            continue
        runs += 1
        if row.get("green") is not False:
            continue
        if row.get("command") != command:
            continue
        error = row.get("error")
        if not isinstance(error, str) or test not in error:
            continue
        caught += 1
        if last_red_moment is None or moment > last_red_moment:
            last_red_moment = moment
            last_red = at if isinstance(at, str) else None
    return {"caughtSinceBuilt": caught, "runsSinceBuilt": runs, "lastRed": last_red}


def _matches(
    incident: _IncidentLike,
    *,
    signature: str | None,
    failure_class: str | None,
    area: str | None,
) -> bool:
    if signature is not None:
        return bool(incident.signature == signature)
    return bool(incident.command == failure_class and incident.area == area)


def did_not_hold(
    entries: Sequence[Mapping[str, Any]], found: Iterable[_IncidentLike]
) -> list[dict[str, Any]]:
    """Report active guards whose signature or class and area returned after them.

    An entry with a signature is matched by signature; one with only a class
    and area is matched by (command, area). Only incidents after the entry's
    date count, and only entries with at least one match are returned.
    """

    incidents = list(found)
    report: list[dict[str, Any]] = []
    for raw in entries:
        entry = _validate_entry(raw)
        if entry["state"] != "active":
            continue
        built = _moment(entry["date"])
        if built is None:  # pragma: no cover - validated above
            raise GuardsError("guard date must be an ISO timestamp")
        guards = entry["guards"]
        signature: str | None = guards["signature"]
        failure_class: str | None = guards["class"]
        area: str | None = guards["area"]
        matched = "signature" if signature is not None else "class-area"

        count = 0
        for incident in incidents:
            moment = _moment(incident.at)
            if moment is None or moment <= built:
                continue
            if _matches(
                incident,
                signature=signature,
                failure_class=failure_class,
                area=area,
            ):
                count += 1
        if count:
            report.append(
                {
                    "guardId": entry["id"],
                    "title": entry["title"],
                    "matched": matched,
                    "incidents": count,
                }
            )
    return report
