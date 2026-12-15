"""Append-only outcome labels bound to recorded dispatches (R20).

``outcomes/labels.jsonl`` under the routing state root is private, versioned and
never rewritten. A ``label`` binds one verdict to one recorded dispatch, its result
digest and its selected artifact. A ``correction`` amends or retracts an earlier
label by ``labelId``. A ``reversal`` records a rollback, a regression or reopened
work for a labelled dispatch. :func:`current_view` replays the records in file
order and :func:`report` counts audit coverage. Nothing here promotes a model,
infers a historical label or writes a curated model card.

The module stays importable from lightweight CLI paths: it imports only the
standard library and the result, run-store and path helpers.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import result
from .paths import state_root
from .run_store import append_jsonl, find_run, list_runs, utc_now

__all__ = [
    "DIFFICULTY",
    "INDEPENDENT",
    "REVERSAL_REASONS",
    "SCHEMA_VERSION",
    "SOURCES",
    "TASK_CLASSES",
    "VERDICTS",
    "OutcomeError",
    "bind",
    "current_view",
    "labels_path",
    "read_records",
    "record_correction",
    "record_label",
    "record_reversal",
    "report",
]

SCHEMA_VERSION = 1
TASK_CLASSES = (
    "code-repair",
    "review-planted-defect",
    "extraction",
    "constrained-edit",
    "tool-use",
    "ambiguous",
    "multi-step",
    "impossible",
    "other",
)
DIFFICULTY = ("low", "medium", "high", "unknown")
VERDICTS = ("accepted", "rejected", "unresolved")
SOURCES = ("machine-check", "blinded-review", "human", "self-report")
#: Every source but the dispatch's own self-assessment.
INDEPENDENT = tuple(source for source in SOURCES if source != "self-report")
REVERSAL_REASONS = ("rollback", "regression", "reopened")

#: Statuses of an effective label in the current view.
_STATUSES = ("verified", "accepted-unaudited", "rejected", "unresolved", "reversed", "invalid")
_STATUS_KEYS = {
    "verified": "verified",
    "accepted-unaudited": "acceptedUnaudited",
    "rejected": "rejected",
    "unresolved": "unresolved",
    "reversed": "reversed",
    "invalid": "invalid",
}
#: Attempt verdicts of an answer-bearing completion.
_ANSWER_BEARING = frozenset({"usable", "verified", "needs-verification"})

#: Record keys of the label fields, by the keyword argument that sets them.
_RECORD_NAMES = {
    "verdict": "verdict",
    "source": "source",
    "task_class": "taskClass",
    "difficulty": "difficulty",
    "reason": "reason",
    "evidence_ref": "evidenceRef",
    "fix_rounds": "fixRounds",
    "minutes": "minutes",
}
_ARGUMENT_NAMES = {record: argument for argument, record in _RECORD_NAMES.items()}
_FIELDS = tuple(_RECORD_NAMES.values())
_DEFAULTS: dict[str, Any] = {
    "difficulty": "unknown",
    "reason": None,
    "evidenceRef": None,
    "fixRounds": 0,
    "minutes": None,
}
_LABEL_KEYS = {"schemaVersion", "kind", "labelId", "recordedAt", "subject", *_FIELDS}
_CORRECTION_KEYS = {"schemaVersion", "kind", "labelId", "recordedAt", "retract"}
_REVERSAL_KEYS = {"schemaVersion", "kind", "labelId", "dispatchId", "reason", "recordedAt"}
_SUBJECT_KEYS = {
    "dispatchId",
    "workflowId",
    "taskId",
    "attempt",
    "resultDigest",
    "artifact",
    "attemptVerdict",
    "identity",
    "reportedModel",
    "harness",
    "requestedModel",
    "route",
}
_UNLABELED = "unlabeled"
#: The ``route`` object of a result document: its required fields, its optional ones, and
#: where its effort may come from. The same shape as ``result.validate_result`` accepts.
_ROUTE_REQUIRED = frozenset({"spec", "name", "harness", "model", "endpointHost"})
_ROUTE_FIELDS = _ROUTE_REQUIRED | {"effort", "effortSource"}
_ROUTE_EFFORT_SOURCES = (None, "route", "harness", "caller")

_TEXT_LIMIT = 200
_LINE_BREAKS = ("\n", "\r", "\v", "\f", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029")
_SHA256 = re.compile(r"[0-9a-f]{64}")
#: ``scheme://user:password@``: a URL that embeds its credentials.
_CREDENTIALS = re.compile(r"[A-Za-z][A-Za-z0-9+.\-]*://[^/\s@]*:[^/\s@]+@")


class OutcomeError(ValueError):
    """A label, correction or reversal cannot be recorded, or the store is unreadable."""


def labels_path(env: Mapping[str, str]) -> Path:
    """The append-only ``outcomes/labels.jsonl`` under the routing state root."""

    return state_root(env) / "outcomes" / "labels.jsonl"


def _choice(name: str, value: Any, choices: Sequence[str]) -> str:
    if not isinstance(value, str) or value not in choices:
        raise OutcomeError(f"{name} must be one of {', '.join(choices)}")
    return value


def _text(name: str, value: Any) -> str | None:
    """A stripped single line of at most 200 characters, or ``None`` when blank."""

    if value is None:
        return None
    if not isinstance(value, str):
        raise OutcomeError(f"{name} must be a string or null")
    text = value.strip()
    if not text:
        return None
    if len(text) > _TEXT_LIMIT or any(mark in text for mark in _LINE_BREAKS):
        raise OutcomeError(f"{name} must be a single line of at most {_TEXT_LIMIT} characters")
    return text


def _count(name: str, value: Any) -> int:
    if type(value) is not int or value < 0:
        raise OutcomeError(f"{name} must be a non-negative integer")
    return value


def _minutes(value: Any) -> int | float | None:
    if value is None:
        return None
    if (
        isinstance(value, bool)
        or not isinstance(value, int | float)
        or not math.isfinite(value)
        or value < 0
    ):
        raise OutcomeError("minutes must be a finite non-negative number or null")
    return value


def _validate_field(name: str, value: Any) -> Any:
    """One normalized label field; every label, correction and read validates with it."""

    argument = _ARGUMENT_NAMES[name]
    if name == "verdict":
        return _choice(argument, value, VERDICTS)
    if name == "source":
        return _choice(argument, value, SOURCES)
    if name == "taskClass":
        return _choice(argument, value, TASK_CLASSES)
    if name == "difficulty":
        return _choice(argument, value, DIFFICULTY)
    if name == "reason":
        return _text(argument, value)
    if name == "evidenceRef":
        reference = _text(argument, value)
        if reference is not None and _CREDENTIALS.search(reference) is not None:
            raise OutcomeError("evidence_ref must not embed credentials (user:password@)")
        return reference
    if name == "fixRounds":
        return _count(argument, value)
    return _minutes(value)


def _validate_fields(values: Mapping[str, Any]) -> dict[str, Any]:
    """Every label field, normalized and checked together."""

    fields = {
        name: _validate_field(name, values.get(name, _DEFAULTS.get(name))) for name in _FIELDS
    }
    if fields["verdict"] == "rejected" and fields["reason"] is None:
        raise OutcomeError("a rejected label requires a reason")
    return fields


def _keeps_the_current_value(name: str, current: Any, new: Any) -> bool:
    """Whether a corrected field keeps the label's current value, normalized as the store does."""

    return bool(_validate_field(name, current) == _validate_field(name, new))


def _moment(value: str) -> datetime | None:
    """Parse an ISO-8601 time, treating a missing offset as UTC; ``None`` if invalid."""

    try:
        parsed = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
    except ValueError:
        return None
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)


def _timestamp(now: str | None) -> str:
    if now is None:
        return utc_now()
    moment = _moment(now)
    if moment is None:
        raise OutcomeError(f"now must be an ISO-8601 time, got {now!r}")
    return moment.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _uuid(value: Any, name: str) -> str:
    if not isinstance(value, str):
        raise OutcomeError(f"{name} must be a UUID string")
    try:
        canonical = str(uuid.UUID(value))
    except ValueError as exc:
        raise OutcomeError(f"{name} must be a UUID string") from exc
    if canonical != value:
        raise OutcomeError(f"{name} must be a canonical UUID string")
    return value


def _artifact(run_dir: Path) -> dict[str, Any]:
    """The deliverable a label binds to: the change, else the answer, else nothing."""

    for kind, name in (("change", "changes.patch"), ("answer", "stdout.log")):
        path = run_dir / name
        try:
            if path.is_symlink() or not path.is_file():
                continue
            content = path.read_bytes()
        except OSError:
            continue
        if content:
            return {"kind": kind, "name": name, "sha256": hashlib.sha256(content).hexdigest()}
    return {"kind": "none"}


def _attempt(root: Path, document: Mapping[str, Any]) -> int | None:
    """The 1-based position of the dispatch in its workflow or queue task's attempts."""

    workflow_id, task_id = document["workflowId"], document["taskId"]
    if not workflow_id or not task_id:
        return None
    try:
        attempts = result._task_record(root, workflow_id, task_id)["attempts"]
        return next(
            index
            for index, attempt in enumerate(attempts, 1)
            if attempt["dispatchId"] == document["dispatchId"]
        )
    except OSError, ValueError, KeyError, IndexError, TypeError, AttributeError, StopIteration:
        return None


def _read_result(run_dir: Path) -> dict[str, Any]:
    """The run's schema-versioned result document; ``OutcomeError`` when it has none."""

    name = run_dir.name
    try:
        document = json.loads((run_dir / "result.json").read_bytes())
    except FileNotFoundError as exc:
        raise OutcomeError(f"run {name} has no recorded result") from exc
    except (OSError, ValueError) as exc:
        raise OutcomeError(f"result of run {name} is unreadable") from exc
    if not isinstance(document, dict):
        raise OutcomeError(f"run {name} has no schema-versioned result")
    version = document.get("schemaVersion")
    if type(version) is not int or version != SCHEMA_VERSION:
        raise OutcomeError(f"run {name} has no schema-versioned result")
    try:
        result.validate_result(document)
    except ValueError as exc:
        raise OutcomeError(f"result of run {name} is invalid: {exc}") from exc
    if document["dispatchId"] != name:
        raise OutcomeError(f"result of run {name} belongs to dispatch {document['dispatchId']!r}")
    return document


def bind(env: Mapping[str, str], dispatch_id: str) -> dict[str, Any]:
    """The facts a label binds to for the recorded dispatch *dispatch_id*.

    Raises :class:`OutcomeError` when the run is missing, *dispatch_id* is an
    ambiguous prefix, the run is unfinished or it carries no schema-versioned
    result; the first two carry the message of :func:`find_run`. A missing or
    unreadable ``outcome.json`` leaves the identity unknown instead of failing:
    the label can still be recorded, it just never counts as verified.
    """

    if not isinstance(dispatch_id, str) or not dispatch_id:
        raise OutcomeError("dispatch id must be a non-empty string")
    try:
        run_dir = find_run(env, dispatch_id)
    except FileNotFoundError as exc:
        # find_run's own message tells a missing run from an ambiguous prefix.
        raise OutcomeError(str(exc)) from exc
    except OSError as exc:
        raise OutcomeError(f"run {dispatch_id!r} not found") from exc
    document = _read_result(run_dir)
    try:
        evidence = result.read_evidence(run_dir, document)
    except result.ResultError:
        evidence = None
    return {
        "dispatchId": run_dir.name,
        "workflowId": document["workflowId"],
        "taskId": document["taskId"],
        "attempt": _attempt(state_root(env), document),
        "resultDigest": result.result_digest(document),
        "artifact": _artifact(run_dir),
        "attemptVerdict": result.inspect_decision(run_dir),
        "identity": "unknown" if evidence is None else evidence["identity"],
        "reportedModel": None if evidence is None else evidence["reportedModel"],
        "harness": document["provider"],
        "requestedModel": document["requestedModel"],
        "route": document.get("route"),
    }


def record_label(
    env: Mapping[str, str],
    dispatch_id: str,
    *,
    verdict: str,
    source: str,
    task_class: str,
    difficulty: str = "unknown",
    reason: str | None = None,
    evidence_ref: str | None = None,
    fix_rounds: int = 0,
    minutes: int | float | None = None,
    now: str | None = None,
) -> dict[str, Any]:
    """Append one label that binds *verdict* to the recorded dispatch *dispatch_id*.

    ``now`` is an ISO-8601 time and defaults to the current UTC time. Every field
    is validated, and nothing is written, before the run is read.
    """

    fields = _validate_fields(
        {
            "verdict": verdict,
            "source": source,
            "taskClass": task_class,
            "difficulty": difficulty,
            "reason": reason,
            "evidenceRef": evidence_ref,
            "fixRounds": fix_rounds,
            "minutes": minutes,
        }
    )
    recorded_at = _timestamp(now)
    record = {
        "schemaVersion": SCHEMA_VERSION,
        "kind": "label",
        "labelId": str(uuid.uuid4()),
        "recordedAt": recorded_at,
        "subject": bind(env, dispatch_id),
        **fields,
    }
    append_jsonl(labels_path(env), record)
    return record


def _live_label(replay: _Replay, label_id: str) -> dict[str, Any] | None:
    return replay.labels.get(label_id) if isinstance(label_id, str) else None


def record_correction(
    env: Mapping[str, str],
    label_id: str,
    *,
    retract: bool = False,
    now: str | None = None,
    **fields: Any,
) -> dict[str, Any]:
    """Append a correction that amends the label *label_id*, or retracts it.

    Only the label fields of :func:`record_label` may change. A retraction carries
    no field changes and removes the label from the current view; the file is
    still only appended to.
    """

    if type(retract) is not bool:
        raise OutcomeError("retract must be a boolean")
    changes: dict[str, Any] = {}
    for argument, value in fields.items():
        name = _RECORD_NAMES.get(argument)
        if name is None:
            raise OutcomeError(
                f"a correction may only change {', '.join(_RECORD_NAMES)}, not {argument!r}"
            )
        changes[name] = value
    records, _ = read_records(env)
    replay = _replay(records)
    label = _live_label(replay, label_id)
    if label is None:
        raise OutcomeError(f"unknown label {label_id!r}")
    record: dict[str, Any] = {
        "schemaVersion": SCHEMA_VERSION,
        "kind": "correction",
        "labelId": label_id,
        "recordedAt": _timestamp(now),
    }
    if retract:
        if changes:
            raise OutcomeError("a retraction cannot also change label fields")
        record["retract"] = True
    else:
        if not changes:
            raise OutcomeError("a correction must change at least one label field")
        merged = _validate_fields({**{name: label[name] for name in _FIELDS}, **changes})
        if all(_keeps_the_current_value(name, label[name], merged[name]) for name in changes):
            raise OutcomeError("a correction must change at least one label field")
        record["retract"] = False
        record.update({name: merged[name] for name in changes})
    append_jsonl(labels_path(env), record)
    return record


def record_reversal(
    env: Mapping[str, str], dispatch_id: str, *, reason: str, now: str | None = None
) -> dict[str, Any]:
    """Append a reversal (rollback, regression or reopened work) for a labelled dispatch.

    *dispatch_id* may be an unambiguous prefix of the labelled run's id, and the
    run itself need not still exist.
    """

    _choice("reason", reason, REVERSAL_REASONS)
    records, _ = read_records(env)
    replay = _replay(records)
    matches = (
        sorted(name for name in replay.dispatches if name.startswith(dispatch_id))
        if isinstance(dispatch_id, str) and dispatch_id
        else []
    )
    if not matches:
        raise OutcomeError(f"dispatch {dispatch_id!r} has no label to reverse")
    if len(matches) != 1:
        raise OutcomeError(f"dispatch {dispatch_id!r} is ambiguous: {', '.join(matches[:10])}")
    record = {
        "schemaVersion": SCHEMA_VERSION,
        "kind": "reversal",
        "labelId": replay.dispatches[matches[0]][-1],
        "dispatchId": matches[0],
        "reason": reason,
        "recordedAt": _timestamp(now),
    }
    append_jsonl(labels_path(env), record)
    return record


def _validate_subject(value: Any) -> None:
    if not isinstance(value, dict) or set(value) != _SUBJECT_KEYS:
        raise OutcomeError("subject fields mismatch")
    dispatch_id = value["dispatchId"]
    if not isinstance(dispatch_id, str) or not dispatch_id:
        raise OutcomeError("subject dispatchId must be a non-empty string")
    for name in ("workflowId", "taskId", "reportedModel"):
        item = value[name]
        if item is not None and (not isinstance(item, str) or not item):
            raise OutcomeError(f"subject {name} must be a non-empty string or null")
    attempt = value["attempt"]
    if attempt is not None and (type(attempt) is not int or attempt < 1):
        raise OutcomeError("subject attempt must be a positive integer or null")
    if (
        not isinstance(value["resultDigest"], str)
        or _SHA256.fullmatch(value["resultDigest"]) is None
    ):
        raise OutcomeError("subject resultDigest must be a SHA-256 digest")
    artifact = value["artifact"]
    if not isinstance(artifact, dict):
        raise OutcomeError("subject artifact must be an object")
    kind = artifact.get("kind")
    if kind == "none":
        if set(artifact) != {"kind"}:
            raise OutcomeError("an artifact of kind none carries only its kind")
    elif kind in {"change", "answer"}:
        file_name = artifact.get("name")
        if (
            set(artifact) != {"kind", "name", "sha256"}
            or not isinstance(file_name, str)
            or not file_name
            or Path(file_name).name != file_name
            or not isinstance(artifact["sha256"], str)
            or _SHA256.fullmatch(artifact["sha256"]) is None
        ):
            raise OutcomeError("subject artifact must name one file and its SHA-256 digest")
    else:
        raise OutcomeError("subject artifact kind must be change, answer or none")
    verdict = value["attemptVerdict"]
    if not isinstance(verdict, str) or not verdict:
        raise OutcomeError("subject attemptVerdict must be a non-empty string")
    _choice("subject identity", value["identity"], result.CHOICES["identity"])
    for name in ("harness", "requestedModel"):
        item = value[name]
        if not isinstance(item, str) or not item:
            raise OutcomeError(f"subject {name} must be a non-empty string")
    _validate_route(value["route"])


def _validate_route(route: Any) -> None:
    """The route object a result may carry, or null when the dispatch used no route."""

    if route is None:
        return
    if not isinstance(route, dict) or not _ROUTE_REQUIRED <= set(route) <= _ROUTE_FIELDS:
        raise OutcomeError(
            "subject route must be null or contain spec, name, harness, model, "
            "endpointHost and only known fields"
        )
    for name in ("spec", "name", "harness", "model"):
        if not isinstance(route[name], str) or not route[name]:
            raise OutcomeError(f"subject route {name} must be a non-empty string")
    for name in ("endpointHost", "effort"):
        if route.get(name) is not None and not isinstance(route[name], str):
            raise OutcomeError(f"subject route {name} must be a string or null")
    if route.get("effortSource") not in _ROUTE_EFFORT_SOURCES:
        raise OutcomeError("subject route effortSource must be route, harness, caller, or null")


def _validate_record(value: Any) -> dict[str, Any]:
    """One parsed line of the store; ``OutcomeError`` when it is not a version 1 record."""

    if not isinstance(value, dict):
        raise OutcomeError("record must be an object")
    version = value.get("schemaVersion")
    if type(version) is not int or version != SCHEMA_VERSION:
        raise OutcomeError("unsupported record schema version")
    if not isinstance(value.get("recordedAt"), str) or _moment(value["recordedAt"]) is None:
        raise OutcomeError("recordedAt must be an ISO-8601 time")
    kind = value.get("kind")
    if kind == "label":
        if set(value) != _LABEL_KEYS:
            raise OutcomeError("label record fields mismatch")
        _uuid(value["labelId"], "labelId")
        _validate_subject(value["subject"])
        _validate_fields({name: value[name] for name in _FIELDS})
    elif kind == "correction":
        missing = _CORRECTION_KEYS - set(value)
        changed = set(value) - _CORRECTION_KEYS
        if missing or not changed <= set(_FIELDS):
            raise OutcomeError("correction record fields mismatch")
        _uuid(value["labelId"], "labelId")
        if type(value["retract"]) is not bool:
            raise OutcomeError("correction retract must be a boolean")
        if value["retract"]:
            if changed:
                raise OutcomeError("a retraction carries no field changes")
        elif not changed:
            raise OutcomeError("a correction must change at least one label field")
        for name in changed:
            _validate_field(name, value[name])
    elif kind == "reversal":
        if set(value) != _REVERSAL_KEYS:
            raise OutcomeError("reversal record fields mismatch")
        _uuid(value["labelId"], "labelId")
        if not isinstance(value["dispatchId"], str) or not value["dispatchId"]:
            raise OutcomeError("reversal dispatchId must be a non-empty string")
        _choice("reason", value["reason"], REVERSAL_REASONS)
    else:
        raise OutcomeError(f"unknown record kind {kind!r}")
    return value


def read_records(env: Mapping[str, str]) -> tuple[list[dict[str, Any]], int]:
    """Every valid record in file order, and how many lines failed validation.

    A malformed line, a foreign ``schemaVersion`` or a record that fails
    validation only counts as invalid. ``OutcomeError`` is raised only when the
    file itself cannot be read.
    """

    path = labels_path(env)
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return [], 0
    except OSError as exc:
        raise OutcomeError(f"outcome records {path} are unreadable: {exc.strerror or exc}") from exc
    records: list[dict[str, Any]] = []
    invalid = 0
    for line in raw.split(b"\n"):
        if not line.strip():
            continue
        try:
            records.append(_validate_record(json.loads(line)))
        except ValueError:  # OutcomeError, JSONDecodeError and UnicodeDecodeError
            invalid += 1
    return records, invalid


@dataclass(frozen=True, slots=True)
class _Replay:
    """The store after replaying its corrections, reversals and retractions in order."""

    labels: dict[str, dict[str, Any]]  # live labels by labelId
    dispatches: dict[str, list[str]]  # dispatchId -> live label ids, oldest first
    reversals: dict[str, Mapping[str, Any]]  # reversed labelId -> its reversal record
    position: dict[str, int]  # labelId -> position of its line among the valid records


def _replay(records: Sequence[Mapping[str, Any]]) -> _Replay:
    labels: dict[str, dict[str, Any]] = {}
    dispatches: dict[str, list[str]] = {}
    reversals: dict[str, Mapping[str, Any]] = {}
    position: dict[str, int] = {}
    for index, record in enumerate(records):
        label_id = str(record["labelId"])
        kind = record["kind"]
        if kind == "label":
            labels[label_id] = dict(record)
            position[label_id] = index
            dispatches.setdefault(str(record["subject"]["dispatchId"]), []).append(label_id)
        elif kind == "correction":
            label = labels.get(label_id)
            if label is None:
                continue  # retracted earlier in the file
            if record["retract"]:
                del labels[label_id]
                dispatch_id = str(label["subject"]["dispatchId"])
                dispatches[dispatch_id].remove(label_id)
                if not dispatches[dispatch_id]:
                    del dispatches[dispatch_id]
                reversals.pop(label_id, None)
                continue
            changed = {name: record[name] for name in _FIELDS if name in record}
            try:
                merged = _validate_fields({**{name: label[name] for name in _FIELDS}, **changed})
            except OutcomeError:
                continue  # the amendment would break a label rule, such as a missing reason
            labels[label_id] = {**label, **merged}
        elif kind == "reversal" and label_id in labels:
            reversals[label_id] = record
    return _Replay(labels, dispatches, reversals, position)


def _broken_binding(root: Path, entry: Mapping[str, Any]) -> str | None:
    """Why the labelled dispatch no longer matches its result and artifact, or ``None``."""

    run_dir = root / "runs" / entry["dispatchId"]
    if run_dir.is_symlink() or not run_dir.is_dir():
        return "run-missing"
    try:
        current = json.loads((run_dir / "result.json").read_bytes())
    except OSError, ValueError:
        return "result-changed"
    if not isinstance(current, dict) or result.result_digest(current) != entry["resultDigest"]:
        return "result-changed"
    artifact = entry["artifact"]
    if artifact["kind"] == "none":
        return None
    path = run_dir / artifact["name"]
    try:
        if path.is_symlink():
            return "artifact-modified"
        if not path.is_file():
            return "artifact-missing"
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return "artifact-unreadable"
    return None if digest == artifact["sha256"] else "artifact-modified"


def _classify(
    root: Path, entry: Mapping[str, Any], reversal: Mapping[str, Any] | None
) -> tuple[str, str | None]:
    """The entry's status and, unless it is verified, why it is excluded."""

    if reversal is not None:
        return "reversed", f"reversal:{reversal['reason']}"
    if entry["verdict"] == "rejected":
        return "rejected", "rejected"
    if entry["verdict"] == "unresolved":
        return "unresolved", "unresolved"
    broken = _broken_binding(root, entry)
    if broken is not None:
        return "invalid", broken
    if entry["source"] not in INDEPENDENT:
        return "accepted-unaudited", "self-report"
    if entry["identity"] != "match":
        return "accepted-unaudited", f"identity-{entry['identity']}"
    if entry["attemptVerdict"] not in _ANSWER_BEARING:
        return "accepted-unaudited", f"attempt-verdict:{entry['attemptVerdict']}"
    if entry["artifact"]["kind"] == "none":
        return "accepted-unaudited", "no-bound-artifact"
    return "verified", None


def _entry(replay: _Replay, dispatch_id: str, root: Path) -> dict[str, Any]:
    label_id = replay.dispatches[dispatch_id][-1]
    label = replay.labels[label_id]
    reversal = replay.reversals.get(label_id)
    entry: dict[str, Any] = {
        **label["subject"],
        **{name: label[name] for name in _FIELDS},
        "labelId": label_id,
        "recordedAt": label["recordedAt"],
    }
    status, because = _classify(root, entry, reversal)
    entry["status"] = status
    if because is not None:
        entry["excludedBecause"] = because
    if reversal is not None:
        entry["reversal"] = {"reason": reversal["reason"], "recordedAt": reversal["recordedAt"]}
    return entry


def _rank(replay: _Replay, entry: Mapping[str, Any]) -> tuple[int, int]:
    attempt = entry["attempt"]
    return (-1 if attempt is None else attempt), replay.position[entry["labelId"]]


def current_view(
    env: Mapping[str, str], records: Sequence[Mapping[str, Any]] | None = None
) -> dict[str, Any]:
    """The effective labels after replaying corrections and reversals in file order.

    ``labels`` holds one entry per dispatch: its last label with every later
    correction applied, retracted labels removed. ``outcomes`` holds the entries
    that count: every standalone dispatch and, per workflow or queue task, only
    the label of its highest attempt (the others name it in ``supersededBy``).
    Each entry's ``status`` is ``verified``, ``accepted-unaudited``, ``rejected``,
    ``unresolved``, ``reversed`` or ``invalid``; every status but ``verified``
    comes with ``excludedBecause``. ``records`` defaults to :func:`read_records`
    and must hold valid records in file order. Nothing is written.
    """

    if records is None:
        records, _ = read_records(env)
    replay = _replay(records)
    root = state_root(env)
    entries = [_entry(replay, dispatch_id, root) for dispatch_id in sorted(replay.dispatches)]
    counted: list[dict[str, Any]] = []
    final: dict[tuple[str, str | None], dict[str, Any]] = {}
    for entry in entries:
        if entry["workflowId"] is None:
            counted.append(entry)
            continue
        key = (entry["workflowId"], entry["taskId"])
        if key not in final or _rank(replay, entry) > _rank(replay, final[key]):
            final[key] = entry
    counted.extend(final.values())
    for entry in entries:
        winner = final.get((entry["workflowId"], entry["taskId"]))
        if winner is not None and winner is not entry:
            entry["supersededBy"] = winner["dispatchId"]
    return {"labels": entries, "outcomes": sorted(counted, key=lambda entry: entry["dispatchId"])}


_COUNT_KEYS = (
    "eligible",
    "audited",
    "unaudited",
    "verified",
    "acceptedUnaudited",
    "rejected",
    "unresolved",
    "reversed",
    "invalid",
)


def _empty_counts() -> dict[str, Any]:
    """Zeroed report counts; ``coverage`` stays ``None`` until there is an eligible run."""

    counts: dict[str, Any] = dict.fromkeys(_COUNT_KEYS, 0)
    counts["coverage"] = None
    return counts


def report(env: Mapping[str, str], *, since: str | None = None) -> dict[str, Any]:
    """Audit coverage over finished runs, in total and per task class, harness and model.

    A run is eligible once it carries a schema-versioned result and, when *since*
    (an ISO-8601 time) is given, finished at or after it. It is audited when its
    effective label has an independent source. A run without a label is grouped
    under the task class ``unlabeled``. Nothing is written.
    """

    since_at = None
    if since is not None:
        since_at = _moment(since)
        if since_at is None:
            raise OutcomeError(f"since must be an ISO-8601 time, got {since!r}")
    records, invalid_lines = read_records(env)
    view = current_view(env, records)
    labelled = {entry["dispatchId"]: entry for entry in view["labels"]}
    counted = {entry["dispatchId"] for entry in view["outcomes"]}
    totals = _empty_counts()
    groups: dict[tuple[str, str, str], dict[str, Any]] = {}
    for run_dir in sorted(list_runs(env), key=lambda path: path.name):
        try:
            document = _read_result(run_dir)
        except OutcomeError:
            continue  # not finished, or its result predates the result schema
        if since_at is not None:
            finished = _moment(document["finishedAt"])
            if finished is None or finished < since_at:
                continue
        entry = labelled.get(run_dir.name)
        key = (
            _UNLABELED if entry is None else entry["taskClass"],
            document["provider"],
            document["requestedModel"],
        )
        for bucket in (totals, groups.setdefault(key, _empty_counts())):
            bucket["eligible"] += 1
            if entry is not None and entry["source"] in INDEPENDENT:
                bucket["audited"] += 1
            else:
                bucket["unaudited"] += 1
            if entry is not None and run_dir.name in counted:
                bucket[_STATUS_KEYS[entry["status"]]] += 1
    for bucket in (totals, *groups.values()):
        bucket["coverage"] = (
            None if bucket["eligible"] == 0 else bucket["audited"] / bucket["eligible"]
        )
    return {
        "since": since,
        **totals,
        "invalidLines": invalid_lines,
        "groups": [
            {"taskClass": key[0], "harness": key[1], "model": key[2], **groups[key]}
            for key in sorted(groups)
        ],
    }
