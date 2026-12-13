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
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from .evidence import EvidenceEntry, EvidenceStore, GateRunLog
from .gate_config import GateConfig, parse_gate_config
from .gates import NoGatesConfigured, _is_clean, run_gates
from .merge import _commit_env, _common_dir, _rev, ensure_integration, merge_lock
from .queue_store import QueueStore
from .run_store import atomic_write_json, utc_now
from .workspace import RepositoryLock, _run_git

__all__ = [
    "GuardsError",
    "did_not_hold",
    "guard_gate_argv",
    "guard_measures",
    "read_registry",
    "record_guard",
    "registry_entry",
    "render_registry",
    "retire_guard",
    "with_entry",
    "with_state",
]

_SCHEMA_VERSION = 1
_DEFAULT_PATH = ".pitwall/guards.json"
_EXPLANATION_LIMIT = 300
_KINDS = frozenset({"gate", "instruction", "nothing"})
_STATES = frozenset({"active", "retired"})
_GUARD_STATE_VERSION = 1
_GUARD_STEPS = ("commit", "gates")
_REPORT_NAME = "guard-report.json"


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


def guard_gate_argv(env: Mapping[str, str], repo_root: Path, task_id: str) -> list[str] | None:
    """Return a task's validated gate argv, or ``None`` for a non-gate guard.

    The report is read and validated exactly as :func:`record_guard` does; a
    missing, unreadable or invalid report raises :class:`GuardsError`.
    """

    if not isinstance(task_id, str) or not task_id:
        raise GuardsError("task id must be a non-empty string")
    store = QueueStore(env, Path(repo_root).resolve())
    report = _read_guard_report(store, task_id)
    if report["kind"] != "gate":
        return None
    gate = report["gate"]
    if not isinstance(gate, Mapping):
        raise GuardsError("gate report has no gate")
    argv = gate.get("argv")
    return [str(item) for item in argv] if isinstance(argv, list) else None


def record_guard(env: Mapping[str, str], repo_root: Path, task_id: str) -> None:
    """Commit one inspection task's validated guard report to the registry.

    The commit is made on the queue's integration branch, under the merge lock,
    and the ``quick`` gates are run on the new tip with the result recorded as
    merge-tip evidence. A task already recorded (in any state) is a no-op. The
    report is read from the queue's task directory, never from a worktree the
    executor wrote.
    """

    if not isinstance(task_id, str) or not task_id:
        raise GuardsError("task id must be a non-empty string")
    repo = Path(repo_root).resolve()
    store = QueueStore(env, repo)
    task = _find_task(store, task_id)

    def change(document: Mapping[str, Any]) -> dict[str, Any] | None:
        entries = document["guards"]
        if any(entry["taskId"] == task_id for entry in entries):
            return None
        report = _read_guard_report(store, task_id)
        return with_entry(document, _guard_entry(task, task_id, report))

    _runtime_commit(
        env,
        repo,
        store,
        state_path=store.directory / f"guard-state-{task_id}.json",
        key=task_id,
        message=f"pitwall: record guard {task_id}",
        change=change,
    )


def retire_guard(env: Mapping[str, str], repo_root: Path, guard_id: str) -> None:
    """Mark one registry entry retired on the integration branch; keep the entry.

    An unknown id raises :class:`GuardsError` and commits nothing; an entry that
    is already retired is a no-op.
    """

    if not isinstance(guard_id, str) or not guard_id:
        raise GuardsError("guard id must be a non-empty string")
    repo = Path(repo_root).resolve()
    store = QueueStore(env, repo)

    def change(document: Mapping[str, Any]) -> dict[str, Any] | None:
        for entry in document["guards"]:
            if entry["id"] == guard_id:
                if entry["state"] == "retired":
                    return None
                return with_state(document, guard_id, "retired")
        raise GuardsError(f"no guard {guard_id!r} in the registry")

    _runtime_commit(
        env,
        repo,
        store,
        state_path=store.directory / f"guard-retire-state-{guard_id}.json",
        key=guard_id,
        message=f"pitwall: retire guard {guard_id}",
        change=change,
    )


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


def _find_task(store: QueueStore, task_id: str) -> Mapping[str, Any]:
    for task in store.read().get("tasks") or []:
        if isinstance(task, Mapping) and task.get("id") == task_id:
            return task
    raise GuardsError(f"no task {task_id!r} in the queue")


def _registry_relative(store: QueueStore) -> str:
    inspection = store.config().get("inspection")
    if isinstance(inspection, Mapping):
        value = inspection.get("registryPath", _DEFAULT_PATH)
    else:
        value = _DEFAULT_PATH
    if not isinstance(value, str) or not value.strip():
        raise GuardsError("inspection.registryPath must be a non-empty string")
    return value


def _read_guard_report(store: QueueStore, task_id: str) -> dict[str, Any]:
    path = store.directory / "tasks" / task_id / _REPORT_NAME
    try:
        raw = path.read_bytes()
    except FileNotFoundError as exc:
        raise GuardsError(f"missing {_REPORT_NAME} at {path}") from exc
    except OSError as exc:
        raise GuardsError(f"cannot read {_REPORT_NAME} {path}: {exc}") from exc
    try:
        document = json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise GuardsError(f"invalid {_REPORT_NAME} {path}: {exc}") from exc
    if not isinstance(document, Mapping):
        raise GuardsError(f"invalid {_REPORT_NAME} {path}: not an object")

    kind = document.get("kind")
    if not isinstance(kind, str) or kind not in _KINDS:
        raise GuardsError(
            f"{_REPORT_NAME} kind must be one of {', '.join(sorted(_KINDS))}, got {kind!r}"
        )
    explanation = _explanation(document.get("explanation"))

    gate: dict[str, Any] | None = None
    if kind == "gate":
        argv = document.get("gateArgv")
        if (
            not isinstance(argv, list)
            or not argv
            or not all(isinstance(item, str) and item for item in argv)
        ):
            raise GuardsError(f"{_REPORT_NAME} gateArgv must be a non-empty array of strings")
        test = document.get("test")
        if not isinstance(test, str) or not test.strip() or "\n" in test or "\r" in test:
            raise GuardsError(f"{_REPORT_NAME} test must be a non-empty test id")
        gate = {"argv": list(argv), "test": test}
    return {"kind": kind, "explanation": explanation, "gate": gate}


def _guard_entry(
    task: Mapping[str, Any], task_id: str, report: Mapping[str, Any]
) -> dict[str, Any]:
    inspection = task.get("inspection")
    source = inspection if isinstance(inspection, Mapping) else task
    class_key = "class" if isinstance(inspection, Mapping) else "failureClass"
    signature = _optional_text(source.get("signature"), "signature")
    command = _optional_text(source.get(class_key), "class")
    area = _optional_text(source.get("area"), "area")
    title = _text(task.get("title"), "title")
    gate = report["gate"]
    return registry_entry(
        guard_id=f"guard-{task_id}",
        title=title,
        explanation=str(report["explanation"]),
        kind=str(report["kind"]),
        signature=signature,
        command=command,
        area=area,
        gate=gate if isinstance(gate, Mapping) else None,
        task_id=task_id,
        date=utc_now(),
    )


def _new_guard_state(key: str, message: str) -> dict[str, Any]:
    now = utc_now()
    return {
        "schemaVersion": _GUARD_STATE_VERSION,
        "key": key,
        "message": message,
        "steps": {},
        "commitSha": None,
        "gateGreen": None,
        "createdAt": now,
        "updatedAt": now,
    }


def _read_guard_state(path: Path) -> dict[str, Any] | None:
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise GuardsError(f"cannot read guard state {path}: {exc}") from exc
    try:
        document = json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise GuardsError(f"corrupt guard state {path}: {exc}") from exc
    if not isinstance(document, dict) or document.get("schemaVersion") != _GUARD_STATE_VERSION:
        raise GuardsError(f"corrupt guard state {path}: unknown schema version")
    steps = document.get("steps")
    if not isinstance(steps, dict) or not all(
        name in _GUARD_STEPS and value in ("started", "done") for name, value in steps.items()
    ):
        raise GuardsError(f"corrupt guard state {path}: bad steps")
    return document


def _write_guard_state(path: Path, state: dict[str, Any]) -> None:
    state["updatedAt"] = utc_now()
    atomic_write_json(path, state)


def _guard_step_done(state: Mapping[str, Any], step: str) -> bool:
    steps = state.get("steps")
    return isinstance(steps, dict) and steps.get(step) == "done"


def _matches_guard_commit(repo: Path, tip: str, state: Mapping[str, Any]) -> bool:
    """Check the exact single-parent registry edit planned before the commit."""
    parent = state.get("parentSha")
    path = state.get("registryPath")
    blob = state.get("registryBlob")
    message = state.get("message")
    if not all(isinstance(value, str) and value for value in (parent, path, blob, message)):
        return False
    header = _run_git(["show", "-s", "--format=%P%n%s", tip], cwd=repo, check=False)
    if header.returncode or header.stdout != f"{parent}\n{message}\n".encode():
        return False
    delta = _run_git(
        ["diff-tree", "--no-renames", "--no-commit-id", "-r", "--name-only", "-z", tip],
        cwd=repo,
        check=False,
    )
    if delta.returncode or delta.stdout != f"{path}\0".encode():
        return False
    tree = _run_git(["ls-tree", "-z", tip, "--", f":(literal){path}"], cwd=repo, check=False)
    return tree.returncode == 0 and tree.stdout == f"100644 blob {blob}\t{path}\0".encode()


def approved_guard_tip(
    store: EvidenceStore, queue_id: str, config: GateConfig, entry: EvidenceEntry
) -> bool:
    """Guard commits gate their own integration tip, without an executor delivery."""
    key = entry.task_id
    if (
        queue_id != store.directory.name[:12]
        or not entry.approves(config, key, f"guard:{key}")
        or store.latest(entry.sha, "merge-tip") != replace(entry, kind="merge-tip")
    ):
        return False
    for prefix, verb in (("guard", "record"), ("guard-retire", "retire")):
        try:
            state = _read_guard_state(store.directory / f"{prefix}-state-{key}.json")
        except GuardsError:
            return False
        if (
            state
            and state.get("key") == key
            and state.get("message") == f"pitwall: {verb} guard {key}"
            and _guard_step_done(state, "commit")
            and _guard_step_done(state, "gates")
            and state.get("commitSha") == state.get("tipSha") == entry.sha
            and state.get("gateGreen") is True
            and _matches_guard_commit(
                store.directory.parent.parent / "integration" / queue_id, entry.sha, state
            )
        ):
            return True
    return False


def _begin_guard_step(path: Path, state: dict[str, Any], step: str) -> None:
    state.setdefault("steps", {})[step] = "started"
    _write_guard_state(path, state)


def _finish_guard_step(path: Path, state: dict[str, Any], step: str, **fields: Any) -> None:
    state.update(fields)
    state.setdefault("steps", {})[step] = "done"
    _write_guard_state(path, state)


def _write_registry(worktree: Path, relative_path: str, text: str) -> None:
    target = _registry_path(worktree, relative_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")


def _commit_registry(
    env: Mapping[str, str], worktree: Path, relative_path: str, message: str
) -> None:
    with RepositoryLock(env, _common_dir(worktree)):
        pathspec = f":(literal){relative_path}"
        _run_git(["add", "--", pathspec], cwd=worktree, env=_commit_env(env))
        _run_git(
            ["commit", "--only", "--no-verify", "-m", message, "--", pathspec],
            cwd=worktree,
            env=_commit_env(env),
        )


def _recorded_base_sha(repo: Path, state_directory: Path) -> str | None:
    """The queue's recorded base from ``run.json``, when it still resolves."""

    try:
        document = json.loads((state_directory / "run.json").read_text(encoding="utf-8"))
    except OSError, json.JSONDecodeError, UnicodeDecodeError:
        return None
    if not isinstance(document, dict):
        return None
    base_sha = document.get("baseSha")
    if not isinstance(base_sha, str) or not base_sha:
        return None
    return _rev(repo, f"{base_sha}^{{commit}}")


def _runtime_commit(
    env: Mapping[str, str],
    repo: Path,
    store: QueueStore,
    *,
    state_path: Path,
    key: str,
    message: str,
    change: Callable[[Mapping[str, Any]], dict[str, Any] | None],
) -> None:
    """Write one registry change on the integration branch, then gate its tip."""

    state_directory = store.directory
    config = parse_gate_config(store.config().get("gates"))
    with merge_lock(state_directory):
        state = _read_guard_state(state_path)
        if state is not None and _guard_step_done(state, "gates"):
            return

        base = _recorded_base_sha(repo, state_directory) or _rev(repo, "HEAD")
        if base is None:
            raise GuardsError(f"cannot read HEAD in {repo}")
        integration = ensure_integration(
            env,
            repo,
            queue_id=state_directory.name[:12],
            base_sha=base,
        )
        worktree = integration.path
        registry_relative = _registry_relative(store)
        if state is None:
            state = _new_guard_state(key, message)

        tip = _rev(worktree, "HEAD")
        if not tip or not _is_clean(worktree, env):
            raise GuardsError("guard edits require a clean integration worktree and index")
        if state.get("key") != key or state.get("message") != message:
            raise GuardsError("guard operation does not match the saved state")
        if "commit" not in state["steps"]:
            updated = change(read_registry(worktree, registry_relative))
            if updated is None:
                return
            text = render_registry(updated)
            blob = _run_git(["hash-object", "--stdin"], cwd=worktree, input_bytes=text.encode())
            state.update(
                parentSha=tip,
                registryPath=registry_relative,
                registryBlob=blob.stdout.decode().strip(),
            )
            _begin_guard_step(state_path, state, "commit")
            _write_registry(worktree, registry_relative, text)
            _commit_registry(env, worktree, registry_relative, message)
            tip = _rev(worktree, "HEAD")
        if (
            not tip
            or state.get("registryPath") != registry_relative
            or not _matches_guard_commit(worktree, tip, state)
        ):
            raise GuardsError("integration tip does not match the planned guard commit")
        if not _guard_step_done(state, "commit"):
            _finish_guard_step(state_path, state, "commit", commitSha=tip)
        if tip != state.get("commitSha"):
            raise GuardsError("integration tip changed before the guard gates")
        _begin_guard_step(state_path, state, "gates")
        evidence = EvidenceStore(state_directory)
        log = GateRunLog(state_directory)
        try:
            result = run_gates(
                env,
                worktree=worktree,
                config=config,
                kind="quick",
                store=evidence,
                log=log,
                task_id=key,
                dispatch_id=f"guard:{key}",
                round=0,
                slot_dir=state_directory / "gate-slots",
            )
        except NoGatesConfigured as exc:
            raise GuardsError(
                "no quick gate commands are configured; the guard commit has no gate evidence"
            ) from exc
        evidence.append(replace(result.entry, kind="merge-tip"))
        log.append(
            {
                "at": result.entry.at,
                "taskId": key,
                "dispatchId": f"guard:{key}",
                "round": 0,
                "kind": "merge-tip",
                "command": None,
                "error": None,
                "signature": None,
                "paths": [],
                "pathCounts": {},
                "sha": tip,
                "green": result.green,
                "void": False,
            }
        )
        _finish_guard_step(
            state_path,
            state,
            "gates",
            gateGreen=result.green,
            tipSha=tip,
        )
