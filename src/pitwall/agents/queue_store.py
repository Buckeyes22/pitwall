"""Persistent per-repository project queue (spec 6.1 and 6.2).

One queue lives outside the working tree under ``state_root/queues/<repo-key>/``.
It holds ``queue.json`` (the task records), ``config.json`` (gate, push and
inspection settings) and a queue lock. Every write is atomic and keeps the last
good file as ``.prev``; a file that does not parse stops the caller with a
restore hint and is never repaired silently.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from .gate_config import parse_gate_config
from .policy import PolicyError, parse_policy
from .run_store import (
    atomic_write_bytes,
    atomic_write_json,
    ensure_private_directory,
    state_root,
)
from .workspace import _run_git

__all__ = [
    "QUEUE_STATES",
    "QueueCorruptError",
    "QueueDependencyError",
    "QueueError",
    "QueueNotFoundError",
    "QueueStateError",
    "QueueStore",
    "queue_directory",
]

QUEUE_STATES = (
    "proposed",
    "pending",
    "ready",
    "running",
    "waiting_for_answer",
    "delivered",
    "gated",
    "merged",
    "parked",
    "held",
    "cancelled",
    "failed",
    "succeeded",
)

_SCHEMA_VERSION = 1
_FILE_MODE = 0o600
_TASK_ID = re.compile(r"T-[0-9]{3,}")
_CONFIG_SECTIONS = ("gates", "push", "inspection", "concurrency")
_DEFAULT_PUSH: dict[str, Any] = {"minTasks": 10, "warnTasks": 50}
_DEFAULT_MAX_FIX_ROUNDS = 3
_TASK_MODES = ("read", "write")


class QueueError(ValueError):
    """Base class for queue validation and state failures."""


class QueueCorruptError(QueueError):
    """The queue file on disk is not a document this module writes."""


class QueueDependencyError(QueueError):
    """A dependency names an unknown task or forms a cycle."""


class QueueStateError(QueueError):
    """The task does not allow the requested state transition."""


class QueueNotFoundError(QueueError):
    """No task in the queue has the supplied id."""


def _task_class(value: Any, field: str, *, error: type[QueueError] = QueueError) -> str:
    """A task class from the outcome-label set, or a refusal naming that set."""

    from .outcome_labels import TASK_CLASSES

    if isinstance(value, str) and value in TASK_CLASSES:
        return value
    raise error(f"{field} must be one of {', '.join(TASK_CLASSES)}")


def queue_directory(env: Mapping[str, str], repo_root: Path) -> Path:
    """The queue directory for *repo_root*, keyed by its Git common directory."""

    root = Path(repo_root)
    result = _run_git(["rev-parse", "--git-common-dir"], cwd=root)
    value = result.stdout.decode("utf-8", errors="replace").strip()
    if not value:
        raise QueueError(f"git did not report a common directory for {root}")
    common = Path(value)
    common = (root / common).resolve() if not common.is_absolute() else common.resolve()
    fingerprint = hashlib.sha256(str(common).encode("utf-8")).hexdigest()
    return state_root(env) / "queues" / fingerprint


def _empty_queue() -> dict[str, Any]:
    return {"schemaVersion": _SCHEMA_VERSION, "nextId": 1, "tasks": []}


def _empty_config() -> dict[str, Any]:
    return {
        "schemaVersion": _SCHEMA_VERSION,
        "gates": {},
        "push": dict(_DEFAULT_PUSH),
        "inspection": {},
        "concurrency": {},
        "setupHash": parse_gate_config(None).setup_hash(),
    }


def _string_list(value: Any, field: str) -> list[str]:
    if isinstance(value, str) or not isinstance(value, Sequence):
        raise QueueError(f"{field} must be a list of task ids")
    result: list[str] = []
    for index, item in enumerate(value):
        if not isinstance(item, str) or not item:
            raise QueueError(f"{field}[{index}] must be a non-empty string")
        result.append(item)
    return list(dict.fromkeys(result))


def _integer(value: Any, field: str, *, minimum: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise QueueError(f"{field} must be an integer of at least {minimum}")
    return value


def _validate_push_section(value: Mapping[str, Any]) -> dict[str, Any]:
    """Validate push thresholds; the caller decides which defaults to merge."""

    result = dict(value)
    for name in ("minTasks", "warnTasks"):
        if name in result:
            result[name] = _integer(result[name], f"push.{name}")
    if "maxAgeHours" in result and (
        isinstance(result["maxAgeHours"], bool)
        or not isinstance(result["maxAgeHours"], int | float)
        or result["maxAgeHours"] <= 0
    ):
        raise QueueError("push.maxAgeHours must be a positive number")
    return result


def _validate_concurrency(value: Any) -> dict[str, Any]:
    """Validate the concurrency section: a positive max and per-harness limits."""

    if not isinstance(value, Mapping):
        raise QueueError("configuration section concurrency must be an object")
    unknown = set(value) - {"maxConcurrency", "providerConcurrency"}
    if unknown:
        raise QueueError(f"concurrency has unknown key {sorted(unknown)[0]}")
    result: dict[str, Any] = {}
    if "maxConcurrency" in value:
        result["maxConcurrency"] = _integer(
            value["maxConcurrency"], "concurrency.maxConcurrency", minimum=1
        )
    if "providerConcurrency" in value:
        providers = value["providerConcurrency"]
        if not isinstance(providers, Mapping):
            raise QueueError("concurrency.providerConcurrency must be an object")
        normalized: dict[str, int] = {}
        for harness, limit in providers.items():
            if not isinstance(harness, str) or not harness:
                raise QueueError("concurrency.providerConcurrency keys must be non-empty strings")
            normalized[harness] = _integer(
                limit, f"concurrency.providerConcurrency.{harness}", minimum=1
            )
        result["providerConcurrency"] = normalized
    return result


def _validate_shape(document: Any) -> dict[str, Any]:
    """Validate the structure every queue document must have."""

    if not isinstance(document, dict):
        raise QueueCorruptError("queue document must be an object")
    if document.get("schemaVersion") != _SCHEMA_VERSION:
        raise QueueCorruptError(f"queue document must have schemaVersion {_SCHEMA_VERSION}")
    tasks = document.get("tasks")
    if not isinstance(tasks, list):
        raise QueueCorruptError("queue tasks must be a list")
    seen: set[str] = set()
    for index, task in enumerate(tasks):
        if not isinstance(task, dict):
            raise QueueCorruptError(f"tasks[{index}] must be an object")
        task_id = task.get("id")
        if not isinstance(task_id, str) or _TASK_ID.fullmatch(task_id) is None:
            raise QueueCorruptError(f"tasks[{index}].id must look like T-001")
        if task_id in seen:
            raise QueueCorruptError(f"duplicate task id {task_id}")
        seen.add(task_id)
        if task.get("state") not in QUEUE_STATES:
            raise QueueCorruptError(f"task {task_id} has an unknown state")
        deps = task.get("dependsOn")
        if not isinstance(deps, list) or not all(isinstance(dep, str) and dep for dep in deps):
            raise QueueCorruptError(f"task {task_id}.dependsOn must be a list of task ids")
        if "priority" in task:
            _integer(task["priority"], f"task {task_id}.priority", minimum=-(2**63))
        if "mode" in task and task["mode"] not in _TASK_MODES:
            raise QueueCorruptError(f"task {task_id}.mode must be read or write")
        if "taskClass" in task:
            _task_class(task["taskClass"], f"task {task_id}.taskClass", error=QueueCorruptError)
        if "maxFixRounds" in task:
            _integer(task["maxFixRounds"], f"task {task_id}.maxFixRounds")
        if "policy" in task:
            try:
                parse_policy(task["policy"])
            except PolicyError as exc:
                raise QueueCorruptError(f"task {task_id}.policy: {exc}") from exc
    return document


def _validate_graph(tasks: Sequence[Mapping[str, Any]]) -> None:
    """Every dependency exists and the graph is acyclic."""

    ids = [task["id"] for task in tasks]
    known = set(ids)
    children: dict[str, list[str]] = {task_id: [] for task_id in ids}
    indegree: dict[str, int] = dict.fromkeys(ids, 0)
    for task in tasks:
        for dependency in task["dependsOn"]:
            if dependency not in known:
                raise QueueDependencyError(
                    f"task {task['id']} depends on unknown task {dependency}"
                )
            children[dependency].append(task["id"])
            indegree[task["id"]] += 1
    ready = [task_id for task_id in ids if indegree[task_id] == 0]
    visited = 0
    while ready:
        current = ready.pop()
        visited += 1
        for child in children[current]:
            indegree[child] -= 1
            if indegree[child] == 0:
                ready.append(child)
    if visited != len(ids):
        raise QueueDependencyError("queue dependencies form a cycle")


def _validate_queue(document: Any) -> dict[str, Any]:
    """Validate a queue document: structure plus a consistent dependency graph."""

    validated = _validate_shape(document)
    _validate_graph(validated["tasks"])
    return validated


def _validate_config(document: Any) -> dict[str, Any]:
    """Validate a queue configuration document.

    The same rule guards ``_load_config`` and the ``config.json.prev`` restore
    hint, so the two cannot disagree about what a usable config looks like.
    """

    if not isinstance(document, dict) or document.get("schemaVersion") != _SCHEMA_VERSION:
        raise QueueCorruptError(f"configuration must have schemaVersion {_SCHEMA_VERSION}")
    for section in _CONFIG_SECTIONS:
        if section in document and not isinstance(document[section], Mapping):
            raise QueueCorruptError(f"configuration section {section} must be an object")
    return document


def _configured_route_groups(env: Mapping[str, str]) -> Mapping[str, Any]:
    """The configured ``[agents.profiles.groups]`` table, or an empty mapping."""

    from .profiles import load_profiles
    from .registry import load_registry

    groups = load_profiles(env, registry=load_registry()).get("groups")
    return groups if isinstance(groups, Mapping) else {}


def _validate_route(route: Any, *, env: Mapping[str, str]) -> None:
    """Reject a malformed or unknown route-group form; leave ordinary routes alone."""

    if not isinstance(route, Mapping) or "group" not in route:
        return
    name = route.get("group")
    if not isinstance(name, str) or not name.strip():
        raise QueueError("a route group needs a non-empty group name")
    unknown = sorted(str(key) for key in route if key != "group")
    if unknown:
        raise QueueError(f"route group {name!r} takes only a group name, not {', '.join(unknown)}")
    groups = _configured_route_groups(env)
    if name not in groups:
        configured = ", ".join(sorted(str(key) for key in groups)) or "none"
        raise QueueError(f"unknown route group {name!r}; configured groups: {configured}")


def _normalize_task(item: Mapping[str, Any], task_id: str) -> dict[str, Any]:
    if not isinstance(item, Mapping):
        raise QueueError("each task must be an object")
    if "id" in item:
        raise QueueError("task ids are assigned by the queue")
    record = dict(item)
    record["id"] = task_id
    record["dependsOn"] = _string_list(item.get("dependsOn", []), f"{task_id}.dependsOn")
    record["state"] = item.get("state", "pending")
    if record["state"] not in QUEUE_STATES:
        raise QueueStateError(f"{task_id} has an unknown state {record['state']!r}")
    record["priority"] = _integer(item.get("priority", 0), f"{task_id}.priority", minimum=-(2**63))
    record["mode"] = item.get("mode", "write")
    if record["mode"] not in _TASK_MODES:
        raise QueueError(f"{task_id}.mode must be read or write")
    if "taskClass" in item:
        record["taskClass"] = _task_class(item["taskClass"], f"{task_id}.taskClass")
    record["maxFixRounds"] = _integer(
        item.get("maxFixRounds", _DEFAULT_MAX_FIX_ROUNDS), f"{task_id}.maxFixRounds"
    )
    record["route"] = item.get("route")
    record["gates"] = item.get("gates", [])
    record["attempts"] = item.get("attempts", [])
    record["deliverySha"] = item.get("deliverySha")
    record["mergedSha"] = item.get("mergedSha")
    record["worktreeRemovedAt"] = item.get("worktreeRemovedAt")
    record["cost"] = item.get("cost")
    title = record.get("title")
    if title is not None and not isinstance(title, str):
        raise QueueError(f"{task_id}.title must be a string")
    if "policy" in item:
        try:
            record["policy"] = parse_policy(item["policy"]).to_dict()
        except PolicyError as exc:
            raise QueueError(f"{task_id}.policy: {exc}") from exc
    return record


class QueueStore:
    """The queue and its configuration for one repository."""

    QUEUE_NAME = "queue.json"
    CONFIG_NAME = "config.json"
    LOCK_NAME = "queue.lock"

    def __init__(self, env: Mapping[str, str], repo_root: Path) -> None:
        self.env = dict(env)
        self.repo_root = Path(repo_root)
        self.directory = queue_directory(self.env, self.repo_root)
        self.path = self.directory / self.QUEUE_NAME
        self.prev_path = self.directory / f"{self.QUEUE_NAME}.prev"
        self.config_path = self.directory / self.CONFIG_NAME
        self.config_prev_path = self.directory / f"{self.CONFIG_NAME}.prev"

    @contextmanager
    def _locked(self) -> Iterator[None]:
        ensure_private_directory(self.directory)
        descriptor = os.open(self.directory / self.LOCK_NAME, os.O_RDWR | os.O_CREAT, _FILE_MODE)
        try:
            os.fchmod(descriptor, _FILE_MODE)
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            yield
        finally:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_UN)
            finally:
                os.close(descriptor)

    def _corrupt(
        self,
        path: Path,
        prev_path: Path,
        detail: str,
        validator: Callable[[Any], Any],
    ) -> QueueCorruptError:
        try:
            previous = json.loads(prev_path.read_bytes())
            validator(previous)
        except OSError, ValueError:
            return QueueCorruptError(
                f"corrupt queue file {path}: {detail}; no usable {prev_path} copy to restore from"
            )
        return QueueCorruptError(
            f"corrupt queue file {path}: {detail}; restore it from {prev_path}"
        )

    def _load_queue(self) -> tuple[dict[str, Any], bytes | None]:
        try:
            raw = self.path.read_bytes()
        except FileNotFoundError:
            return _empty_queue(), None
        try:
            document = json.loads(raw)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise self._corrupt(self.path, self.prev_path, str(exc), _validate_queue) from exc
        try:
            _validate_queue(document)
        except QueueError as exc:
            raise self._corrupt(self.path, self.prev_path, str(exc), _validate_queue) from exc
        return document, raw

    def _load_config(self) -> tuple[dict[str, Any], bytes | None]:
        try:
            raw = self.config_path.read_bytes()
        except FileNotFoundError:
            return _empty_config(), None
        try:
            stored = json.loads(raw)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise self._corrupt(
                self.config_path, self.config_prev_path, str(exc), _validate_config
            ) from exc
        try:
            _validate_config(stored)
        except QueueCorruptError as exc:
            raise self._corrupt(
                self.config_path, self.config_prev_path, str(exc), _validate_config
            ) from exc
        return stored, raw

    @staticmethod
    def _previous_bytes(prev_path: Path, raw: bytes | None) -> None:
        if raw is not None:
            atomic_write_bytes(prev_path, raw)

    def _write_queue(self, document: dict[str, Any]) -> None:
        _validate_shape(document)
        _validate_graph(document["tasks"])
        document["schemaVersion"] = _SCHEMA_VERSION
        document["tasks"] = list(document["tasks"])
        atomic_write_json(self.path, document)

    def _commit_queue(self, document: dict[str, Any], raw: bytes | None) -> None:
        _validate_shape(document)
        _validate_graph(document["tasks"])
        self._previous_bytes(self.prev_path, raw)
        self._write_queue(document)

    def read(self) -> dict[str, Any]:
        document, _ = self._load_queue()
        return document

    def edit(self, fn: Callable[[dict[str, Any]], None]) -> None:
        with self._locked():
            document, raw = self._load_queue()
            fn(document)
            self._commit_queue(document, raw)

    def add(self, tasks: Sequence[Mapping[str, Any]]) -> list[str]:
        if isinstance(tasks, str | bytes) or not isinstance(tasks, Sequence) or not tasks:
            raise QueueError("tasks must be a non-empty sequence of objects")
        with self._locked():
            document, raw = self._load_queue()
            existing = document["tasks"]
            next_number = 1 + max(
                (int(task["id"].split("-", 1)[1]) for task in existing), default=0
            )
            records: list[dict[str, Any]] = []
            for offset, item in enumerate(tasks):
                if not isinstance(item, Mapping):
                    raise QueueError(f"tasks[{offset}] must be an object")
                _validate_route(item.get("route"), env=self.env)
                records.append(_normalize_task(item, f"T-{next_number + offset:03d}"))
            combined = [*existing, *records]
            _validate_graph(combined)
            document["tasks"] = combined
            document["nextId"] = next_number + len(records)
            _validate_shape(document)
            self._previous_bytes(self.prev_path, raw)
            self._write_queue(document)
            return [record["id"] for record in records]

    def _find(self, document: Mapping[str, Any], task_id: str) -> dict[str, Any]:
        tasks: list[dict[str, Any]] = document["tasks"]
        for task in tasks:
            if task.get("id") == task_id:
                return task
        raise QueueNotFoundError(f"no task {task_id} in the queue")

    def set(self, task_id: str, **fields: Any) -> None:
        with self._locked():
            document, raw = self._load_queue()
            task = self._find(document, task_id)
            if "id" in fields:
                raise QueueError("a task id cannot be changed")
            if "dependsOn" in fields:
                fields["dependsOn"] = _string_list(fields["dependsOn"], f"{task_id}.dependsOn")
            if "state" in fields and fields["state"] not in QUEUE_STATES:
                raise QueueStateError(f"{task_id} has an unknown state {fields['state']!r}")
            if "priority" in fields:
                fields["priority"] = _integer(
                    fields["priority"], f"{task_id}.priority", minimum=-(2**63)
                )
            if "mode" in fields and fields["mode"] not in _TASK_MODES:
                raise QueueError(f"{task_id}.mode must be read or write")
            if "taskClass" in fields:
                fields["taskClass"] = _task_class(fields["taskClass"], f"{task_id}.taskClass")
            if "maxFixRounds" in fields:
                fields["maxFixRounds"] = _integer(fields["maxFixRounds"], f"{task_id}.maxFixRounds")
            if "policy" in fields:
                if task.get("attempts"):
                    raise QueueError(
                        f"cannot change policy for task {task_id} after attempts exist"
                    )
                if fields["policy"] is None:
                    fields.pop("policy")
                    task.pop("policy", None)
                else:
                    try:
                        fields["policy"] = parse_policy(fields["policy"]).to_dict()
                    except PolicyError as exc:
                        raise QueueError(f"{task_id}.policy: {exc}") from exc
            task.update(fields)
            self._commit_queue(document, raw)

    def cancel(self, task_id: str) -> None:
        with self._locked():
            document, raw = self._load_queue()
            task = self._find(document, task_id)
            if task["state"] == "merged":
                raise QueueStateError(f"task {task_id} is merged and cannot be cancelled")
            task["state"] = "cancelled"
            self._commit_queue(document, raw)

    def approve(self, task_id: str) -> None:
        with self._locked():
            document, raw = self._load_queue()
            task = self._find(document, task_id)
            if task["state"] != "proposed":
                raise QueueStateError(
                    f"task {task_id} is {task['state']}, not proposed; nothing to approve"
                )
            task["state"] = "pending"
            self._commit_queue(document, raw)

    def config(self) -> dict[str, Any]:
        from .queue_user_defaults import load as load_user_defaults

        stored, raw = self._load_config()
        user = load_user_defaults(self.env)
        gates = stored.get("gates", {})
        # A missing config.json is synthetic defaults, not a private layer: user defaults
        # must still show through until the queue writes its own push or concurrency keys.
        stored_push = stored.get("push", {}) if raw is not None else {}
        push = {**_DEFAULT_PUSH, **user.get("push", {}), **stored_push}
        inspection = stored.get("inspection", {})
        stored_concurrency = stored.get("concurrency", {}) if raw is not None else {}
        concurrency = {**user.get("concurrency", {}), **stored_concurrency}
        setup_hash = stored.get("setupHash")
        if not isinstance(setup_hash, str) or not setup_hash:
            setup_hash = parse_gate_config(gates).setup_hash()
        return {
            "gates": dict(gates),
            "push": dict(push),
            "inspection": dict(inspection),
            "concurrency": dict(concurrency),
            "setupHash": setup_hash,
        }

    def set_config(self, section: str, value: Mapping[str, Any]) -> None:
        if section not in _CONFIG_SECTIONS:
            raise QueueError(f"configuration section must be one of {', '.join(_CONFIG_SECTIONS)}")
        if not isinstance(value, Mapping):
            raise QueueError(f"configuration section {section} must be an object")
        with self._locked():
            stored, raw = self._load_config()
            if section == "gates":
                parsed = parse_gate_config(value)
                stored["gates"] = json.loads(json.dumps(dict(value)))
                stored["setupHash"] = parsed.setup_hash()
            elif section == "push":
                stored["push"] = {**_DEFAULT_PUSH, **_validate_push_section(value)}
            elif section == "concurrency":
                stored["concurrency"] = _validate_concurrency(value)
            else:
                stored["inspection"] = json.loads(json.dumps(dict(value)))
            stored["schemaVersion"] = _SCHEMA_VERSION
            self._previous_bytes(self.config_prev_path, raw)
            atomic_write_json(self.config_path, stored)
