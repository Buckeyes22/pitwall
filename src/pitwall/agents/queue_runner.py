"""Foreground queue runner (spec 6.3).

The queue runner is the workflow scheduler with a different task source. It
re-reads ``queue.json`` every cycle, picks tasks whose dependencies are
satisfied up to ``maxConcurrency`` and the per-provider limits, and executes
each through the scheduler's existing :func:`_execute_task` path. A small
adapter (:class:`_QueueController`) exposes the handful of attributes those
helpers use and persists every change through :class:`QueueStore`, so delivery,
gates, fix rounds and merges are shared rather than copied.
"""

from __future__ import annotations

import importlib
import json
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import policy, replay, rests
from .broker import PitwallError
from .decisions import park, record_inspection_guard
from .errors import ProfileConfigError, UsageError
from .evidence import GateRunLog
from .gates import NoGatesConfigured
from .group_result import publish_queue_group, selected_artifact
from .landing import BaseHealth, upstream_position
from .merge import ensure_integration, integration_branch_name
from .profiles import ProfilesError, load_profiles
from .profiles_resolve import group_member_context, resolve_profile
from .queue_events import emit_queue_event
from .queue_store import QUEUE_STATES, QueueError, QueueStore, queue_directory
from .registry import RegistryError, load_registry
from .run_store import (
    atomic_write_bytes,
    atomic_write_json,
    ensure_private_directory,
    state_root,
    utc_now,
)
from .scheduler import (
    TaskRunner,
    WorkflowRunError,
    _auto_answer,
    _execute_task,
    _pid_alive,
    _ProductionRunner,
    _StateController,
    _task_uses_delivery,
    _WorkflowFileLock,
)
from .workflow import apply_task_class_env, validate_workflow

__all__ = ["ready_task_ids", "run_queue", "wait_for_attention"]

_RUNNABLE_STATES = frozenset(
    {"pending", "ready", "running", "waiting_for_answer", "delivered", "gated"}
)
_FAILURE_STATES = frozenset({"failed", "timed_out", "verification_failed", "blocked", "skipped"})
_ACTIVE_STATES = frozenset({"pending", "ready", "running", "waiting_for_answer"})
_LIVE_ATTEMPT_STATES = frozenset({"running", "waiting_for_answer"})
_DECISION_STATES = frozenset({"parked", "waiting_for_answer"})
_DEFAULT_MAX_CONCURRENCY = 5
_DEFAULT_TIMEOUT_SECONDS = 1140
_DEFAULT_MAX_FIX_ROUNDS = 3
_POLL_SECONDS = 0.1
_SCAN_SECONDS = 3600.0
_ATTENTION_POLL_SECONDS = 0.5


@dataclass(frozen=True)
class _PendingEvent:
    """One queue lifecycle event collected while a lock is held."""

    event: str
    task_id: str
    dispatch_id: str | None
    data: dict[str, Any]
    gate_round: Mapping[str, Any] | None = None


def _priority(record: Mapping[str, Any]) -> int:
    value = record.get("priority", 0)
    if isinstance(value, bool) or not isinstance(value, int):
        return 0
    return value


def _records(state: Mapping[str, Any]) -> dict[str, Mapping[str, Any]]:
    tasks = state.get("tasks", {})
    if isinstance(tasks, Mapping):
        return {str(task_id): record for task_id, record in tasks.items()}
    if isinstance(tasks, list):
        return {
            str(record["id"]): record
            for record in tasks
            if isinstance(record, Mapping) and isinstance(record.get("id"), str)
        }
    return {}


def ready_task_ids(state: Mapping[str, Any]) -> list[str]:
    """Pending tasks whose dependencies are satisfied, in run order.

    A dependency is satisfied when it is ``merged`` or ``succeeded``, whatever
    its mode: a write task whose delivery had no changes succeeds without
    merging, and its dependents must still start. A failed or unfinished
    dependency leaves the dependent unready. Ties break by priority descending
    and then by id.
    """

    records = _records(state)
    ready: list[str] = []
    for task_id, record in records.items():
        if record.get("state") not in {"pending", "ready"}:
            continue
        satisfied = True
        for dependency in record.get("dependsOn") or []:
            dependency_record = records.get(str(dependency))
            if dependency_record is None or dependency_record.get("state") not in {
                "merged",
                "succeeded",
            }:
                satisfied = False
                break
        if satisfied:
            ready.append(task_id)
    ready.sort(key=lambda task_id: (-_priority(records[task_id]), task_id))
    return ready


def _queue_to_scheduler_state(record: Mapping[str, Any]) -> str:
    state = record.get("state")
    if state in {"delivered", "gated"}:
        return "running"
    if state == "failed":
        outcome = record.get("outcome")
        if isinstance(outcome, str) and outcome in _FAILURE_STATES:
            return outcome
        return "failed"
    if isinstance(state, str) and state in QUEUE_STATES:
        return state
    return "failed"


def _scheduler_to_queue_state(record: Mapping[str, Any]) -> str:
    state = record.get("state")
    if state == "merged":
        return "merged"
    if state in {"succeeded", "verified"}:
        return "succeeded"
    if state == "running":
        if record.get("gateRounds"):
            return "gated"
        if record.get("deliverySha"):
            return "delivered"
        return "running"
    if state == "waiting_for_answer":
        return "waiting_for_answer"
    if state == "cancelled":
        return "cancelled"
    if state in _FAILURE_STATES:
        return "failed"
    if isinstance(state, str) and state in QUEUE_STATES:
        return state
    return "failed"


def _record_from_view(task_id: str, view: Mapping[str, Any]) -> dict[str, Any]:
    record = dict(view)
    record["id"] = task_id
    scheduler_state = str(record.get("state") or "failed")
    queue_state = _scheduler_to_queue_state(record)
    record["state"] = queue_state
    if queue_state == "failed":
        outcome = record.get("outcome")
        if not isinstance(outcome, str) or outcome not in _FAILURE_STATES:
            outcome = scheduler_state if scheduler_state in _FAILURE_STATES else "failed"
        record["outcome"] = outcome
    else:
        record.pop("outcome", None)
    return record


def _no_document_change(_document: dict[str, Any]) -> None:
    """Leave a queue document untouched; used for a flush-only store edit."""


class _QueueController(_StateController):
    """The scheduler-facing view of one queue, backed by ``QueueStore``.

    It exposes the attributes ``_execute_task`` and its helpers use on a
    :class:`~pitwall.agents.scheduler._StateController`: ``directory``,
    ``state`` (with ``workflowId`` = the queue id, ``baseSha`` and ``tasks``),
    ``lock`` and ``mutate``. Every mutation runs inside ``QueueStore.edit``, so
    it takes the queue lock, re-reads the file and writes atomically.
    """

    def __init__(
        self,
        store: QueueStore,
        queue_id: str,
        *,
        env: Mapping[str, str],
        repo_root: Path,
        base_sha: str | None = None,
        prompt_snapshots: Mapping[str, str] | None = None,
    ) -> None:
        self.store = store
        self.queue_id = queue_id
        self.env = dict(env)
        self.repo_root = Path(repo_root)
        self.directory = store.directory
        self.base_sha = base_sha
        self.prompt_snapshots = dict(prompt_snapshots or {})
        self.lock = threading.RLock()
        self.state: dict[str, Any] = {
            "workflowId": queue_id,
            "baseSha": base_sha,
            "promptSnapshots": dict(self.prompt_snapshots),
            "tasks": {},
        }
        self.refresh()

    def _view(self, document: Mapping[str, Any]) -> dict[str, Any]:
        tasks: dict[str, dict[str, Any]] = {}
        for record in document["tasks"]:
            view = dict(record)
            view["state"] = _queue_to_scheduler_state(record)
            if not isinstance(view.get("attempts"), list):
                view["attempts"] = []
            tasks[str(record["id"])] = view
        return {
            "workflowId": self.queue_id,
            "baseSha": self.base_sha,
            "promptSnapshots": dict(self.prompt_snapshots),
            "tasks": tasks,
        }

    def refresh(self) -> None:
        with self.lock:
            self.state = self._view(self.store.read())

    def set_base(self, base_sha: str) -> None:
        with self.lock:
            self.base_sha = base_sha
            self.state["baseSha"] = base_sha

    def update_prompts(self, snapshots: Mapping[str, str]) -> None:
        with self.lock:
            self.prompt_snapshots = dict(snapshots)

    def mutate(self, callback: Callable[[dict[str, Any]], None]) -> None:
        pending: list[_PendingEvent] = []
        with self.lock:

            def apply(document: dict[str, Any]) -> None:
                before = _event_snapshot(document)
                view = self._view(document)
                callback(view)
                document["tasks"] = [
                    _record_from_view(str(record["id"]), view["tasks"][str(record["id"])])
                    for record in document["tasks"]
                ]
                self.state = view
                pending.extend(_transition_events(before, _event_snapshot(document)))

            self.store.edit(apply)
        _emit_pending(self.env, self.repo_root, pending)

    def write(self) -> None:
        """Persist the current view through the store.

        ``_StateController.write`` flushes in-place edits to ``state``; the queue
        view is only ever mutated through :meth:`mutate`, so this is a no-op
        store round-trip kept for interface compatibility.
        """

        with self.lock:
            self.store.edit(_no_document_change)

    def policy_scope_key(self, task_id: str) -> str:
        return policy.scope_key(queue_id=self.queue_id, queue_task_id=task_id)


@dataclass(frozen=True)
class _RuntimeConfig:
    gates: Mapping[str, Any] = field(default_factory=dict)
    max_concurrency: int = _DEFAULT_MAX_CONCURRENCY
    provider_concurrency: Mapping[str, int] = field(default_factory=dict)


def _read_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except OSError, json.JSONDecodeError:
        return {}
    return value if isinstance(value, dict) else {}


def _positive_integer(value: Any, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise WorkflowRunError(f"{field} must be a positive integer")
    return value


def _runtime_config(store: QueueStore, override: int | None) -> _RuntimeConfig:
    config = store.config()
    section = config.get("concurrency") or {}
    if not isinstance(section, Mapping):
        raise WorkflowRunError("queue concurrency section must be an object")
    if override is not None:
        maximum = _positive_integer(override, "max_concurrency")
    else:
        maximum = _positive_integer(
            section.get("maxConcurrency", _DEFAULT_MAX_CONCURRENCY), "queue maxConcurrency"
        )
    provider_concurrency: dict[str, int] = {}
    raw_provider = section.get("providerConcurrency") or {}
    if not isinstance(raw_provider, Mapping):
        raise WorkflowRunError("queue providerConcurrency must be an object")
    for harness, value in raw_provider.items():
        if not isinstance(harness, str) or not harness:
            raise WorkflowRunError("queue providerConcurrency keys must be non-empty strings")
        provider_concurrency[harness] = _positive_integer(
            value, f"queue providerConcurrency.{harness}"
        )
    return _RuntimeConfig(
        gates=dict(config.get("gates") or {}),
        max_concurrency=maximum,
        provider_concurrency=provider_concurrency,
    )


def _inside_repo(repo_root: Path, relative: str) -> Path | None:
    candidate = Path(relative)
    if candidate.is_absolute() or ".." in candidate.parts:
        return None
    root = Path(repo_root).resolve()
    resolved = (root / candidate).resolve()
    try:
        resolved.relative_to(root)
    except ValueError:
        return None
    return resolved if resolved.is_file() else None


def _prompt_text(record: Mapping[str, Any], repo_root: Path) -> str:
    task_id = str(record.get("id"))
    for key in ("brief", "prompt"):
        value = record.get(key)
        if isinstance(value, str) and value.strip():
            if key == "brief":
                path = _inside_repo(repo_root, value)
                if path is not None:
                    return path.read_text(encoding="utf-8")
            return value
        if isinstance(value, Mapping):
            if isinstance(value.get("text"), str) and value["text"]:
                return str(value["text"])
            if isinstance(value.get("file"), str):
                path = _inside_repo(repo_root, str(value["file"]))
                if path is not None:
                    return path.read_text(encoding="utf-8")
    title = record.get("title")
    if isinstance(title, str) and title.strip():
        return title
    raise WorkflowRunError(f"queue task {task_id} has no brief, prompt or title")


def _prepare_prompt_snapshots(
    store: QueueStore, repo_root: Path, document: Mapping[str, Any]
) -> dict[str, str]:
    prompt_dir = store.directory / "prompts"
    ensure_private_directory(prompt_dir)
    snapshots: dict[str, str] = {}
    for record in document["tasks"]:
        if record.get("state") not in _RUNNABLE_STATES:
            continue
        task_id = str(record["id"])
        relative = f"prompts/{task_id}.md"
        target = store.directory / relative
        data = _prompt_text(record, repo_root).encode("utf-8")
        try:
            unchanged = target.read_bytes() == data
        except OSError:
            unchanged = False
        if not unchanged:
            atomic_write_bytes(target, data)
        snapshots[task_id] = relative
    return snapshots


_GROUP_MEMBER_ERRORS: tuple[type[Exception], ...] = (
    UsageError,
    PitwallError,
    ProfileConfigError,
    ProfilesError,
    RegistryError,
)


def _group_route_name(record: Mapping[str, Any]) -> str | None:
    """The route group a task's stored route names, or ``None`` for an ordinary route."""

    route = record.get("route")
    if not isinstance(route, Mapping):
        return None
    name = route.get("group")
    if isinstance(name, str) and name:
        return name
    return None


def _group_members(name: str, routes: Mapping[str, Any]) -> list[str] | None:
    """The configured members of a route group, or ``None`` when it is not configured."""

    groups = routes.get("groups")
    group = groups.get(name) if isinstance(groups, Mapping) else None
    members = group.get("members") if isinstance(group, Mapping) else None
    if not isinstance(members, list):
        return None
    return [str(member) for member in members]


class _GroupPolicyRefusal(Exception):
    """Raised when every member of a queue task's route group is refused by policy."""

    def __init__(self, code: str, reason: str) -> None:
        self.code = code
        self.reason = reason
        super().__init__(f"policy refused ({code}): {reason}")


def _redact_policy_message(
    text: str,
    *,
    routes: Mapping[str, Any],
    registry: Mapping[str, Any],
    env: Mapping[str, str],
) -> str:
    from . import route_explain

    norm_cfg = route_explain._normalize_config(routes, registry)
    redact_ctx = route_explain._collect_redaction_context(norm_cfg, env)
    return str(route_explain._redact_text(text, redact_ctx))


def _task_policy_and_scope(
    record: Mapping[str, Any],
    *,
    queue_id: str | None,
) -> tuple[policy.Policy | None, str | None]:
    raw_policy = record.get("policy")
    if raw_policy is None:
        return None, None
    loaded = (
        raw_policy if isinstance(raw_policy, policy.Policy) else policy.parse_policy(raw_policy)
    )
    task_id = record.get("id")
    scope_key = (
        policy.scope_key(queue_id=queue_id, queue_task_id=str(task_id))
        if queue_id is not None and isinstance(task_id, str) and task_id
        else None
    )
    return loaded, scope_key


def _queue_group_id(queue_id: str | None, task_id: str) -> str:
    """A stable cohort id for one queue task, so failover does not re-roll the bucket."""

    if queue_id:
        return f"{queue_id}/{task_id}"
    return task_id


def _group_adaptive_table(group: str | None, routes: Mapping[str, Any]) -> Mapping[str, Any] | None:
    """The group's adaptive table, or none when the group has not opted in.

    Looking the table up does not import the adaptive or recommender modules.
    """

    if not group:
        return None
    groups = routes.get("groups")
    block = groups.get(group) if isinstance(groups, Mapping) else None
    if not isinstance(block, Mapping):
        return None
    table = block.get("adaptive")
    return table if isinstance(table, Mapping) else None


def _adaptive_error_record(members: list[str]) -> dict[str, Any]:
    """Configured order kept because the decision itself failed."""

    configured = [str(member) for member in members]
    return {
        "applied": False,
        "reason": "error",
        "decisionId": None,
        "policyRevision": None,
        "cohortPercent": None,
        "configuredOrder": configured,
        "appliedOrder": list(configured),
        "recommenderReasons": [],
    }


def _redact_adaptive_record(
    record: Mapping[str, Any],
    *,
    routes: Mapping[str, Any],
    registry: Mapping[str, Any],
    env: Mapping[str, str],
) -> dict[str, Any]:
    """Route names in the order lists, redacted the same way as other route text."""

    try:
        from . import route_explain

        norm_cfg = route_explain._normalize_config(routes, registry)
        redact_ctx = route_explain._collect_redaction_context(norm_cfg, env)
        redacted = dict(record)
        redacted["configuredOrder"] = [
            route_explain._redact_route_name(str(item), redact_ctx)
            for item in record["configuredOrder"]
        ]
        redacted["appliedOrder"] = [
            route_explain._redact_route_name(str(item), redact_ctx)
            for item in record["appliedOrder"]
        ]
        return redacted
    except Exception:  # reason: redaction failing must not copy raw member names
        from .profiles_resolve import _placeholder_members

        fallback = dict(record)
        configured_raw = fallback.get("configuredOrder")
        applied_raw = fallback.get("appliedOrder")
        configured = (
            [str(item) for item in configured_raw] if isinstance(configured_raw, list) else []
        )
        labels: dict[str, str] = {}
        for name, placeholder in zip(configured, _placeholder_members(configured), strict=True):
            labels.setdefault(name, placeholder)

        def placeholder_for(item: object) -> str:
            text = str(item)
            found = labels.get(text)
            if found is not None:
                return found
            found = f"member-{len(labels) + 1}"
            labels[text] = found
            return found

        if isinstance(configured_raw, list):
            fallback["configuredOrder"] = [placeholder_for(item) for item in configured_raw]
        if isinstance(applied_raw, list):
            fallback["appliedOrder"] = [placeholder_for(item) for item in applied_raw]
        return fallback


def _member_eligibility(
    members: list[str],
    *,
    routes: Mapping[str, Any],
    registry: Mapping[str, Any],
    env: Mapping[str, str],
    now: datetime,
    task_policy: policy.Policy | None,
    scope_key: str | None,
) -> tuple[list[str], dict[str, tuple[str | None, str | None]]]:
    """Members that resolve, pass policy and are not resting, with harness and model.

    This list is used only to choose the order. A policy error propagates.
    """

    home = Path(env.get("HOME", "~")).expanduser()
    eligible: list[str] = []
    identities: dict[str, tuple[str | None, str | None]] = {}
    for member in members:
        try:
            resolved = resolve_profile(
                member,
                registry=registry,
                routes=routes,
                env=env,
                home=home,
                prompt_source="<queue>",
                caller_args=(),
                now=now,
            )
        except _GROUP_MEMBER_ERRORS:
            continue
        identities[member] = (
            resolved.harness if resolved.harness else None,
            resolved.model if resolved.model else None,
        )
        if task_policy is not None:
            facts = policy.route_facts(resolved, resolved.harness, resolved.model)
            decision = policy.evaluate_scope_readonly(env, scope_key, task_policy, facts, now=now)
            if not decision.allowed:
                continue
        child_env, subject = group_member_context(resolved, env, home)
        if rests.active_rest(child_env, subject, now=now) is not None:
            continue
        eligible.append(member)
    return eligible, identities


def _adaptive_member_order(
    members: list[str],
    *,
    group: str,
    group_id: str,
    table: Mapping[str, Any],
    routes: Mapping[str, Any],
    registry: Mapping[str, Any],
    env: Mapping[str, str],
    now: datetime,
    task_policy: policy.Policy | None,
    scope_key: str | None,
    task_class: str | None,
) -> tuple[list[str], dict[str, Any]]:
    """The applied order for an opted-in group, or configured order when the decision fails.

    ``adaptive`` and the recommender are imported in this function, which runs only
    when the group has an adaptive table.
    """

    eligible, identities = _member_eligibility(
        members,
        routes=routes,
        registry=registry,
        env=env,
        now=now,
        task_policy=task_policy,
        scope_key=scope_key,
    )
    configured = [str(member) for member in members]
    try:
        adaptive_order = importlib.import_module("pitwall.agents.adaptive")
        from .profiles_resolve import observation_task_class

        decide_order = adaptive_order.decide_order
        record = decide_order(
            group=group,
            group_id=group_id,
            members=configured,
            eligible=eligible,
            adaptive_config=table,
            task_class=observation_task_class(env, argument=task_class),
            env=env,
            identities=identities,
        )
        raw_order = record.get("appliedOrder") if isinstance(record, Mapping) else None
        if not isinstance(record, Mapping) or not isinstance(raw_order, list):
            raise ValueError("adaptive order is not a permutation of the members")
        order = [str(item) for item in raw_order]
        if len(order) != len(configured) or set(order) != set(configured):
            raise ValueError("adaptive order is not a permutation of the members")
        decision: Mapping[str, Any] = record
    except Exception:  # reason: a failed adaptive decision keeps configured order
        order = list(configured)
        decision = _adaptive_error_record(configured)
    return order, _redact_adaptive_record(decision, routes=routes, registry=registry, env=env)


def _select_free_member(
    members: list[str],
    *,
    routes: Mapping[str, Any],
    registry: Mapping[str, Any],
    env: Mapping[str, str],
    now: datetime,
    exclude_subjects: frozenset[str] = frozenset(),
    ignore_rests: bool = False,
    task_policy: policy.Policy | None = None,
    scope_key: str | None = None,
    group: str | None = None,
    task_class: str | None = None,
    group_id: str | None = None,
) -> tuple[dict[str, Any] | None, list[tuple[str, str]], bool, dict[str, Any] | None]:
    """The first member allowed by policy and not resting, plus the adaptive record.

    A group with no adaptive table is walked in configured order and returns no
    record. An opted-in group is walked in ``appliedOrder``. The record's route
    names are redacted; the walk still uses the raw member names.
    """

    table = _group_adaptive_table(group, routes)
    if table is None or group is None:
        order = members
        adaptive_record: dict[str, Any] | None = None
    else:
        order, adaptive_record = _adaptive_member_order(
            members,
            group=group,
            group_id=group_id or _queue_group_id(None, group),
            table=table,
            routes=routes,
            registry=registry,
            env=env,
            now=now,
            task_policy=task_policy,
            scope_key=scope_key,
            task_class=task_class,
        )
    home = Path(env.get("HOME", "~")).expanduser()
    policy_refusals: list[tuple[str, str]] = []
    any_allowed = False
    for member in order:
        try:
            resolved = resolve_profile(
                member,
                registry=registry,
                routes=routes,
                env=env,
                home=home,
                prompt_source="<queue>",
                caller_args=(),
                now=now,
            )
        except _GROUP_MEMBER_ERRORS:
            continue
        if task_policy is not None:
            facts = policy.route_facts(resolved, resolved.harness, resolved.model)
            decision = policy.evaluate_scope_readonly(env, scope_key, task_policy, facts, now=now)
            if not decision.allowed:
                policy_refusals.append((decision.code or "policy.refused", decision.reason))
                continue
        any_allowed = True
        child_env, subject = group_member_context(resolved, env, home)
        if subject in exclude_subjects:
            continue
        if not ignore_rests and rests.active_rest(child_env, subject, now=now) is not None:
            continue
        concrete: dict[str, Any] = {
            "name": member,
            "provider": resolved.harness,
            "model": resolved.model,
        }
        if resolved.effort is not None:
            concrete["effort"] = resolved.effort
        return concrete, policy_refusals, any_allowed, adaptive_record
    return None, policy_refusals, any_allowed, adaptive_record


def _first_free_member(
    members: list[str],
    *,
    routes: Mapping[str, Any],
    registry: Mapping[str, Any],
    env: Mapping[str, str],
    now: datetime,
    exclude_subjects: frozenset[str] = frozenset(),
    ignore_rests: bool = False,
    task_policy: policy.Policy | None = None,
    scope_key: str | None = None,
    group: str | None = None,
    task_class: str | None = None,
    group_id: str | None = None,
) -> dict[str, Any] | None:
    """The first free member. An opted-in group uses the adaptive order."""

    concrete, _refusals, _any_allowed, _adaptive = _select_free_member(
        members,
        routes=routes,
        registry=registry,
        env=env,
        now=now,
        exclude_subjects=exclude_subjects,
        ignore_rests=ignore_rests,
        task_policy=task_policy,
        scope_key=scope_key,
        group=group,
        task_class=task_class,
        group_id=group_id,
    )
    return concrete


def _group_definition_route(
    task_id: str,
    record: Mapping[str, Any],
    *,
    routes: Mapping[str, Any],
    registry: Mapping[str, Any],
    env: Mapping[str, str],
    now: datetime,
    queue_id: str | None = None,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """The named route a group task's definition carries, and its adaptive record."""

    name = _group_route_name(record)
    assert name is not None
    members = _group_members(name, routes)
    if members is None:
        raise WorkflowRunError(
            f"queue task {task_id} names route group {name!r}, which is not configured"
        )
    try:
        task_policy, scope_key = _task_policy_and_scope(record, queue_id=queue_id)
    except policy.PolicyError as exc:
        raise _GroupPolicyRefusal(
            "policy.scope_error",
            _redact_policy_message(str(exc), routes=routes, registry=registry, env=env),
        ) from exc
    if record.get("policy") is not None and scope_key is None and queue_id is not None:
        scope_key = policy.scope_key(queue_id=queue_id, queue_task_id=task_id)
    raw_class = record.get("taskClass")
    task_class = raw_class if isinstance(raw_class, str) and raw_class else None
    group_id = _queue_group_id(queue_id, task_id)
    exclude_subjects = (
        _failed_over_subjects(record) if record.get("state") == "ready" else frozenset()
    )
    try:
        concrete, policy_refusals, any_allowed, adaptive_record = _select_free_member(
            members,
            routes=routes,
            registry=registry,
            env=env,
            now=now,
            exclude_subjects=exclude_subjects,
            task_policy=task_policy,
            scope_key=scope_key,
            group=name,
            task_class=task_class,
            group_id=group_id,
        )
        if concrete is None:
            concrete, policy_refusals, any_allowed, adaptive_record = _select_free_member(
                members,
                routes=routes,
                registry=registry,
                env=env,
                now=now,
                exclude_subjects=exclude_subjects,
                ignore_rests=True,
                task_policy=task_policy,
                scope_key=scope_key,
                group=name,
                task_class=task_class,
                group_id=group_id,
            )
    except policy.PolicyError as exc:
        raise _GroupPolicyRefusal(
            "policy.scope_error",
            _redact_policy_message(str(exc), routes=routes, registry=registry, env=env),
        ) from exc
    if concrete is None:
        if not any_allowed and policy_refusals:
            refusal_code, refusal_reason = policy_refusals[-1]
            redacted = _redact_policy_message(
                refusal_reason, routes=routes, registry=registry, env=env
            )
            raise _GroupPolicyRefusal(
                refusal_code, f"no allowed member in group {name!r} ({redacted})"
            )
        raise WorkflowRunError(f"every member of route group {name!r} is unavailable")
    return concrete, adaptive_record


def _task_definition(task_id: str, record: Mapping[str, Any]) -> dict[str, Any]:
    definition: dict[str, Any] = {
        "route": record.get("route"),
        "mode": record.get("mode", "write"),
        "prompt": {"file": f"prompts/{task_id}.md"},
        "dependsOn": list(record.get("dependsOn") or []),
        "contextFrom": record.get("contextFrom") or [],
        "timeoutSeconds": record.get("timeoutSeconds", _DEFAULT_TIMEOUT_SECONDS),
        "workspace": record.get("workspace") or "auto",
        "retry": record.get("retry"),
        "verify": record.get("verify") or [],
        "gates": record.get("gates") or [],
        "merge": bool(record.get("merge", False)),
        "maxFixRounds": record.get("maxFixRounds", _DEFAULT_MAX_FIX_ROUNDS),
    }
    for key in ("expect", "strictIdentity", "requireVerification"):
        if key in record:
            definition[key] = record[key]
    if record.get("fixRoute") is not None:
        definition["fixRoute"] = record["fixRoute"]
    if record.get("askSupport"):
        definition["askSupport"] = True
    if record.get("maxAsks") is not None:
        definition["maxAsks"] = record["maxAsks"]
    if record.get("policy") is not None:
        definition["policy"] = record["policy"]
    task_class = record.get("taskClass")
    if isinstance(task_class, str) and task_class:
        definition["taskClass"] = task_class
    return definition


def _stub_definition(record: Mapping[str, Any]) -> dict[str, Any]:
    """A valid stand-in so inactive tasks can still be dependency targets."""

    return {
        "route": {"provider": "opencode", "model": "inactive/queue-task"},
        "mode": "read",
        "prompt": {"text": "inactive queue task"},
        "dependsOn": list(record.get("dependsOn") or []),
    }


def _normalize_queue(
    store: QueueStore,
    repo_root: Path,
    document: Mapping[str, Any],
    runtime: _RuntimeConfig,
    registry: Mapping[str, Any],
) -> tuple[dict[str, Any], dict[str, str]]:
    snapshots = _prepare_prompt_snapshots(store, repo_root, document)
    definitions: dict[str, dict[str, Any]] = {}
    routes: Mapping[str, Any] | None = None
    now = datetime.now(UTC)
    queue_id = store.directory.name[:12]
    for record in document["tasks"]:
        task_id = str(record["id"])
        if record.get("state") not in _RUNNABLE_STATES:
            definitions[task_id] = _stub_definition(record)
            continue
        if _group_route_name(record) is None:
            definitions[task_id] = _task_definition(task_id, record)
            continue
        if record.get("state") in _LIVE_ATTEMPT_STATES:
            # A live or recovering attempt already has its dispatch; only a fresh
            # scheduling pass chooses a member.
            definitions[task_id] = _stub_definition(record)
            continue
        if routes is None:
            routes = load_profiles(store.env, registry=registry)
        try:
            concrete, adaptive_record = _group_definition_route(
                task_id,
                record,
                routes=routes,
                registry=registry,
                env=store.env,
                now=now,
                queue_id=queue_id,
            )
        except _GroupPolicyRefusal as exc:
            _fail_task(store, task_id, str(exc))
            definitions[task_id] = _stub_definition(record)
            continue
        except WorkflowRunError as exc:
            _park_task(
                store,
                task_id,
                "route_down",
                str(exc),
                verification_path=None,
                error=None,
            )
            definitions[task_id] = _stub_definition(record)
            continue
        definitions[task_id] = _task_definition(task_id, {**record, "route": concrete})
        if adaptive_record is not None and record.get("adaptive") != adaptive_record:
            _persist_adaptive(store, task_id, adaptive_record)
    raw = {
        "schemaVersion": 1,
        "name": f"queue-{store.directory.name[:12]}",
        "defaults": {
            "maxConcurrency": runtime.max_concurrency,
            "providerConcurrency": dict(runtime.provider_concurrency),
            "timeoutSeconds": _DEFAULT_TIMEOUT_SECONDS,
            "workspace": "auto",
            "failurePolicy": "continue",
            "gates": dict(runtime.gates),
            "maxFixRounds": _DEFAULT_MAX_FIX_ROUNDS,
        },
        "tasks": definitions,
    }
    try:
        normalized, _warnings = validate_workflow(
            raw,
            source_path=store.directory / "queue.json",
            repo_root=Path(repo_root),
            registry=registry,
            host="copilot",
        )
    except ValueError as exc:
        raise WorkflowRunError(f"queue task definition is invalid: {exc}") from exc
    return normalized, snapshots


def _attach_base(
    controller: _QueueController,
    store: QueueStore,
    env: Mapping[str, str],
    repo_root: Path,
    normalized: Mapping[str, Any],
    queue_id: str,
) -> None:
    uses_integration = any(
        task.get("mode") == "write" and _task_uses_delivery(task)
        for task in normalized["tasks"].values()
    )
    if not uses_integration:
        return
    run_document = _read_json(store.directory / "run.json")
    base_sha = run_document.get("baseSha")
    if not isinstance(base_sha, str) or not base_sha:
        base_sha = None
    branch = integration_branch_name(queue_id)
    exists = (
        _run_git_quiet(repo_root, ["show-ref", "--verify", "--quiet", f"refs/heads/{branch}"]) == 0
    )
    if base_sha is None or not exists or run_document.get("queueId") != queue_id:
        base_sha = _head_sha(repo_root)
        base_branch = _branch_name(repo_root)
        atomic_write_json(
            store.directory / "run.json",
            {
                "queueId": queue_id,
                "baseSha": base_sha,
                "baseBranch": base_branch,
            },
        )
        _warn_base_behind_upstream(env, repo_root, base_branch)
    controller.set_base(base_sha)
    ensure_integration(env, repo_root, queue_id=queue_id, base_sha=base_sha)


def _warn_base_behind_upstream(env: Mapping[str, str], repo_root: Path, base_branch: str) -> None:
    """Warn on the first pin when the local base is behind its upstream.

    Advisory only: the queue never fetches or pushes, so it builds on the local
    base. Any failure of the check is swallowed and the pin continues.
    """

    try:
        position = upstream_position(env, repo_root, base_branch)
    except Exception:  # reason: advisory only; a failed check must never stop the queue
        return
    if position is None:
        return
    upstream, _ahead, behind = position
    if behind <= 0:
        return
    print(
        f"pitwall agents: warning: base '{base_branch}' is {behind} commit(s) behind "
        f"'{upstream}' as of your last fetch; the queue will build on the local base",
        file=sys.stderr,
    )


def _run_git_quiet(repo_root: Path, argv: list[str]) -> int:
    result = subprocess.run(
        ["git", *argv],
        cwd=str(repo_root),
        capture_output=True,
        check=False,
    )
    return result.returncode


def _head_sha(repo_root: Path) -> str:
    result = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=str(repo_root),
        capture_output=True,
        check=True,
    )
    return result.stdout.decode("utf-8", errors="replace").strip()


def _branch_name(repo_root: Path) -> str:
    result = subprocess.run(
        ["git", "rev-parse", "--abbrev-ref", "HEAD"],
        cwd=str(repo_root),
        capture_output=True,
        check=False,
    )
    return result.stdout.decode("utf-8", errors="replace").strip() or "HEAD"


def _dispatch_alive(env: Mapping[str, str], dispatch_id: Any) -> bool:
    if not isinstance(dispatch_id, str) or not dispatch_id:
        return False
    run_path = state_root(env) / "runs" / dispatch_id / "run.json"
    try:
        document = json.loads(run_path.read_text(encoding="utf-8"))
    except OSError, json.JSONDecodeError:
        return False
    if not isinstance(document, dict):
        return False
    if document.get("state") in {
        "succeeded",
        "failed",
        "timed_out",
        "cancelled",
        "preflight_failed",
        "paused",
    }:
        return False
    supervisor = document.get("supervisor")
    pid = supervisor.get("pid") if isinstance(supervisor, Mapping) else None
    return _pid_alive(pid)


def _recover(controller: _QueueController, env: Mapping[str, str]) -> None:
    def recover(state: dict[str, Any]) -> None:
        for record in state["tasks"].values():
            current = record.get("state")
            if current not in {"running", "waiting_for_answer"}:
                continue
            attempts = record.get("attempts") or []
            dispatch_id = attempts[-1].get("dispatchId") if attempts else None
            if _dispatch_alive(env, dispatch_id):
                continue
            if current == "waiting_for_answer" and isinstance(dispatch_id, str):
                # ``_execute_task`` sees this and re-enters the paused dispatch's
                # ask wait loop instead of dispatching a fresh executor attempt,
                # exactly as ``resume_workflow`` does.
                record["pausedDispatchId"] = dispatch_id
            # ``_execute_task`` re-enters delivery when the last attempt
            # succeeded; otherwise it dispatches a fresh attempt.
            record["state"] = "pending"
            record["finishedAt"] = None

    controller.mutate(recover)


_BLOCKING_STATES = _FAILURE_STATES | {"cancelled"}
_BLOCK_CANDIDATE_STATES = frozenset({"pending", "ready", "held"})


def _has_blocking_ancestor(
    records: Mapping[str, Mapping[str, Any]], record: Mapping[str, Any]
) -> bool:
    """True when any direct or transitive dependency has failed or was cancelled."""

    stack = [str(dependency) for dependency in record.get("dependsOn") or []]
    seen: set[str] = set()
    while stack:
        dependency = stack.pop()
        if dependency in seen:
            continue
        seen.add(dependency)
        dependency_record = records.get(dependency)
        if dependency_record is None:
            continue
        if dependency_record.get("state") in _BLOCKING_STATES:
            return True
        stack.extend(str(item) for item in dependency_record.get("dependsOn") or [])
    return False


def _block_dependents(state: dict[str, Any]) -> None:
    changed = True
    while changed:
        changed = False
        for record in state["tasks"].values():
            if record.get("state") not in _BLOCK_CANDIDATE_STATES:
                continue
            if _has_blocking_ancestor(state["tasks"], record):
                record["state"] = "failed"
                record["outcome"] = "blocked"
                record["finishedAt"] = utc_now()
                changed = True


def _has_blocked_dependents(document: Mapping[str, Any]) -> bool:
    records = {
        str(record["id"]): record
        for record in document.get("tasks", [])
        if isinstance(record, Mapping)
    }
    return any(
        record.get("state") in _BLOCK_CANDIDATE_STATES and _has_blocking_ancestor(records, record)
        for record in records.values()
    )


def _document_record(document: Mapping[str, Any], task_id: str) -> dict[str, Any]:
    for record in document.get("tasks", []):
        if isinstance(record, dict) and str(record.get("id")) == task_id:
            return record
    raise WorkflowRunError(f"queue task {task_id} is missing from the queue document")


def _last_attempt(record: Mapping[str, Any]) -> Mapping[str, Any]:
    attempts = record.get("attempts")
    if isinstance(attempts, list) and attempts and isinstance(attempts[-1], Mapping):
        return attempts[-1]
    return {}


_EventSnapshot = dict[str, dict[str, Any]]


def _event_snapshot(document: Mapping[str, Any]) -> _EventSnapshot:
    """The per-task fields needed to detect a lifecycle transition."""

    snapshot: _EventSnapshot = {}
    for record in document.get("tasks", []):
        if not isinstance(record, Mapping):
            continue
        task_id = record.get("id")
        if not isinstance(task_id, str):
            continue
        merge_state = record.get("mergeState")
        gate_rounds = record.get("gateRounds")
        snapshot[task_id] = {
            "state": record.get("state"),
            "deliverySha": record.get("deliverySha"),
            "mergedSha": merge_state.get("mergedSha") if isinstance(merge_state, Mapping) else None,
            "parkReason": record.get("parkReason"),
            "parkDetail": record.get("parkDetail"),
            "dispatchId": _last_attempt(record).get("dispatchId"),
            "lastGateRound": gate_rounds[-1]
            if isinstance(gate_rounds, list)
            and gate_rounds
            and isinstance(gate_rounds[-1], Mapping)
            else None,
        }
    return snapshot


def _transition_events(
    before: Mapping[str, Mapping[str, Any]], after: Mapping[str, Mapping[str, Any]]
) -> list[_PendingEvent]:
    """Events for tasks whose persisted state changed in this edit.

    Keying off the old state differing from the new one keeps a resumed or
    re-entered transition from emitting its event a second time.
    """

    pending: list[_PendingEvent] = []
    for task_id, new in after.items():
        old = before.get(task_id)
        if old is None:
            continue
        old_state = old.get("state")
        new_state = new.get("state")
        if new_state == old_state:
            continue
        dispatch_id = new.get("dispatchId")
        if not isinstance(dispatch_id, str) or not dispatch_id:
            dispatch_id = None
        if new_state == "delivered":
            pending.append(
                _PendingEvent(
                    "task.delivered",
                    task_id,
                    dispatch_id,
                    {"deliverySha": new.get("deliverySha")},
                )
            )
        elif new_state == "gated":
            gate_round = new.get("lastGateRound")
            if not isinstance(gate_round, Mapping):
                gate_round = None
            pending.append(
                _PendingEvent(
                    "task.gated",
                    task_id,
                    dispatch_id,
                    {"green": bool(gate_round.get("green")) if gate_round else False, "gates": []},
                    gate_round,
                )
            )
        elif new_state == "merged":
            pending.append(
                _PendingEvent(
                    "task.merged", task_id, dispatch_id, {"mergedSha": new.get("mergedSha")}
                )
            )
        elif new_state == "parked":
            reason = new.get("parkReason")
            reason_text = reason if isinstance(reason, str) else ""
            detail = str(new.get("parkDetail") or "")[:200]
            pending.append(
                _PendingEvent(
                    "task.parked", task_id, dispatch_id, {"reason": reason_text, "detail": detail}
                )
            )
            if reason_text == "base_red":
                pending.append(
                    _PendingEvent("queue.base_red", task_id, dispatch_id, {"detail": detail})
                )
    return pending


def _failing_gate_names(
    env: Mapping[str, str],
    repo_root: Path,
    task_id: str,
    dispatch_id: str | None,
    gate_round: Mapping[str, Any] | None,
) -> list[str]:
    """The commands of the red gate run that produced this gated transition."""

    round_number = gate_round.get("round") if gate_round is not None else None
    names: list[str] = []
    try:
        for row in GateRunLog(queue_directory(env, repo_root)).rows():
            if row.get("taskId") != task_id or row.get("green") is not False:
                continue
            if dispatch_id is not None and row.get("dispatchId") != dispatch_id:
                continue
            if round_number is not None and row.get("round") != round_number:
                continue
            command = row.get("command")
            if isinstance(command, str) and command and command not in names:
                names.append(command)
    except Exception:  # reason: event data is best effort; the transition already happened
        return []
    return names


def _emit_pending(env: Mapping[str, str], repo_root: Path, pending: list[_PendingEvent]) -> None:
    """Emit collected transitions after every queue and merge lock is released."""

    for item in pending:
        try:
            data = dict(item.data)
            if item.event == "task.gated":
                data["gates"] = _failing_gate_names(
                    env, repo_root, item.task_id, item.dispatch_id, item.gate_round
                )
            emit_queue_event(
                env,
                repo_root,
                item.event,
                task_id=item.task_id,
                dispatch_id=item.dispatch_id,
                data=data,
            )
        except Exception:  # reason: lifecycle events are fail-open by contract
            continue


def _stderr_tail(path: Any) -> str:
    if not isinstance(path, str) or not path:
        return ""
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    for line in reversed(text.splitlines()):
        if line.strip():
            return line.strip()
    return ""


def _failure_evidence_line(failure: Mapping[str, Any] | None) -> str:
    """The first line of a classified failure's evidence, or an empty string.

    The evidence is the message the classifier matched and is already redacted
    and length-capped in ``result.json``; the attempt's stderr tail is often
    unrelated tool-server noise.
    """

    if failure is None:
        return ""
    evidence = failure.get("evidence")
    if not isinstance(evidence, str):
        return ""
    lines = evidence.splitlines()
    return lines[0].strip() if lines else ""


def _gate_failure_summary(
    env: Mapping[str, str], repo_root: Path, task_id: str, record: Mapping[str, Any]
) -> str:
    """The failing command and first error line of the task's last red gate."""

    last_red: Mapping[str, Any] | None = None
    for row in GateRunLog(queue_directory(env, repo_root)).rows():
        if row.get("taskId") == task_id and row.get("green") is False:
            last_red = row
    if last_red is not None:
        command = last_red.get("command")
        if isinstance(command, str) and command:
            error = last_red.get("error")
            if isinstance(error, str) and error:
                return f"{command}: {error}"
            return command
    rounds = record.get("gateRounds")
    last_round: Mapping[str, Any] = {}
    if isinstance(rounds, list) and rounds and isinstance(rounds[-1], Mapping):
        last_round = rounds[-1]
    number = last_round.get("round", 0)
    evidence = last_round.get("evidencePath") or record.get("verificationPath") or ""
    return f"gate round {number} was red; evidence {evidence}"


_PARK_FAILURE_KINDS = frozenset({"quota", "rate", "credit"})


def _attempt_failure(record: Mapping[str, Any]) -> Mapping[str, Any] | None:
    """The ``failure`` object from the last attempt's result, or ``None``.

    A missing path, a missing or unreadable file, invalid JSON or a non-object
    document all mean the attempt left no failure information.
    """

    return _read_attempt_failure(_last_attempt(record))


def _read_attempt_failure(attempt: Mapping[str, Any]) -> Mapping[str, Any] | None:
    path = attempt.get("resultPath")
    if not isinstance(path, str) or not path:
        return None
    try:
        document = json.loads(Path(path).read_text(encoding="utf-8"))
    except OSError, ValueError:
        return None
    if not isinstance(document, Mapping):
        return None
    failure = document.get("failure")
    return failure if isinstance(failure, Mapping) else None


def _failure_rest_until(failure: Mapping[str, Any]) -> str | None:
    rest = failure.get("rest")
    if not isinstance(rest, Mapping):
        return None
    until = rest.get("until")
    return until if isinstance(until, str) and until else None


def _failure_rest_subject(failure: Mapping[str, Any]) -> str | None:
    rest = failure.get("rest")
    if not isinstance(rest, Mapping):
        return None
    subject = rest.get("subject")
    return subject if isinstance(subject, str) and subject else None


def _failed_over_subjects(
    record: Mapping[str, Any], *, include_latest: bool = False
) -> frozenset[str]:
    """Subjects already tried in the current failover chain."""
    attempts = record.get("attempts")
    if not isinstance(attempts, list):
        return frozenset()
    subjects: set[str] = set()
    for index, attempt in enumerate(reversed(attempts)):
        if not isinstance(attempt, Mapping) or not (
            attempt.get("failedOver") is True or (index == 0 and include_latest)
        ):
            break
        subject = _failure_rest_subject(_read_attempt_failure(attempt) or {})
        if subject is not None:
            subjects.add(subject)
    return frozenset(subjects)


def _route_failover_available(
    record: Mapping[str, Any],
    *,
    env: Mapping[str, str],
    registry: Mapping[str, Any],
    now: datetime,
    queue_id: str | None = None,
) -> bool:
    """True when a group task has another member a safe limit failure can hand to."""

    name = _group_route_name(record)
    if name is None:
        return False
    failure = _attempt_failure(record)
    if failure is None or failure.get("failoverSafe") is not True:
        return False
    kind = failure.get("kind")
    if not isinstance(kind, str) or kind not in _PARK_FAILURE_KINDS:
        return False
    try:
        routes = load_profiles(env, registry=registry)
    except ProfilesError:
        return False
    members = _group_members(name, routes)
    if not members or len(record.get("attempts", [])) >= len(members):
        return False
    latest = _last_attempt(record)
    if not replay.can_retry(latest.get("resultPath"), latest.get("dispatchId", "")):
        return False
    exclude = _failed_over_subjects(record, include_latest=True)
    raw_class = record.get("taskClass")
    task_class = raw_class if isinstance(raw_class, str) and raw_class else None
    task_id = record.get("id")
    try:
        task_policy, scope_key = _task_policy_and_scope(record, queue_id=queue_id)
        return (
            _first_free_member(
                members,
                routes=routes,
                registry=registry,
                env=env,
                now=now,
                exclude_subjects=exclude,
                ignore_rests=True,
                task_policy=task_policy,
                scope_key=scope_key,
                group=name,
                task_class=task_class,
                group_id=_queue_group_id(queue_id, task_id if isinstance(task_id, str) else ""),
            )
            is not None
        )
    except policy.PolicyError:
        return False


def _fail_over(store: QueueStore, task_id: str, record: Mapping[str, Any]) -> None:
    """Return a group task to ready so the next pass picks another member."""

    name = _group_route_name(record) or ""
    failure = _attempt_failure(record) or {}
    pending: list[_PendingEvent] = []

    def apply(document: dict[str, Any]) -> None:
        before = _event_snapshot(document)
        task = _document_record(document, task_id)
        attempts = task.get("attempts")
        if isinstance(attempts, list) and attempts and isinstance(attempts[-1], dict):
            attempts[-1]["status"] = "superseded"
            attempts[-1]["failedOver"] = True
        for key in (
            "parkReason",
            "parkDetail",
            "parkedAt",
            "error",
            "gateRounds",
            "mergeState",
            "deliverySha",
            "pausedDispatchId",
            "waitingOn",
        ):
            task.pop(key, None)
        task["state"] = "ready"
        pending.extend(_transition_events(before, _event_snapshot(document)))

    store.edit(apply)
    _emit_pending(store.env, store.repo_root, pending)
    emit_queue_event(
        store.env,
        store.repo_root,
        "task.failed_over",
        task_id=task_id,
        data={
            "group": name,
            "kind": failure.get("kind"),
            "restUntil": _failure_rest_until(failure),
        },
    )


def _park_reason(
    record: Mapping[str, Any], task_state: str, failure: BaseException | None
) -> str | None:
    """The park reason for a finished task, or ``None`` when it stays a failure."""

    if isinstance(failure, NoGatesConfigured):
        return "gate_command_needed"
    if isinstance(failure, policy.PolicyError):
        return None
    merge_state = record.get("mergeState")
    merge_status = merge_state.get("status") if isinstance(merge_state, Mapping) else None
    if task_state == "verification_failed":
        if merge_status == "conflict":
            return "merge_conflict"
        if merge_status == "base_red":
            return "base_red"
        if merge_status == "refused":
            return None
        return "fix_rounds_exhausted"
    last_attempt = _last_attempt(record)
    if last_attempt.get("status") == "preflight_failed" or last_attempt.get("exitCode") == 78:
        return "route_down"
    attempt_failure = _attempt_failure(record)
    if (
        attempt_failure is not None
        and isinstance(attempt_failure.get("kind"), str)
        and attempt_failure.get("kind") in _PARK_FAILURE_KINDS
    ):
        return "route_down"
    error = record.get("error")
    if isinstance(error, str) and (
        "maxAsks bound" in error or "cannot resume paused dispatches" in error
    ):
        return "ask_unanswered"
    return None


def _park_detail(
    reason: str,
    record: Mapping[str, Any],
    *,
    task_id: str,
    env: Mapping[str, str],
    repo_root: Path,
    failure: BaseException | None,
) -> str:
    if reason == "gate_command_needed":
        suggested = record.get("suggestedGates")
        return json.dumps(suggested) if isinstance(suggested, Mapping) else "{}"
    if reason == "ask_unanswered":
        message = str(failure) if failure is not None else record.get("error")
        return str(message or "the ask was not answered")
    if reason == "route_down":
        attempt = _last_attempt(record)
        status = attempt.get("status")
        summary = f"attempt ended {status}" if isinstance(status, str) else "attempt failed"
        exit_code = attempt.get("exitCode")
        if isinstance(exit_code, int) and not isinstance(exit_code, bool):
            summary += f" (exit {exit_code})"
        attempt_failure = _attempt_failure(record)
        kind = attempt_failure.get("kind") if attempt_failure is not None else None
        if isinstance(kind, str) and kind:
            summary += f" [{kind}"
            until = _failure_rest_until(attempt_failure) if attempt_failure is not None else None
            if until:
                summary += f"; rests until {until}"
            summary += "]"
        tail = _failure_evidence_line(attempt_failure) or _stderr_tail(attempt.get("stderrPath"))
        return f"{summary}: {tail}" if tail else summary
    if reason in {"merge_conflict", "base_red"}:
        merge_state = record.get("mergeState")
        if isinstance(merge_state, Mapping):
            detail = merge_state.get("detail")
            if isinstance(detail, str) and detail.strip():
                return detail.splitlines()[0]
    return _gate_failure_summary(env, repo_root, task_id, record)


def _fail_task(
    store: QueueStore,
    task_id: str,
    message: str,
) -> None:
    pending: list[_PendingEvent] = []

    def apply(document: dict[str, Any]) -> None:
        before = _event_snapshot(document)
        record = _document_record(document, task_id)
        record["state"] = "failed"
        record["outcome"] = "failed"
        record["error"] = message
        record["finishedAt"] = utc_now()
        for key in ("parkReason", "parkDetail", "parkedAt"):
            record.pop(key, None)
        pending.extend(_transition_events(before, _event_snapshot(document)))

    store.edit(apply)
    _emit_pending(store.env, store.repo_root, pending)


def _park_task(
    store: QueueStore,
    task_id: str,
    reason: str,
    detail: str,
    *,
    verification_path: str | None,
    error: BaseException | None,
) -> None:
    pending: list[_PendingEvent] = []

    def apply(document: dict[str, Any]) -> None:
        before = _event_snapshot(document)
        record = _document_record(document, task_id)
        record["verificationPath"] = verification_path
        record["finishedAt"] = utc_now()
        if error is not None:
            record["error"] = str(error)
        park(document, task_id, reason, detail=detail)
        pending.extend(_transition_events(before, _event_snapshot(document)))

    store.edit(apply)
    _emit_pending(store.env, store.repo_root, pending)


def _snapshot(store: QueueStore, queue_id: str, base_sha: str | None) -> dict[str, Any]:
    document = store.read()
    return {
        "queueId": queue_id,
        "directory": str(store.directory),
        "baseSha": base_sha,
        "tasks": {str(record["id"]): record for record in document["tasks"]},
    }


def _record_lock_holder(lease: _WorkflowFileLock) -> None:
    """Write this process's pid into the held ``runner.lock`` file.

    The flock is the lock; the pid is only a breadcrumb so ``queue doctor``
    can tell a crash (non-empty, unheld) from a clean exit (empty, unheld).
    The lease's descriptor is opened write-only, so it is truncated first.
    """

    descriptor = lease.descriptor
    if descriptor is None:
        return
    os.ftruncate(descriptor, 0)
    os.lseek(descriptor, 0, os.SEEK_SET)
    os.write(descriptor, str(os.getpid()).encode("ascii"))


def _clear_lock_holder(lease: _WorkflowFileLock) -> None:
    """Empty the held ``runner.lock`` file so a normal exit leaves no pid."""

    descriptor = lease.descriptor
    if descriptor is None:
        return
    os.ftruncate(descriptor, 0)


def _scan_inspection(env: Mapping[str, str], repo_root: Path) -> None:
    """Run an inspection scan, swallowing a scan failure so the run goes on."""

    from .inspection import InspectionError, scan

    try:
        scan(env, repo_root, force=False)
    except InspectionError, QueueError:
        return


def _park_guard_task(store: QueueStore, task_id: str, reason: str, detail: str) -> None:
    pending: list[_PendingEvent] = []

    def apply(state: dict[str, Any]) -> None:
        before = _event_snapshot(state)
        record = _document_record(state, task_id)
        record["finishedAt"] = utc_now()
        if reason == "gate_command_needed":
            record["guardPending"] = True
        park(state, task_id, reason, detail=detail)
        pending.extend(_transition_events(before, _event_snapshot(state)))

    store.edit(apply)
    _emit_pending(store.env, store.repo_root, pending)


def _task_launch_env(
    env: Mapping[str, str],
    *,
    queue_id: str | None = None,
    task_id: str,
    queued_at: str | None,
    task: Mapping[str, Any] | None = None,
) -> dict[str, str]:
    launch_env = dict(env)
    if queue_id is not None:
        launch_env["PITWALL_AGENTS_QUEUE_ID"] = queue_id
    launch_env["PITWALL_AGENTS_QUEUE_TASK_ID"] = task_id
    launch_env["PITWALL_AGENTS_QUEUED_AT"] = queued_at or utc_now()
    if task is not None:
        apply_task_class_env(launch_env, task)
    return launch_env


def _persist_adaptive(store: QueueStore, task_id: str, record: Mapping[str, Any]) -> None:
    """Store the adaptive record on the queue task. This does not add an attempt."""

    def apply(document: dict[str, Any]) -> None:
        task = _document_record(document, task_id)
        if task.get("adaptive") != record:
            task["adaptive"] = dict(record)

    store.edit(apply)


def _attach_group_adaptive(path: Path, record: Mapping[str, Any]) -> None:
    """Copy the adaptive record onto the queue group result. A write failure stays quiet."""

    try:
        document = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(document, dict) or document.get("adaptive") == record:
            return
        document["adaptive"] = dict(record)
        atomic_write_json(path, document)
    except OSError, ValueError:
        return


def run_queue(
    env: Mapping[str, str],
    repo_root: Path,
    *,
    runner: TaskRunner | None = None,
    max_concurrency: int | None = None,
) -> dict[str, Any]:
    """Run the queue's ready tasks in the foreground until nothing is runnable."""

    store = QueueStore(env, Path(repo_root))
    ensure_private_directory(store.directory)
    queue_id = store.directory.name[:12]
    runner_lease = _WorkflowFileLock(store.directory, "runner.lock", nonblocking=True)
    if not runner_lease.acquire():
        raise WorkflowRunError(f"queue {queue_id} already has an active runner")
    _record_lock_holder(runner_lease)
    cancel_event = threading.Event()
    production = runner if isinstance(runner, _ProductionRunner) else None

    def request_cancel(_signum: int, _frame: Any) -> None:
        cancel_event.set()
        if production is not None:
            production.cancel_active()

    old_handlers: dict[int, Any] = {}
    try:
        if threading.current_thread() is threading.main_thread():
            for signum in (signal.SIGINT, signal.SIGTERM):
                old_handlers[signum] = signal.getsignal(signum)
                signal.signal(signum, request_cancel)

        runtime = _runtime_config(store, max_concurrency)
        document = store.read()
        if not document["tasks"]:
            return _snapshot(store, queue_id, None)
        registry = load_registry()
        normalized, snapshots = _normalize_queue(
            store, Path(repo_root), document, runtime, registry
        )
        controller = _QueueController(
            store,
            queue_id,
            env=env,
            repo_root=Path(repo_root),
            base_sha=None,
            prompt_snapshots=snapshots,
        )
        _recover(controller, env)
        selected_runner: TaskRunner = runner or _ProductionRunner(registry, env)
        futures: dict[Future[tuple[str, str | None]], tuple[str, str]] = {}
        harness_active: dict[str, int] = {}
        ready_at: dict[str, str] = {}

        with ThreadPoolExecutor(
            max_workers=runtime.max_concurrency, thread_name_prefix="pitwall-queue"
        ) as executor:
            last_scan: float | None = None
            while not cancel_event.is_set():
                now = time.monotonic()
                if last_scan is None or now - last_scan >= _SCAN_SECONDS:
                    last_scan = now
                    _scan_inspection(env, Path(repo_root))
                document = store.read()
                if not document["tasks"]:
                    break
                if _has_blocked_dependents(document):
                    controller.mutate(_block_dependents)
                normalized, snapshots = _normalize_queue(
                    store, Path(repo_root), document, runtime, registry
                )
                if _has_blocked_dependents(store.read()):
                    controller.mutate(_block_dependents)
                controller.update_prompts(snapshots)
                controller.refresh()
                _attach_base(controller, store, env, Path(repo_root), normalized, queue_id)
                auto = _auto_answer(normalized, env, registry)
                active_ids = {task_id for task_id, _harness in futures.values()}
                ready = [
                    task_id
                    for task_id in ready_task_ids(controller.state)
                    if task_id not in active_ids
                ]
                for task_id in ready:
                    ready_at.setdefault(task_id, utc_now())
                for task_id in ready:
                    if cancel_event.is_set() or len(futures) >= runtime.max_concurrency:
                        break
                    harness = normalized["tasks"][task_id]["route"]["provider"]
                    limit = runtime.provider_concurrency.get(harness, runtime.max_concurrency)
                    if harness_active.get(harness, 0) >= limit:
                        continue
                    task_env = _task_launch_env(
                        env,
                        queue_id=queue_id,
                        task_id=task_id,
                        queued_at=ready_at.pop(task_id, None),
                        task=_document_record(document, task_id),
                    )
                    future = executor.submit(
                        _execute_task,
                        task_id,
                        normalized,
                        controller,
                        task_env,
                        Path(repo_root),
                        selected_runner,
                        cancel_event,
                        auto,
                    )
                    futures[future] = (task_id, harness)
                    harness_active[harness] = harness_active.get(harness, 0) + 1
                if not futures:
                    break
                completed, _pending = wait(
                    tuple(futures), timeout=_POLL_SECONDS, return_when=FIRST_COMPLETED
                )
                for future in completed:
                    task_id, harness = futures.pop(future)
                    harness_active[harness] -= 1
                    failure: BaseException | None = None
                    try:
                        task_state, verification_path = future.result()
                    except NoGatesConfigured as exc:  # a merge/gates task with no quick gates
                        failure = exc
                        task_state, verification_path = "failed", None
                    except Exception as exc:  # reason: task failures are recorded per task; one failure must not stop the queue run
                        failure = exc
                        task_state, verification_path = "failed", None

                    record = _document_record(store.read(), task_id)
                    reason = _park_reason(record, task_state, failure)
                    if reason == "route_down" and _route_failover_available(
                        record,
                        env=env,
                        registry=registry,
                        now=datetime.now(UTC),
                        queue_id=queue_id,
                    ):
                        _fail_over(store, task_id, record)
                        controller.refresh()
                        continue
                    summary = None
                    if _group_route_name(record):
                        try:
                            summary = publish_queue_group(env, record, task_state)
                            adaptive_record = record.get("adaptive")
                            if summary is not None and isinstance(adaptive_record, Mapping):
                                _attach_group_adaptive(summary, adaptive_record)
                            if (
                                isinstance(selected_runner, _ProductionRunner)
                                and task_state in ("succeeded", "verified")
                                and record.get("acceptance", {}).get("expect") == "answer"
                                and (
                                    summary is None
                                    or selected_artifact(summary)
                                    != state_root(env)
                                    / "runs"
                                    / _last_attempt(record)["dispatchId"]
                                    / "stdout.log"
                                )
                            ):
                                raise WorkflowRunError("missing authoritative group answer")
                        except (OSError, ValueError, WorkflowRunError) as exc:
                            failure = exc
                            task_state = "failed"
                    if reason is not None:
                        detail = _park_detail(
                            reason,
                            record,
                            task_id=task_id,
                            env=env,
                            repo_root=Path(repo_root),
                            failure=failure,
                        )
                        _park_task(
                            store,
                            task_id,
                            reason,
                            detail,
                            verification_path=verification_path,
                            error=failure,
                        )
                        controller.refresh()
                        continue

                    if failure is not None:

                        def record_error(
                            state: dict[str, Any],
                            task_id: str = task_id,
                            message: str = str(failure),
                        ) -> None:
                            state["tasks"][task_id]["error"] = message

                        controller.mutate(record_error)

                    def complete(
                        state: dict[str, Any],
                        task_id: str = task_id,
                        task_state: str = task_state,
                        summary: Path | None = summary,
                        verification_path: str | None = verification_path,
                    ) -> None:
                        record = state["tasks"][task_id]
                        record["state"] = task_state
                        if summary is not None:
                            record["groupResultPath"] = str(summary)
                        record["verificationPath"] = verification_path
                        record["finishedAt"] = utc_now()
                        if task_state in _FAILURE_STATES or task_state == "cancelled":
                            _block_dependents(state)

                    controller.mutate(complete)
                    if task_state == "merged":
                        merged_record = _document_record(store.read(), task_id)
                        if merged_record.get("source") == "inspection":
                            reason, detail = record_inspection_guard(env, Path(repo_root), task_id)
                            if reason is not None:
                                _park_guard_task(store, task_id, reason, detail)
                            controller.refresh()

        if cancel_event.is_set():

            def cancel_remaining(state: dict[str, Any]) -> None:
                for record in state["tasks"].values():
                    if record.get("state") in {
                        "pending",
                        "ready",
                        "running",
                        "waiting_for_answer",
                    }:
                        record["state"] = "cancelled"
                        record["finishedAt"] = utc_now()

            controller.mutate(cancel_remaining)
        return _snapshot(store, queue_id, controller.state.get("baseSha"))
    finally:
        for restore_signum, handler in old_handlers.items():
            signal.signal(restore_signum, handler)
        _clear_lock_holder(runner_lease)
        runner_lease.release()


def wait_for_attention(
    env: Mapping[str, str],
    repo_root: Path,
    *,
    timeout_seconds: float | None = None,
) -> str:
    """Block until a decision, a red base or an idle queue needs the session."""

    store = QueueStore(env, Path(repo_root))
    deadline = (
        None if timeout_seconds is None else time.monotonic() + max(0.0, float(timeout_seconds))
    )
    while True:
        document = store.read()
        tasks = document["tasks"]
        if not tasks:
            return "idle"
        if any(task.get("state") in _DECISION_STATES for task in tasks):
            return "decision"
        if BaseHealth(store.directory).is_red():
            return "base_red"
        if not any(task.get("state") in _ACTIVE_STATES for task in tasks):
            return "idle"
        if deadline is None:
            time.sleep(_ATTENTION_POLL_SECONDS)
            continue
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return "timeout"
        time.sleep(min(_ATTENTION_POLL_SECONDS, remaining))
