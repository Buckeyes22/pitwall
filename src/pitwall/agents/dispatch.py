"""Shared dispatch state machine and legacy-shim compatibility surface."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import signal
import sys
import threading
import time
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from . import ledger_repair, replay, timing

if TYPE_CHECKING:
    from . import policy
    from .profiles_resolve import ResolvedProfile


from pitwall.providers.model_studio import catalog as model_studio
from pitwall.security.redaction import secret_findings

from . import rests
from .caller import SESSION_ENV, Caller, resolve_caller
from .channel import (
    CHANNEL_ATTEMPT_ENV,
    CHANNEL_DISPATCH_ENV,
    CHANNEL_STATE_ROOT_ENV,
    ORCHESTRATOR_SESSION_ENV,
    ChannelConfig,
    SteerWatcher,
    ask_event_data,
    expire_overdue,
    ledger_fields,
    listener_active,
    load_channel_config,
    parse_max_asks,
    write_channel_config,
)
from .errors import EX_CONFIG, EX_NOPERM, UsageError
from .events import EventEmitter
from .failure import classify_run
from .harnesses import get_adapter
from .harnesses.base import ParsedRequest, parse_duration_seconds
from .hooks import HookRunner
from .mailbox import DEFAULT_MAX_ASKS, MAX_DEADLINE_S, derive_deadline_s
from .pids import process_identity
from .process import ProcessResult, run_process
from .profiles import resolved_endpoint
from .result import (
    EVIDENCE_FILE,
    POLICY_VERSION,
    response_issue,
    result_digest,
    validate_evidence,
    validate_group,
    validate_result,
)
from .run_store import (
    FILE_MODE,
    MANAGED_LAUNCH_ENV,
    OWNED_CLEANUP_ENV,
    TERMINAL_STATES,
    RunStore,
    atomic_write_json,
    find_run,
    ledger_path,
    locked,
    state_root,
    utc_now,
)
from .token_usage import TokenUsage
from .workspace import (
    Changeset,
    OwnershipError,
    UsageConfigurationError,
    WorkspaceError,
    WorkspaceRequest,
    adopt_worktree,
    capture_changes,
    load_worktree_metadata,
    prepare_isolated_worktree,
    resolve_workspace,
)

TRANSITIONS = {
    "created": {"preflighting"},
    "preflighting": {"preflight_failed", "ready", "failed"},
    "ready": {"workspace_preparing", "running", "failed"},
    "workspace_preparing": {"workspace_ready", "failed"},
    "workspace_ready": {"running", "failed"},
    "running": {"succeeded", "failed", "timed_out", "cancelled", "paused"},
    "paused": {"preflighting", "running", "failed", "cancelled"},
}

#: A harness exits with this code when it pauses on a blocking question it
#: wrote to the run mailbox (tier-4 ask contract). 124 (timeout) and 130
#: (cancellation) are already reserved; 75 (EX_TEMPFAIL) was free.
PAUSED_EXIT_CODE = 75
POLICY_ENV_VAR = "PITWALL_AGENTS_POLICY_SCOPE"
POLICY_FILE_ENV_VAR = "PITWALL_AGENTS_POLICY_FILE"

#: Dispatcher-identity variables that must never reach a harness environment:
#: a harness that dispatches again would read them as its own identity and
#: collide with the parent's dispatch id (plan Decision 8).
_DISPATCHER_IDENTITY = (
    "PITWALL_AGENTS_DISPATCH_ID",
    "PITWALL_AGENTS_ATTEMPT",
    "PITWALL_AGENTS_WORKFLOW_ID",
    "PITWALL_AGENTS_TASK_ID",
    "PITWALL_AGENTS_GROUP_CONTEXT",
    "PITWALL_AGENTS_GROUP_ID",
    # Queue timing is dispatcher-side. The child harness must not observe it.
    "PITWALL_AGENTS_QUEUED_AT",
    "PITWALL_AGENTS_QUEUE_ID",
    "PITWALL_AGENTS_QUEUE_TASK_ID",
    MANAGED_LAUNCH_ENV,
)


def _wall_now() -> datetime:
    return datetime.now(UTC)


def _parse_iso_utc(raw: str | None) -> datetime | None:
    if not isinstance(raw, str) or not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(UTC)


def _elapsed_wall_ms(earlier: datetime, later: datetime) -> int:
    delta = later - earlier
    if delta <= timedelta(0):
        return 0
    return int(delta // timedelta(milliseconds=1))


def _sum_optional_int(left: Any, right: Any) -> int | None:
    left_ok = type(left) is int and left >= 0
    right_ok = type(right) is int and right >= 0
    if not left_ok and not right_ok:
        return None
    return (int(left) if left_ok else 0) + (int(right) if right_ok else 0)


def _max_optional_int(left: Any, right: Any) -> int | None:
    left_ok = type(left) is int and left >= 0
    right_ok = type(right) is int and right >= 0
    if left_ok and right_ok:
        return max(int(left), int(right))
    if left_ok:
        return int(left)
    if right_ok:
        return int(right)
    return None


def _ensure_clock(clock: timing.PhaseClock | None) -> timing.PhaseClock:
    if clock is None:
        clock = timing.PhaseClock()
    if clock.ms("cliStartup") is None:
        startup_ms = timing.process_age_ms()
        if startup_ms is not None:
            clock.add("cliStartup", startup_ms)
    return clock


def _group_context(raw: str | None, harness_id: str) -> dict[str, Any] | None:
    """The route-group attempt record route-shim hands a member dispatch.

    The value is internal routing state, not something the harness may read, so
    the caller pops it from the environment first. A malformed value is ignored
    with one stderr note: it must never fail the dispatch.
    """
    if raw is None:
        return None
    try:
        value = json.loads(raw)
        validate_group(value)
    except json.JSONDecodeError, ValueError:
        print(f"{harness_id}-shim: note: ignoring a malformed group context", file=sys.stderr)
        return None
    return cast(dict[str, Any], value)


def _legacy_timestamp() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S")


_ledger_path = ledger_path

DECISION_FILE = "decision.json"
DECISION_SCHEMA_VERSION = 1


def write_decision(run_dir: Path, record: Mapping[str, Any]) -> None:
    """Atomically write ``decision.json`` inside ``run_dir``."""
    atomic_write_json(run_dir / DECISION_FILE, record)


def _validate_decision(doc: Any) -> None:
    if not isinstance(doc, dict):
        raise ValueError("decision record must be an object")
    if type(doc.get("schemaVersion")) is not int or doc["schemaVersion"] != DECISION_SCHEMA_VERSION:
        raise ValueError("unsupported decision schemaVersion")
    dispatch_id = doc.get("dispatchId")
    if not isinstance(dispatch_id, str):
        raise ValueError("dispatchId must be a UUID string")
    try:
        uuid.UUID(dispatch_id)
    except (ValueError, TypeError, AttributeError) as exc:
        raise ValueError("dispatchId must be a valid UUID") from exc
    for field in ("workflowId", "taskId", "queueTaskId", "groupId", "parentDispatchId"):
        val = doc.get(field)
        if val is not None and not isinstance(val, str):
            raise ValueError(f"{field} must be a string or null")
    attempt = doc.get("attempt")
    if attempt is not None and (type(attempt) is not int or attempt < 1):
        raise ValueError("attempt must be a positive integer or null")
    if not isinstance(doc.get("snapshotDigest"), str):
        raise ValueError("snapshotDigest must be a string")
    trace = doc.get("trace")
    if not isinstance(trace, dict) or trace.get("schemaVersion") != 1:
        raise ValueError("trace must be a schemaVersion 1 trace object")


def read_decision(run_dir: Path) -> tuple[dict[str, Any] | None, str | None]:
    """Read and validate ``decision.json`` from ``run_dir`` without raising."""
    path = run_dir / DECISION_FILE
    try:
        if path.is_symlink():
            return None, "unreadable"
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
        _validate_decision(doc)
    except ValueError as exc:
        return None, f"invalid: {exc}"
    return doc, None


def _ledger_record(
    env: Mapping[str, str],
    *,
    dispatch_id: str,
    harness: str,
    model: str,
    event: str,
    hold: bool = False,
    exit_code: int | None = None,
    wall_seconds: int | None = None,
    wall_ms: int | None = None,
    outcome: str | None = None,
    supervisor_timeout: bool | None = None,
    workspace: str = "shared",
    profile: str | None = None,
    route: str | None = None,
    revived: bool = False,
    ask_ids: list[str] | None = None,
    channel: Mapping[str, Any] | None = None,
    soft_denial_reason: str | None = None,
    caller: Caller | None = None,
    usage: TokenUsage | None = None,
    usage_error: str | None = None,
) -> dict[str, Any]:
    record: dict[str, Any] = {
        "ts": _legacy_timestamp(),
        "shim": harness,
        "model": model,
        "event": event,
        "source": "shim",
        "schema_version": 4,
        "dispatch_id": dispatch_id,
        "workflow_id": env.get("PITWALL_AGENTS_WORKFLOW_ID") or None,
        "task_id": env.get("PITWALL_AGENTS_TASK_ID") or None,
        "attempt": int(env.get("PITWALL_AGENTS_ATTEMPT", "1")),
        "workspace": workspace,
        "route": route,
    }
    if profile is not None:
        record["profile"] = profile
    if revived:
        record["revived"] = True
    if ask_ids is not None:
        record["askIds"] = list(ask_ids)
    if channel:
        record.update(channel)
    if soft_denial_reason is not None:
        record["softDenialReason"] = soft_denial_reason
    if caller is not None:
        record["session"] = caller.session
        if caller.parent_dispatch_id:
            record["parentDispatchId"] = caller.parent_dispatch_id
    if event == "finished":
        record["usage"] = usage.to_public_dict() if usage is not None else None
        if usage_error is not None:
            record["usageError"] = usage_error
    if exit_code is not None:
        record["exit"] = exit_code
    if wall_seconds is not None:
        record["wall_s"] = wall_seconds
    if wall_ms is not None:
        record["wall_ms"] = wall_ms
    if outcome is not None:
        record["outcome"] = outcome
    if supervisor_timeout is not None:
        record["supervisor_timeout"] = supervisor_timeout
    return record if hold else ledger_repair.publish(env, record)


def _receipts_enabled(env: Mapping[str, str]) -> bool:
    return env.get("SHIM_RESULT", "0") == "1"


def _emit_sentinel(
    exit_code: int,
    *,
    leading_newline: bool,
    receipt: dict[str, Any] | None = None,
) -> None:
    payload = b"\n" if leading_newline else b""
    if receipt is not None:
        encoded = json.dumps(receipt, ensure_ascii=False, separators=(",", ":"))
        payload += f"SHIM-RESULT {encoded}\n".encode()
    payload += f"SHIM-DONE exit={exit_code}\n".encode("ascii")
    sys.stdout.flush()  # text-layer output (the --help usage) must precede the sentinel
    sys.stdout.buffer.write(payload)
    sys.stdout.buffer.flush()


def _timeout_from_env(env: Mapping[str, str], harness_id: str) -> float:
    raw = env.get("PITWALL_AGENTS_TIMEOUT_SECS", "1140")
    try:
        return parse_duration_seconds(raw)
    except ValueError:
        raise UsageError(
            f"{harness_id}-shim: PITWALL_AGENTS_TIMEOUT_SECS={raw!r} is not a positive duration "
            "(use seconds, or a number with an s, m, h, or d suffix)"
        ) from None


def _read_prompt(source: str) -> bytes:
    if source == "-":
        return sys.stdin.buffer.read()
    return Path(source).read_bytes()


@dataclass(slots=True)
class RoutingOptions:
    retain_prompt: bool = False
    workspace: str = "shared"
    task_mode: str | None = None
    base: str | None = None
    adopt: str | None = None
    ask_support: bool | None = None
    max_asks: int | None = None
    expected: str | None = None
    strict_identity: bool = False
    policy_file: str | None = None


@dataclass(slots=True, frozen=True)
class DispatchContext:
    dispatch_id: str
    workflow_id: str | None
    task_id: str | None
    attempt: int
    effort: str | None


def _dispatch_context(env: Mapping[str, str]) -> DispatchContext:
    raw_dispatch = env.get("PITWALL_AGENTS_DISPATCH_ID")
    dispatch_id = raw_dispatch or str(uuid.uuid4())
    try:
        uuid.UUID(dispatch_id)
    except (ValueError, TypeError, AttributeError) as exc:
        raise UsageError("PITWALL_AGENTS_DISPATCH_ID must be a UUID") from exc
    workflow_id = env.get("PITWALL_AGENTS_WORKFLOW_ID") or None
    task_id = env.get("PITWALL_AGENTS_TASK_ID") or None
    try:
        attempt = int(env.get("PITWALL_AGENTS_ATTEMPT", "1"))
    except ValueError as exc:
        raise UsageError("PITWALL_AGENTS_ATTEMPT must be a positive integer") from exc
    if attempt < 1:
        raise UsageError("PITWALL_AGENTS_ATTEMPT must be a positive integer")
    return DispatchContext(
        dispatch_id=dispatch_id,
        workflow_id=workflow_id,
        task_id=task_id,
        attempt=attempt,
        effort=env.get("PITWALL_AGENTS_EFFORT") or None,
    )


def _strip_routing_args(argv: list[str]) -> tuple[list[str], RoutingOptions]:
    options = RoutingOptions()
    forwarded: list[str] = []
    index = 0
    while index < len(argv):
        argument = argv[index]
        if argument == "--routing-retain-prompt":
            options.retain_prompt = True
            index += 1
            continue
        if argument == "--routing-ask-support":
            options.ask_support = True
            index += 1
            continue
        if argument == "--routing-strict-identity":
            options.strict_identity = True
            index += 1
            continue
        if argument == "--routing-no-ask-support":
            options.ask_support = False
            index += 1
            continue
        matched = False
        for flag, field, choices in (
            ("--routing-expect", "expected", {"answer", "change", "no-change", "transport"}),
            ("--routing-workspace", "workspace", {"shared", "isolated", "auto"}),
            ("--routing-task-mode", "task_mode", {"read", "write"}),
            ("--routing-base", "base", None),
            ("--routing-adopt", "adopt", None),
            ("--routing-max-asks", "max_asks", None),
            ("--routing-policy", "policy_file", None),
        ):
            if argument == flag:
                if index + 1 >= len(argv):
                    raise UsageError(f"{flag} requires a value")
                value = argv[index + 1]
                index += 2
                matched = True
            elif argument.startswith(flag + "="):
                value = argument.split("=", 1)[1]
                index += 1
                matched = True
            else:
                continue
            if field == "max_asks":
                setattr(options, field, parse_max_asks(value, source=flag))
                break
            if flag == "--routing-base" and value.startswith("-"):
                raise UsageError(
                    f"--routing-base must be a commit or ref, not an option (got {value!r})"
                )
            if not value or (choices is not None and value not in choices):
                if choices is not None:
                    expected = "|".join(sorted(choices))
                elif field == "policy_file":
                    expected = "FILE"
                else:
                    expected = "COMMIT"
                raise UsageError(f"{flag} expects {expected}")
            setattr(options, field, value)
            break
        if matched:
            continue
        if argument.startswith("--routing-"):
            raise UsageError(f"unknown routing option: {argument}")
        else:
            forwarded.append(argument)
        index += 1
    try:
        options.workspace = resolve_workspace(
            WorkspaceRequest(options.workspace, options.task_mode, options.adopt)
        )
    except UsageConfigurationError as exc:
        raise UsageError(str(exc)) from exc
    return forwarded, options


def resolve_ask_support(routing: RoutingOptions, env: Mapping[str, str]) -> bool:
    """Resolve explicit ask-support choices before consulting the session listener."""
    if routing.ask_support is not None:
        return routing.ask_support
    ask_support_env = env.get("PITWALL_AGENTS_ASK_SUPPORT")
    if ask_support_env == "1":
        return True
    if ask_support_env == "0":
        return False
    return listener_active(env, env.get(ORCHESTRATOR_SESSION_ENV))


class Lifecycle:
    # Why dispatch rewrote a zero exit to 77; set before the terminal transition and
    # recorded in run.json (never in result.json, whose field set is fixed).
    soft_denial_reason: str | None = None
    # The running harness's process group and start identity, so the run store can end a
    # harness whose supervisor was killed (run_store.finalize_abandoned). Per attempt.
    harness_process: dict[str, Any] | None = None

    def __init__(
        self,
        store: RunStore,
        harness: str,
        model: str,
        emitter: EventEmitter,
        context: DispatchContext | None = None,
        created_data: dict[str, Any] | None = None,
    ) -> None:
        self.store = store
        self.harness = harness
        self.model = model
        self.context = context or DispatchContext(store.dispatch_id, None, None, 1, None)
        self.created_at = utc_now()
        self.state = "created"
        self.transitions = [{"state": "created", "timestamp": self.created_at}]
        self.supervisor = _supervisor_record()
        self._write()
        emitter.emit("dispatch.created", created_data or {})

    @classmethod
    def resume(
        cls,
        store: RunStore,
        harness: str,
        model: str,
        emitter: EventEmitter,
        context: DispatchContext,
    ) -> Lifecycle:
        """Continue a paused run instead of resetting its lifecycle.

        The stored ``createdAt`` and transition history survive; the new
        attempt is recorded in ``run.json`` and the state moves
        ``paused -> preflighting``. Anything but a paused run is a caller bug.
        """

        # A project stop publishes project-stop.json under this same lock, so a crash can
        # never leave a durable stop with resume still allowed. Leaving "paused" happens under
        # it too: a stop that read "paused" after this point would never steer this attempt.
        with locked(store.path / "stop-resume-admission"):
            if (store.path / "project-stop.json").exists():
                raise RuntimeError("project stop was admitted; this dispatch cannot resume")
            self = cls.__new__(cls)
            self.store = store
            self.harness = harness
            self.model = model
            self.context = context
            try:
                previous = json.loads(store.artifact("run.json").read_text(encoding="utf-8"))
                self.created_at = str(previous.get("createdAt") or utc_now())
                transitions = previous.get("transitions")
                self.transitions = (
                    list(transitions)
                    if isinstance(transitions, list) and transitions
                    else [{"state": "created", "timestamp": self.created_at}]
                )
                self.state = str(previous.get("state") or "paused")
            except OSError, json.JSONDecodeError, TypeError, ValueError:
                self.created_at = utc_now()
                self.state = "created"
                self.transitions = [{"state": "created", "timestamp": self.created_at}]
            if self.state != "paused":
                raise RuntimeError(f"cannot resume a run in state {self.state!r}")
            self.supervisor = _supervisor_record()
            self.transition("preflighting")
        emitter.emit("dispatch.resumed", {"attempt": context.attempt})
        return self

    def transition(self, state: str) -> None:
        if state not in TRANSITIONS.get(self.state, set()):
            raise RuntimeError(f"invalid dispatch transition {self.state} -> {state}")
        if self.state in TERMINAL_STATES:
            raise RuntimeError(f"terminal dispatch cannot transition from {self.state}")
        self.state = state
        self.transitions.append({"state": state, "timestamp": utc_now()})
        self._write()

    def _write(self) -> None:
        document: dict[str, Any] = {
            "schemaVersion": 1,
            "dispatchId": self.store.dispatch_id,
            "workflowId": self.context.workflow_id,
            "taskId": self.context.task_id,
            "attempt": self.context.attempt,
            "provider": self.harness,
            "model": self.model,
            "state": self.state,
            "createdAt": self.created_at,
            "transitions": self.transitions,
            # Lets another process tell a live run from one whose supervisor was
            # killed (run_store.abandoned_reason). A resumed attempt records its own.
            "supervisor": self.supervisor,
        }
        if self.soft_denial_reason is not None:
            document["softDenialReason"] = self.soft_denial_reason
        if self.harness_process is not None:
            document["harnessProcess"] = self.harness_process
        self.store.write_json("run.json", document)

    def record_harness(self, pid: int) -> None:
        """Record the harness started with *pid* (its own process-group leader) in run.json."""
        self.harness_process = {"pgid": pid, "pidStartIdentity": process_identity(pid)}
        self._write()


def _missing_binary_hint(harness_id: str) -> str:
    return (
        f"{harness_id}-shim: install it with `pitwall agents setup harnesses` (select {harness_id}), "
        "then check the setup with `pitwall agents doctor`"
    )


def _write_cleanup_receipt(store: RunStore, lifecycle: Lifecycle, result: ProcessResult) -> None:
    """Publish supervisor-owned group evidence before terminal state is visible."""
    if result.cleanup is not None:
        store.write_json(
            "cleanup.json",
            {
                "schemaVersion": 1,
                "dispatch_id": store.dispatch_id,
                "attempt": lifecycle.context.attempt,
                "harness": lifecycle.harness_process,
                "supervisor": lifecycle.supervisor,
                **result.cleanup,
            },
        )


def _supervisor_record() -> dict[str, Any]:
    """This process's pid and start identity, computed once per lifecycle (it may spawn ``ps``)."""
    return {"pid": os.getpid(), "pidStartIdentity": process_identity(os.getpid())}


def _base_result(
    store: RunStore,
    lifecycle: Lifecycle,
    request: ParsedRequest,
    *,
    status: str,
    outcome: str,
    exit_code: int,
    started_at: str | None,
    wall_ms: int,
    signal_number: int | None,
    arguments: list[str] | None = None,
    workspace: dict[str, Any] | None = None,
    route: ResolvedProfile | None = None,
    caller: Caller | None = None,
    usage: TokenUsage | None = None,
    usage_error: str | None = None,
    failure: dict[str, Any] | None = None,
    group: dict[str, Any] | None = None,
) -> dict[str, Any]:
    finished_at = utc_now()
    stdout_path = store.artifact("stdout.log")
    stderr_path = store.artifact("stderr.log")

    def digest(path: Path) -> dict[str, Any]:
        hasher = hashlib.sha256()
        byte_count = 0
        if path.is_file():
            with path.open("rb") as handle:
                while True:
                    chunk = handle.read(1024 * 1024)
                    if not chunk:
                        break
                    byte_count += len(chunk)
                    hasher.update(chunk)
        return {"bytes": byte_count, "sha256": hasher.hexdigest()}

    result = {
        "schemaVersion": 1,
        "dispatchId": store.dispatch_id,
        "workflowId": lifecycle.context.workflow_id,
        "taskId": lifecycle.context.task_id,
        "provider": lifecycle.harness,
        "model": request.model,
        "requestedModel": request.model,
        "effort": lifecycle.context.effort,
        "arguments": arguments or [],
        "providerVersion": None,
        "status": status,
        "outcome": outcome,
        "createdAt": lifecycle.created_at,
        "startedAt": started_at,
        "finishedAt": finished_at,
        "wallMs": wall_ms,
        "exitCode": exit_code,
        "signal": signal_number,
        "timeout": {"seconds": None, "expired": status == "timed_out"},
        "sentinel": {"emitted": True, "exit": exit_code},
        "workspace": workspace
        or {"mode": "shared", "path": str(Path.cwd()), "baseSha": None, "finalSha": None},
        "output": {"stdout": digest(stdout_path), "stderr": digest(stderr_path)},
        "artifacts": store.artifact_summary(),
        "integration": {"status": "not_applied", "appliedAt": None, "target": None},
        "usage": usage.to_public_dict() if usage is not None else None,
    }
    if usage_error is not None:
        result["usageError"] = usage_error
    if route is not None:
        result["route"] = route.to_public_dict()
    if caller is not None:
        result["caller"] = caller.to_public_dict()
    if failure is not None:
        result["failure"] = failure
    if group is not None:
        result["group"] = group
    return result


def _finish_early(
    *,
    store: RunStore,
    lifecycle: Lifecycle,
    emitter: EventEmitter,
    request: ParsedRequest,
    state: str,
    event: str,
    exit_code: int,
    outcome: str,
    leading_newline: bool,
    started_at: str | None = None,
    arguments: list[str] | None = None,
    workspace: dict[str, Any] | None = None,
    receipt: dict[str, Any] | None = None,
    route: ResolvedProfile | None = None,
    caller: Caller | None = None,
    failure: dict[str, Any] | None = None,
    group: dict[str, Any] | None = None,
) -> int:
    try:
        lifecycle.transition(state)
        result = _base_result(
            store,
            lifecycle,
            request,
            status=state,
            outcome=outcome,
            exit_code=exit_code,
            started_at=started_at,
            wall_ms=0,
            signal_number=None,
            arguments=arguments,
            workspace=workspace,
            route=route,
            caller=caller,
            failure=failure,
            group=group,
        )
        validate_result(result)
        store.write_json("result.json", result)
        unacked = SteerWatcher(store, emitter, threading.Event()).report_unacked_at_exit()
        data: dict[str, Any] = {"exitCode": exit_code, "outcome": outcome}
        if unacked:
            data["unackedSteerIds"] = unacked
        emitter.emit(event, data)
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        print(f"{lifecycle.harness}-shim: cannot finalize run metadata: {exc}", file=sys.stderr)
    finally:
        _emit_sentinel(exit_code, leading_newline=leading_newline, receipt=receipt)
    return exit_code


def _rest_member(rest: rests.Rest) -> dict[str, Any]:
    return {
        "subject": rest.subject,
        "until": rest.until.isoformat(),
        "rung": rest.rung,
        "untilSource": rest.until_source,
    }


def _rest_failure(rest: rests.Rest) -> dict[str, Any]:
    """The ``failure`` member for a dispatch an active rest refused."""
    return {
        "kind": rest.kind,
        "source": "rest",
        "resetsAt": rest.until.isoformat(),
        "evidence": rest.evidence,
        "failoverSafe": True,
        "rest": _rest_member(rest),
    }


def _policy_failure(code: str, reason: str) -> dict[str, Any]:
    """The ``failure`` member for a dispatch refused by the task policy gate."""
    return {
        "kind": "restricted",
        "source": "output",
        "resetsAt": None,
        "evidence": f"{code}: {reason}" if reason else code,
        "failoverSafe": False,
        "rest": None,
    }


def _finish_paused(
    *,
    env: dict[str, str],
    store: RunStore,
    lifecycle: Lifecycle,
    emitter: EventEmitter,
    harness_id: str,
    request: ParsedRequest,
    process_result: ProcessResult,
    wall_seconds: int,
    routing_workspace: str,
    profile: str | None,
    route_spec: str | None,
    route_revived: bool,
    receipts: bool,
    worktree_metadata: Any | None,
    workspace_result: dict[str, Any],
    reason: str = "question",
) -> int:
    """Finalize a tier-4 pause: exit 75 with an ask from this attempt, answered or not.

    A paused dispatch is not a failure and emits no result document (the
    result schema has no ``paused`` status in v1); the resumed run's final
    result covers the whole dispatch. The completion contract holds via the
    ``SHIM-DONE exit=75`` sentinel plus this recorded ``paused``
    classification.
    """
    pending_asks = store.mailbox().pending_asks()
    pending_ids = [ask["ask_id"] for ask in pending_asks]
    pause_record = None
    try:
        pause_record = _ledger_record(
            env,
            dispatch_id=store.dispatch_id,
            harness=harness_id,
            model=request.model,
            event="paused",
            exit_code=process_result.exit_code,
            wall_seconds=wall_seconds,
            outcome="paused",
            workspace=routing_workspace,
            profile=profile,
            route=route_spec,
            revived=route_revived,
            ask_ids=pending_ids,
        )
        _write_cleanup_receipt(store, lifecycle, process_result)
        lifecycle.transition("paused")
        if (config := load_channel_config(store.path)) is not None:
            write_channel_config(
                store, replace(config, wall_seconds_prior=config.wall_seconds_prior + wall_seconds)
            )
        if worktree_metadata is not None:
            try:
                changes = capture_changes(env, store.dispatch_id, metadata=worktree_metadata)
                workspace_result["finalSha"] = changes.finalSha
            except WorkspaceError as exc:
                print(f"{harness_id}-shim: cannot capture isolated changes: {exc}", file=sys.stderr)
        store.write_json(
            "pause.json",
            {
                "schemaVersion": 1,
                "dispatchId": store.dispatch_id,
                "state": "paused",
                "exitCode": process_result.exit_code,
                "pendingAskIds": pending_ids,
                "reason": reason,
                "workspace": workspace_result,
            },
        )
        config = load_channel_config(store.path)
        for ask in pending_asks:
            emitter.emit("ask.created", ask_event_data(ask, config, config.tier if config else "4"))
        emitter.emit_dispatch_paused(
            {"askIds": pending_ids, "exitCode": process_result.exit_code, "reason": reason}
        )
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        print(f"{harness_id}-shim: cannot finalize paused run metadata: {exc}", file=sys.stderr)
    finally:
        _emit_sentinel(
            process_result.exit_code,
            leading_newline=True,
            receipt=pause_record if receipts else None,
        )
    return process_result.exit_code


def tier4_prompt_suffix(
    mailbox_dir: Path, dispatch_id: str, *, max_asks: int, deadline_cap_s: int = MAX_DEADLINE_S
) -> str:
    """Tier-4 ask instructions appended to dispatches opted into ask support."""
    template = """
---

# Orchestrator channel (tier-4 ask contract)

Do not guess when a blocking decision is dangerous or irreversible. Instead,
ask the orchestrator and pause:

1. Write ONE file `mailbox/asks/NNNN.json` under `__MAILBOX_DIR__` (`NNNN` is the
   next zero-padded number; at most one open ask at a time, at most __MAX_ASKS__
   asks for this run). Shape:
   ```json
   {"version": 1, "dispatch_id": "__DISPATCH_ID__", "ask_id": "0001",
     "blocked_on": "choice | naming | file-selection | schema | destructive | spend",
     "question": "one precise question",
     "context": {"files_touched": ["path/…"], "options": [{"id": "a", "text": "…"}]},
     "default": "b", "deadline_s": 600, "severity": "normal | blocking"}
   ```
   Rules: `options` holds at most 8 `{id, text}` entries and carries file
   paths or option ids only, never diffs. `default` is mandatory (it may be
   `"abort"`) and must name one of the options. `deadline_s` is at most __DEADLINE_CAP__;
   if the deadline passes, your stated default is applied by the orchestrator
   when the run is resumed. The run stays paused until then.
2. Exit 75 immediately without further tool calls. The run pauses; you are
   resumed later with the answer appended to this prompt.
3. Before destructive actions, check `__MAILBOX_DIR__/steer/` for orchestrator
   notes left while you ran.
"""
    return (
        template.replace("__MAILBOX_DIR__", str(mailbox_dir))
        .replace("__MAX_ASKS__", str(max_asks))
        .replace("__DEADLINE_CAP__", str(deadline_cap_s))
        .replace("__DISPATCH_ID__", dispatch_id)
    )


def tier1_prompt_block(*, max_asks: int) -> str:
    """Tier-1 instructions for harnesses with the pitwall-channel MCP server registered."""
    return f"""
---

# Orchestrator channel (tier-1 ask tool)

When a blocking decision is dangerous or irreversible, call the MCP tool
`ask_orchestrator` (server `pitwall-channel`) instead of guessing. Pass one precise
`question`, its `blocked_on` class, 2-8 `options` as {{id, text}}, a real `default`
with a `default_rationale`, and `files_touched` (paths only, never diffs). The call
blocks until the orchestrator answers or the deadline passes, then returns the
answer or your default. If the call fails with a timeout, call it again with the
same question: it resumes waiting on the same open ask. One open ask at a time, at
most {max_asks} asks for this run. Never ask anything the worktree can answer.

At natural boundaries (before a risky tool call, after each milestone) call
`read_steering` and acknowledge each directive with `ack_steer`. A `stop` directive
means: wrap up, report what you completed, and exit normally.

If `ask_orchestrator` is not available in this session, use the file contract below.
"""


def build_resume_prompt(
    original: bytes,
    resolved: list[tuple[dict[str, Any], dict[str, Any]]],
    attempt: int,
    steers: Sequence[Mapping[str, Any]] = (),
) -> bytes:
    """Rebuild a paused run's prompt: original plus answered Q&A in ask order."""
    lines = [
        "---",
        "",
        f"# Clarifications (resume attempt {attempt})",
        "",
        "The orchestrator answered your blocking questions. Continue the original",
        "task from the retained worktree state; do not redo completed work.",
        "",
    ]
    for ask, answer in resolved:
        options = ask.get("context", {}).get("options", [])
        option_lines = "\n".join(f"- {o.get('id')}: {o.get('text')}" for o in options)
        lines.append(f"## Q (ask {ask['ask_id']}, blocked_on={ask['blocked_on']})")
        lines.append(str(ask["question"]))
        if option_lines:
            lines.append("Options:")
            lines.append(option_lines)
        lines.append(f"Your default was: {ask['default']}")
        lines.append(f"## A (by {answer['answered_by']} at {answer['answered_at']})")
        lines.append(f"Choice: {answer['choice']}")
        if answer["choice"] == "abort":
            lines.append(
                "The orchestrator chose to abort: stop now, report what you completed, and exit 0."
            )
        if answer.get("note"):
            lines.append(f"Note: {answer['note']}")
        lines.append("")
    if steers:
        lines.append("# Orchestrator steering (delivered on resume)")
        lines.append("")
        for steer in steers:
            lines.append(f"- [{steer['kind']} {steer['steer_id']}] {steer['message']}")
        lines.append("")
        lines.append("Apply these directives before continuing.")
        lines.append("")
    appendix = "\n".join(lines).encode("utf-8", errors="replace")
    return original.rstrip(b"\n") + b"\n\n" + appendix


def dispatch_legacy(
    harness_id: str,
    argv: list[str],
    *,
    environ: Mapping[str, str] | None = None,
    route: ResolvedProfile | None = None,
    clock: timing.PhaseClock | None = None,
    wall_started_at: datetime | None = None,
) -> int:
    """Supervisor entry point: SIGTERM/SIGHUP request a graceful abort instead of killing the supervisor."""
    phase_clock = _ensure_clock(clock)
    entry_wall = wall_started_at if wall_started_at is not None else _wall_now()
    abort = threading.Event()
    abort_reasons: list[str] = []

    def request_abort(signum: int, _frame: object) -> None:
        if not abort.is_set():
            abort_reasons.append(f"signal {signal.Signals(signum).name}")
        abort.set()

    previous: dict[Any, Any] = {}
    if threading.current_thread() is threading.main_thread():
        for signum in (signal.SIGTERM, signal.SIGHUP):
            previous[signum] = signal.signal(signum, request_abort)
    try:
        return _dispatch_legacy(
            harness_id,
            argv,
            environ=environ,
            route=route,
            abort=abort,
            abort_reasons=abort_reasons,
            clock=phase_clock,
            wall_started_at=entry_wall,
        )
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)


_OUTPUT_TAIL_BYTES = 65536


def _read_tail(path: Path, limit: int) -> bytes:
    """Return at most the last *limit* bytes of *path*, or b'' when *path* is missing."""
    if limit <= 0:
        return b""
    try:
        with path.open("rb") as handle:
            size = handle.seek(0, os.SEEK_END)
            handle.seek(max(0, size - limit), os.SEEK_SET)
            return handle.read(limit)
    except FileNotFoundError:
        return b""


def _stdout_is_blank(stdout_bytes: int, stdout_tail: bytes) -> bool:
    """True when the child wrote nothing, or only whitespace, to stdout.

    ``stdout_tail`` is the last ``_OUTPUT_TAIL_BYTES`` of the stdout artifact; a larger
    stdout is never blank, and an unreadable artifact never counts as blank.
    """
    if stdout_bytes == 0:
        return True
    return (
        stdout_bytes <= _OUTPUT_TAIL_BYTES
        and len(stdout_tail) == stdout_bytes
        and not stdout_tail.strip()
    )


def _dispatch_legacy(
    harness_id: str,
    argv: list[str],
    *,
    environ: Mapping[str, str] | None = None,
    route: ResolvedProfile | None = None,
    abort: Any,
    abort_reasons: list[str],
    clock: timing.PhaseClock | None = None,
    wall_started_at: datetime | None = None,
) -> int:
    phase_clock = _ensure_clock(clock)
    entry_wall = wall_started_at if wall_started_at is not None else _wall_now()
    run = _LegacyDispatch(
        harness_id,
        argv,
        environ,
        route,
        abort,
        abort_reasons,
        clock=phase_clock,
        wall_started_at=entry_wall,
    )
    try:
        run._begin_phase("resolution")
        for step in (
            run.parse_request,
            run.open_run,
            run.check_rest,
            run.check_policy,
            run.record_decision,
            run.check_binary,
            run.load_prompt,
            run.deliver_prompt,
        ):
            exit_code = step()
            if exit_code is not None:
                run._end_active_phase()
                return exit_code
        run._end_phase("resolution")
        run._begin_phase("workspace")
        exit_code = run.prepare_workspace()
        run._end_active_phase()
        if exit_code is not None:
            return exit_code
        run.launch_child()
        with run.clock.measure("postprocess"):
            run.render_output()
            run.apply_soft_denial()
            run.check_response()
        return run.finish()
    finally:
        if not run._policy_finalized and not run._child_started and not run.resume_mode:
            run._release_policy_before_spawn()


class _LegacyDispatch:
    """One harness dispatch, run as named steps over shared state.

    Each ``step`` method returns an exit code when the dispatch ended early and
    ``None`` when the next step should run.
    """

    # Class-level defaults keep _LegacyDispatch.__new__ test stubs valid.
    _rendered_raw: bytes | None = None
    _rendered_answer: bytes | None = None
    _output_write_error: str | None = None
    group_id: str | None = None
    _decision_now: datetime | None = None
    _decision_policy: policy.Policy | None = None
    _decision_scope_state: dict[str, Any] | None = None
    _policy_paused_prior: bool = False
    usage: TokenUsage | None = None

    def __init__(
        self,
        harness_id: str,
        argv: list[str],
        environ: Mapping[str, str] | None,
        route: ResolvedProfile | None,
        abort: Any,
        abort_reasons: list[str],
        *,
        clock: timing.PhaseClock | None = None,
        wall_started_at: datetime | None = None,
    ) -> None:
        self.harness_id = harness_id
        self.argv = argv
        self.route = route
        self.abort = abort
        self.abort_reasons = abort_reasons
        self.env = dict(os.environ if environ is None else environ)
        self.clock = _ensure_clock(clock)
        self.wall_started_at = wall_started_at if wall_started_at is not None else _wall_now()
        self._active_phase: str | None = None
        self._prior_timing: dict[str, Any] | None = None
        # Internal resume handoff (set by resume_legacy only): re-enter a paused
        # run with the same dispatch id and attempt+1. Popped here so child
        # harnesses never inherit it.
        self.resume_mode = self.env.pop("PITWALL_AGENTS_RESUME", "0") == "1"
        self.queue_task_id = self.env.get("PITWALL_AGENTS_QUEUE_TASK_ID") or None
        if not self.resume_mode and self.clock.ms("queueWait") is None:
            queued_at = _parse_iso_utc(self.env.get("PITWALL_AGENTS_QUEUED_AT"))
            if queued_at is not None:
                self.clock.add("queueWait", _elapsed_wall_ms(queued_at, self.wall_started_at))
        # Route-group attempt record (set by route-shim for a group member). Popped
        # here like the resume handoff so the harness environment never carries it;
        # the run record and the dispatch.created event report it instead.
        self.group = _group_context(self.env.pop("PITWALL_AGENTS_GROUP_CONTEXT", None), harness_id)
        self.group_id = self.env.pop("PITWALL_AGENTS_GROUP_ID", None) or None
        self.route_spec = route.spec if route is not None else None
        self.route_revived = route.revived if route is not None else False
        self.adapter = get_adapter(harness_id)
        self.home = Path(self.env.get("HOME", "~")).expanduser()
        self.receipts = _receipts_enabled(self.env)
        self.ledger_started = False
        self.ledger_started_monotonic = time.monotonic()
        self.worktree_metadata: Any = None
        self.replay_snapshot: str | None = None
        self.workspace_result: dict[str, Any] = {}
        self._terminal_record: dict[str, Any] | None = None
        # The subject this dispatch's account rests on, computed once by check_rest.
        self.rest_subject: str | None = None
        # The isolated worktree's changeset, captured at the terminal step.
        self.changeset: Changeset | None = None
        # Why apply_soft_denial rewrote a zero exit to 77; None when it did not.
        self.soft_denial_reason: str | None = None
        # JSON-mode raw and parsed answer cached between render_output and check_response.
        self._rendered_raw: bytes | None = None
        self._rendered_answer: bytes | None = None
        self._output_write_error: str | None = None
        # Task policy enforcement state (R18); stays None when no policy applies.
        self.policy_doc: policy.Policy | None = None
        self.policy_scope: policy.PolicyScope | None = None
        self.policy_file_path: Path | None = None
        self.policy_reservation_id: str | None = None
        self.policy_facts: policy.RouteFacts | None = None
        self._decision_now = None
        self._decision_policy = None
        self._decision_scope_state = None
        self._child_started = False
        self._policy_finalized = False
        self._policy_paused_prior = False

    def _begin_phase(self, phase: str) -> None:
        self.clock.begin(phase)
        self._active_phase = phase

    def _end_phase(self, phase: str) -> None:
        if self._active_phase == phase:
            self.clock.end(phase)
            self._active_phase = None

    def _end_active_phase(self) -> None:
        if self._active_phase is not None:
            phase = self._active_phase
            self._active_phase = None
            self.clock.end(phase)

    def _prior_end_to_end_ms(self) -> int:
        if self._prior_timing is None:
            return 0
        prior = self._prior_timing.get("endToEndMs")
        return prior if type(prior) is int and prior >= 0 else 0

    def _elapsed_end_to_end_ms(self) -> int:
        return self._prior_end_to_end_ms() + self.clock.elapsed_ms()

    def _timing_correlation(self, prior: Mapping[str, Any] | None) -> dict[str, Any]:
        group_name = self.group["name"] if self.group is not None else None
        attempt: int | None = (
            self.group["position"] if self.group is not None else self.context.attempt
        )
        queue_task_id = self.queue_task_id
        parent_dispatch_id = self.caller.parent_dispatch_id if self.caller is not None else None
        workflow_id = self.context.workflow_id
        task_id = self.context.task_id
        if prior is not None:
            workflow_id = workflow_id if workflow_id is not None else prior.get("workflowId")
            task_id = task_id if task_id is not None else prior.get("taskId")
            group_name = group_name if group_name is not None else prior.get("group")
            queue_task_id = queue_task_id if queue_task_id is not None else prior.get("queueTaskId")
            parent_dispatch_id = (
                parent_dispatch_id
                if parent_dispatch_id is not None
                else prior.get("parentDispatchId")
            )
        return {
            "workflowId": workflow_id,
            "taskId": task_id,
            "group": group_name,
            "attempt": attempt,
            "queueTaskId": queue_task_id,
            "parentDispatchId": parent_dispatch_id,
        }

    def _write_timing_record(self) -> None:
        try:
            self._end_active_phase()
            this_end_to_end_ms = self.clock.elapsed_ms()
            wall_finished_at = _wall_now()
            prior = self._prior_timing
            if prior is None and self.resume_mode:
                prior, _reason = timing.read_timing(self.store.path)
            wall_started_at = self.wall_started_at
            end_to_end_ms = this_end_to_end_ms
            record_clock = self.clock

            current_resources = self.clock.attempt_resources()
            merged_resources: dict[str, int | None] = dict(current_resources)

            if prior is not None:
                prior_started = _parse_iso_utc(prior.get("wallStartedAt"))
                if prior_started is not None:
                    wall_started_at = min(prior_started, self.wall_started_at)
                prior_finished = _parse_iso_utc(prior.get("wallFinishedAt"))
                gap_ms = (
                    _elapsed_wall_ms(prior_finished, self.wall_started_at)
                    if prior_finished is not None
                    else 0
                )
                prior_phases = prior.get("phasesMs") or {}
                merged_clock = timing.PhaseClock()
                for phase in timing.PHASES:
                    prior_val = prior_phases.get(phase)
                    curr_val = self.clock.ms(phase)
                    if phase == "channelWait":
                        total = (
                            (prior_val if type(prior_val) is int and prior_val >= 0 else 0)
                            + (curr_val if curr_val is not None else 0)
                            + gap_ms
                        )
                        merged_clock.add(phase, total)
                    else:
                        summed = _sum_optional_int(prior_val, curr_val)
                        if summed is not None:
                            merged_clock.add(phase, summed)
                record_clock = merged_clock
                prior_e2e = prior.get("endToEndMs")
                # The pause between attempt 1's dispatch entry and this attempt's
                # terminal persistence is part of endToEndMs (R16), same as channelWait.
                end_to_end_ms = (
                    (prior_e2e if type(prior_e2e) is int and prior_e2e >= 0 else 0)
                    + gap_ms
                    + this_end_to_end_ms
                )

                prior_resources = prior.get("resources") or {}
                for field in (
                    "cpuUserMs",
                    "cpuSystemMs",
                    "childCpuUserMs",
                    "childCpuSystemMs",
                ):
                    merged_resources[field] = _sum_optional_int(
                        prior_resources.get(field), current_resources.get(field)
                    )
                for field in ("peakRssKiB", "childPeakRssKiB"):
                    merged_resources[field] = _max_optional_int(
                        prior_resources.get(field), current_resources.get(field)
                    )

            if wall_finished_at < wall_started_at:
                wall_finished_at = wall_started_at

            run_dir_bytes, artifact_bytes = timing.artifact_sizes(self.store.path)
            record = timing.build_record(
                clock=record_clock,
                dispatch_id=self.dispatch_id,
                wall_started_at=wall_started_at,
                wall_finished_at=wall_finished_at,
                end_to_end_ms=end_to_end_ms,
                correlation=self._timing_correlation(prior),
                resources=merged_resources,
                run_dir_bytes=run_dir_bytes,
                artifact_bytes=artifact_bytes,
            )
            timing.write_timing(self.store.path, record)
        except (
            Exception
        ) as exc:  # reason: timing failure must never affect dispatch outcome or outputs
            with contextlib.suppress(Exception):
                self.emitter.emit("timing.error", {"errorType": type(exc).__name__})

    # ---- steps ------------------------------------------------------------

    def parse_request(self) -> int | None:
        env = self.env
        try:
            self.context = _dispatch_context(env)
            forwarded, self.routing = _strip_routing_args(self.argv)
            if self.routing.max_asks is None and env.get("PITWALL_AGENTS_MAX_ASKS"):
                self.routing.max_asks = parse_max_asks(
                    env["PITWALL_AGENTS_MAX_ASKS"], source="PITWALL_AGENTS_MAX_ASKS"
                )
            if forwarded[:1] in (["-h"], ["--help"]):
                print(self.adapter.usage())
                _emit_sentinel(0, leading_newline=False)
                return 0
            if self.routing.policy_file is not None:
                from . import policy

                try:
                    self.policy_doc = policy.load_policy(self.routing.policy_file)
                except policy.PolicyError as exc:
                    raise UsageError(f"{self.harness_id}-shim: {exc}") from exc
            self.request = self.adapter.parse(forwarded, env, self.home)
            for label, value, hint in (
                (
                    "prompt source",
                    self.request.source,
                    "pass the prompt file (or - for stdin) where the usage below shows "
                    "<prompt-source>, and a file whose name begins with - as ./-name",
                ),
                (
                    "model",
                    self.request.model,
                    "pass the model where the usage below shows it",
                ),
            ):
                if value != "-" and value.startswith("-"):
                    raise UsageError(
                        f"{self.harness_id}-shim: {value!r} is a flag, not a {label}; {hint}\n"
                        f"{self.adapter.usage()}"
                    )
            if self.context.effort is None:
                self.context = replace(self.context, effort=self.request.adapter_data.get("effort"))
            self.timeout_seconds = _timeout_from_env(env, self.harness_id)
        except UsageError as exc:
            print(str(exc), file=sys.stderr)
            _emit_sentinel(64, leading_newline=False)
            return 64
        return None

    def open_run(self) -> int | None:
        env, harness_id = self.env, self.harness_id
        self.dispatch_id = self.context.dispatch_id
        self.caller = resolve_caller(self.env, start_pid=os.getppid())
        existing = RunStore(state_root(env), self.dispatch_id).path
        if existing.exists() and not self.resume_mode:
            print(
                f"{harness_id}-shim: dispatch ID already exists: {self.dispatch_id}",
                file=sys.stderr,
            )
            _emit_sentinel(64, leading_newline=False)
            return 64
        try:
            self.store = RunStore.create(env, self.dispatch_id)
            if self.resume_mode:
                self.store.rotate_attempt_logs(self.context.attempt - 1)
            self.store.touch_artifact("stdout.log")
            self.store.touch_artifact("stderr.log")
        except OSError as exc:
            print(
                f"{harness_id}-shim: cannot write run state ({exc.strerror or exc}: "
                f"{exc.filename or 'run directory'}); set XDG_STATE_HOME or HOME to a "
                "writable directory",
                file=sys.stderr,
            )
            _emit_sentinel(73, leading_newline=False)
            return 73
        self.emitter = EventEmitter(
            self.store,
            harness=harness_id,
            model=self.request.model,
            workflow_id=self.context.workflow_id,
            task_id=self.context.task_id,
            callback=HookRunner(env),
        )
        try:
            self.lifecycle = (
                Lifecycle.resume(
                    self.store, harness_id, self.request.model, self.emitter, self.context
                )
                if self.resume_mode
                else Lifecycle(
                    self.store,
                    harness_id,
                    self.request.model,
                    self.emitter,
                    self.context,
                    created_data=self._created_data(),
                )
            )
        except RuntimeError as exc:
            print(f"{harness_id}-shim: {exc}", file=sys.stderr)
            _emit_sentinel(1, leading_newline=False)
            return 1
        if not self.resume_mode:
            self.lifecycle.transition("preflighting")  # a resumed lifecycle is already there
        else:
            try:
                self._prior_timing, _reason = timing.read_timing(self.store.path)
            except Exception:  # reason: unreadable prior timing must never block a resumed dispatch
                self._prior_timing = None
        self.emitter.emit("dispatch.preflight_started")
        return None

    def _created_data(self) -> dict[str, Any] | None:
        data: dict[str, Any] = {}
        if self.route is not None:
            data["route"] = self.route.to_public_dict()
        if self.group is not None:
            data["group"] = self.group
        return data or None

    def _ledger(self, event: str, **fields: Any) -> dict[str, Any]:
        return _ledger_record(
            self.env,
            dispatch_id=self.dispatch_id,
            harness=self.harness_id,
            model=self.request.model,
            event=event,
            workspace=self.routing.workspace,
            route=self.route_spec,
            revived=self.route_revived,
            caller=self.caller,
            **fields,
        )

    def _finish_early(self, **fields: Any) -> int:
        # An early failure after deliver_prompt (e.g. workspace preparation) is terminal.
        if not self.routing.retain_prompt:
            self.store.remove_delivery_prompt()
        return _finish_early(
            store=self.store,
            lifecycle=self.lifecycle,
            emitter=self.emitter,
            request=self.request,
            leading_newline=False,
            route=self.route,
            caller=self.caller,
            group=self.group,
            **fields,
        )

    def check_rest(self) -> int | None:
        env = self.env
        subject = rests.subject_for(
            harness=self.harness_id,
            model=self.request.model,
            endpoint=rests.endpoint_name(self.route) if self.route is not None else None,
            env=env,
            home=self.home,
        )
        self.rest_subject = subject
        gate_now = datetime.now(UTC)
        rest = rests.active_rest(env, subject, now=gate_now)
        if rest is None:
            return None
        self._decision_now = gate_now
        self._write_decision_record(refusal=("rest", rest.evidence or rest.kind))
        print(
            f"{self.harness_id}-shim: resting: {subject} ran out ({rest.kind}) "
            f"and rests until {rest.until.isoformat()}; source: {rest.until_source}. "
            f"To dispatch anyway, delete {rests.rest_path(env, subject)}.",
            file=sys.stderr,
        )
        self._end_active_phase()
        self.clock.begin("persistence")
        code = self._finish_early(
            state="preflight_failed",
            event="dispatch.preflight_failed",
            exit_code=rests.REST_EXIT,
            outcome="error",
            workspace={
                "mode": self.routing.workspace,
                "path": str(Path.cwd()),
                "baseSha": None,
                "finalSha": None,
            },
            failure=_rest_failure(rest),
        )
        self.clock.end("persistence")
        self._write_timing_record()
        return code

    def _redaction_context(self) -> Any:
        from . import profiles, route_explain
        from .errors import ProfileConfigError
        from .registry import RegistryError, load_registry

        reg: dict[str, Any] = {"harnesses": {}}
        config = profiles.empty_profiles()
        try:
            reg = load_registry()
            config = profiles.load_profiles(self.env, registry=reg)
        except OSError, ProfileConfigError, profiles.ProfilesError, RegistryError:
            pass
        if self.route is not None:
            entry = self.route.entry
            if (
                self.route.name not in config.get("models", {})
                and isinstance(entry, Mapping)
                and "model" in entry
                and (
                    set(entry) - {"model", "args", "env"}
                    or entry.get("args")
                    or entry.get("env")
                    or profiles._known_registry_model(reg, self.route.name) is None
                )
            ):
                config["models"][self.route.name] = dict(entry)
        norm_cfg = route_explain._normalize_config(config, reg)
        return route_explain._collect_redaction_context(norm_cfg, self.env)

    def _redact_policy_reason(self, reason: str) -> str:
        from . import route_explain

        return route_explain._redact_text(reason, self._redaction_context())

    def _redact_scope_state(self, scope_state: Mapping[str, Any]) -> dict[str, Any]:
        from . import route_explain

        return route_explain._redact_scope_state(scope_state, self._redaction_context())

    def _refuse_policy(self, code: str, reason: str) -> int:
        redacted_reason = self._redact_policy_reason(reason)
        self._write_decision_record(refusal=(code, redacted_reason))
        print(
            f"{self.harness_id}-shim: policy refused ({code}): {redacted_reason}",
            file=sys.stderr,
        )
        self._end_active_phase()
        self.clock.begin("persistence")
        exit_code = self._finish_early(
            state="preflight_failed",
            event="dispatch.preflight_failed",
            exit_code=EX_CONFIG,
            outcome="error",
            workspace={
                "mode": self.routing.workspace,
                "path": str(Path.cwd()),
                "baseSha": None,
                "finalSha": None,
            },
            failure=_policy_failure(code, redacted_reason),
        )
        self.clock.end("persistence")
        self._write_timing_record()
        return exit_code

    def _resume_route_facts(
        self, harness: str, route_name: str | None, model: str | None
    ) -> policy.RouteFacts:
        from . import policy

        if self.route is not None:
            return policy.route_facts(self.route, harness, model)
        if route_name is not None:
            from types import SimpleNamespace
            from urllib.parse import urlsplit

            from .profiles import ProfilesError, load_profiles
            from .registry import RegistryError, load_registry

            try:
                config = load_profiles(self.env, registry=load_registry())
                entry = (config.get("models") or {}).get(route_name)
                if isinstance(entry, Mapping):
                    ep = resolved_endpoint(entry)
                    base_url = ep.get("baseUrl") if isinstance(ep, Mapping) else None
                    endpoint_host = urlsplit(str(base_url)).netloc or None if base_url else None
                    proxy = SimpleNamespace(
                        name=route_name,
                        harness=harness,
                        model=model,
                        endpoint_host=endpoint_host,
                        entry=entry,
                    )
                    return policy.route_facts(cast(Any, proxy), harness, model)
            except OSError, ProfilesError, RegistryError, ValueError:
                pass
        return policy.route_facts(None, harness, model)

    def _resolve_policy_scope_and_doc(self) -> tuple[str, policy.Policy]:
        from . import policy

        env_scope_key = self.env.get(POLICY_ENV_VAR) or None
        env_policy_file = self.env.get(POLICY_FILE_ENV_VAR) or None
        if env_scope_key is not None:
            key = env_scope_key
        else:
            group_id = self.group["name"] if self.group is not None else None
            queue_id = self.env.get("PITWALL_AGENTS_QUEUE_ID") or None
            queue_task_id = self.queue_task_id if queue_id is not None else None
            key = policy.scope_key(
                workflow_id=self.context.workflow_id,
                task_id=self.context.task_id,
                queue_id=queue_id,
                queue_task_id=queue_task_id,
                group_id=group_id,
                dispatch_id=self.dispatch_id,
            )
        if self.policy_doc is not None:
            loaded_policy = self.policy_doc
        elif env_policy_file is not None:
            loaded_policy = policy.load_policy(env_policy_file)
        else:
            probe = policy.PolicyScope(self.env, key)
            copy_path = probe.directory / f"{probe.key_hash}.policy.json"
            if copy_path.is_file():
                loaded_policy = policy.load_policy(copy_path)
            elif probe.path.is_file():
                try:
                    raw_state = json.loads(probe.path.read_text(encoding="utf-8"))
                except (OSError, ValueError) as exc:
                    raise policy.PolicyError(
                        f"cannot read policy scope state for {key!r}: {exc}"
                    ) from exc
                if not isinstance(raw_state, Mapping) or "policy" not in raw_state:
                    raise policy.PolicyError(f"inherited policy scope {key!r} has no policy")
                loaded_policy = policy.parse_policy(raw_state["policy"])
            else:
                raise policy.PolicyError(f"inherited policy scope {key!r} has no policy file")
        return key, loaded_policy

    def check_policy(self) -> int | None:
        env_scope_key = self.env.get(POLICY_ENV_VAR) or None
        env_policy_file = self.env.get(POLICY_FILE_ENV_VAR) or None
        if self.policy_doc is None and env_scope_key is None and env_policy_file is None:
            return None
        from . import policy

        try:
            key, loaded_policy = self._resolve_policy_scope_and_doc()
            scope = policy.PolicyScope(self.env, key).open(loaded_policy)
            policy_copy = scope.directory / f"{scope.key_hash}.policy.json"
            if not policy_copy.exists():
                atomic_write_json(policy_copy, loaded_policy.to_dict())
            self.policy_scope = scope
            self.policy_file_path = policy_copy

            if self.resume_mode:
                snapshot = scope.snapshot()
                self._decision_policy = loaded_policy
                self._decision_now = datetime.now(UTC)
                rec = next(
                    (
                        entry
                        for entry in reversed(snapshot["reservations"])
                        if entry.get("dispatchId") == self.dispatch_id
                        and entry.get("state") in {"reserved", "uncertain"}
                    ),
                    None,
                )
                if rec is None:
                    self._decision_scope_state = self._redact_scope_state(
                        {
                            "createdAt": snapshot.get("createdAt"),
                            "reservations": list(snapshot.get("reservations", [])),
                        }
                    )
                    raise policy.PolicyError(
                        f"no active reservation found for resumed dispatch {self.dispatch_id!r}"
                    )
                self._policy_paused_prior = rec.get("pausedAt") is not None
                self._decision_scope_state = self._redact_scope_state(
                    self._resume_decision_scope_state(snapshot, str(rec["id"]))
                )
                res_harness = str(rec.get("harness") or self.harness_id)
                res_route = rec.get("route")
                res_model = rec.get("model") or self.request.model
                facts = self._resume_route_facts(
                    res_harness,
                    str(res_route) if isinstance(res_route, str) else None,
                    str(res_model) if isinstance(res_model, str) else None,
                )
                self.policy_facts = facts
                outcome = scope.resume(str(rec["id"]), facts=facts, pid=os.getpid())
                if isinstance(outcome, policy.Decision):
                    with contextlib.suppress(OSError, policy.PolicyError):
                        post_snapshot = scope.snapshot()
                        self._decision_scope_state = self._redact_scope_state(
                            self._resume_decision_scope_state(post_snapshot, str(rec["id"]))
                        )
                    self._settle_refused_resume(scope, str(rec["id"]))
                    return self._refuse_policy(outcome.code or "policy.refused", outcome.reason)
                remaining = self._remaining_timeout_from_outcome(outcome)
                if remaining <= 0.0:
                    self._settle_refused_resume(scope, outcome.id)
                    return self._refuse_policy(
                        "policy.elapsed_exhausted",
                        "elapsed budget exhausted (0 ms remaining)",
                    )
                self.timeout_seconds = remaining
                self.policy_reservation_id = outcome.id
                return None

            pre_gate = scope.snapshot()
            self._decision_policy = loaded_policy
            self._decision_now = datetime.now(UTC)
            self._decision_scope_state = self._redact_scope_state(
                {
                    "createdAt": pre_gate.get("createdAt"),
                    "reservations": list(pre_gate.get("reservations", [])),
                }
            )
            facts = policy.route_facts(self.route, self.harness_id, self.request.model)
            self.policy_facts = facts
            outcome = scope.reserve(
                facts,
                dispatch_id=self.dispatch_id,
                attempt=self.context.attempt,
                pid=os.getpid(),
            )
            if isinstance(outcome, policy.Decision):
                return self._refuse_policy(outcome.code or "policy.refused", outcome.reason)
            self.policy_reservation_id = outcome.id
            remaining = self._remaining_timeout_from_outcome(outcome)
            if remaining <= 0.0:
                scope.release(self.policy_reservation_id)
                self.policy_reservation_id = None
                self._policy_finalized = True
                return self._refuse_policy(
                    "policy.elapsed_exhausted",
                    "elapsed budget exhausted (0 ms remaining)",
                )
            self.timeout_seconds = remaining
        except policy.PolicyError as exc:
            self._decision_now = self._decision_now or datetime.now(UTC)
            return self._refuse_policy("policy.scope_error", str(exc))
        return None

    def _write_decision_record(self, *, refusal: tuple[str, str] | None = None) -> None:
        try:
            from . import profiles, profiles_resolve, route_explain
            from .registry import load_registry

            now_dt = self._decision_now or datetime.now(UTC)
            reg = load_registry()
            config = profiles.load_profiles(self.env, registry=reg)
            facts = self.policy_facts
            reservation_route = (
                facts.route
                if facts is not None and isinstance(facts.route, str) and facts.route
                else None
            )
            if self.route is not None:
                spec = self.route.spec
                entry = self.route.entry
                if (
                    self.route.name not in config.get("models", {})
                    and isinstance(entry, Mapping)
                    and "model" in entry
                    and (
                        set(entry) - {"model", "args", "env"}
                        or entry.get("args")
                        or entry.get("env")
                        or profiles._known_registry_model(reg, self.route.name) is None
                    )
                ):
                    config["models"][self.route.name] = dict(entry)
            elif reservation_route is not None:
                # Resume has no resolved route object. The reservation recorded the route.
                spec = reservation_route
            else:
                spec = f"{self.request.model}@{self.harness_id}"
            named_route = self.route is not None or reservation_route is not None

            loaded_policy = self._decision_policy
            scope_state = self._decision_scope_state
            if loaded_policy is None and (
                self.policy_doc is not None
                or self.env.get(POLICY_ENV_VAR)
                or self.env.get(POLICY_FILE_ENV_VAR)
            ):
                from . import policy

                with contextlib.suppress(policy.PolicyError):
                    _, loaded_policy = self._resolve_policy_scope_and_doc()
                    scope_state = route_explain._read_scope_state_readonly(self.env, loaded_policy)

            snap = route_explain.availability_snapshot(
                self.env, config, now=now_dt, registry=reg, home=self.home
            )
            trace = route_explain.explain(
                spec,
                env=self.env,
                config=config,
                now=now_dt,
                policy=loaded_policy,
                scope_state=scope_state,
                availability=snap,
                registry=reg,
                home=self.home,
            )
            if refusal is not None:
                refusal_code, refusal_reason = refusal
                abstained = trace.get("abstained")
                current_code = abstained.get("code") if isinstance(abstained, Mapping) else None
                # Keep explain's reason when it already abstained with this code
                # (rest parity). Replace a wrong abstention, including one explain
                # produced because the resumed spec was not the reserved route.
                if (
                    current_code != refusal_code
                    or trace.get("chosen") is not None
                    or not isinstance(abstained, Mapping)
                ):
                    norm_cfg = route_explain._normalize_config(config, reg)
                    redact_ctx = route_explain._collect_redaction_context(norm_cfg, self.env)
                    trace["chosen"] = None
                    trace["abstained"] = {
                        "code": refusal_code,
                        "reason": route_explain._redact_text(refusal_reason, redact_ctx),
                    }
            elif not named_route:
                trace["chosen"] = {
                    "route": None,
                    "harness": self.harness_id,
                    "model": self.request.model,
                }
                trace["abstained"] = None

            record: dict[str, Any] = {
                "schemaVersion": DECISION_SCHEMA_VERSION,
                "dispatchId": self.dispatch_id,
                "workflowId": self.context.workflow_id,
                "taskId": self.context.task_id,
                "queueTaskId": self.queue_task_id,
                "groupId": self.group_id,
                "attempt": self.context.attempt,
                "parentDispatchId": (
                    self.caller.parent_dispatch_id if self.caller is not None else None
                ),
                "trace": trace,
                "snapshotDigest": snap.digest,
                "snapshot": snap.to_dict(),
            }
            if scope_state is not None:
                record["scopeState"] = scope_state
            if self.env.get(profiles_resolve.OBSERVE_ENV_VAR) == "1":
                # Observation mode records what the recommender would choose for this one
                # route; it never changes routing. The recommender is imported here, and only
                # here, and its own suppress leaves the record without the key on any failure.
                with contextlib.suppress(Exception):
                    from . import recommend

                    record["observation"] = recommend.observe_trace(
                        self.env,
                        trace=trace,
                        specs=[spec],
                        chosen=spec if trace.get("chosen") is not None else None,
                        task_class=profiles_resolve.observation_task_class(self.env),
                    )
            write_decision(self.store.path, record)
        except (
            Exception
        ) as exc:  # reason: decision trace failure must never affect dispatch outcome or outputs
            with contextlib.suppress(Exception):
                self.emitter.emit("decision.error", {"errorType": type(exc).__name__})

    def record_decision(self) -> int | None:
        if self.resume_mode and (self.store.path / DECISION_FILE).exists():
            return None
        self._write_decision_record()
        return None

    def _remaining_timeout_from_outcome(self, outcome: policy.Reservation) -> float:
        rem_elapsed_ms = outcome.decision.remaining.get("elapsedMs")
        if isinstance(rem_elapsed_ms, int) and not isinstance(rem_elapsed_ms, bool):
            return max(0.0, min(self.timeout_seconds, rem_elapsed_ms / 1000.0))
        return max(0.0, float(self.timeout_seconds))

    def _resume_pre_spawn_usage(self) -> TokenUsage | None:
        if not self._policy_paused_prior:
            return None
        return TokenUsage(
            input_tokens=0,
            output_tokens=0,
            total_tokens=0,
            cost_usd=0.0,
            complete=True,
        )

    @staticmethod
    def _resume_decision_scope_state(
        snapshot: Mapping[str, Any], reservation_id: str
    ) -> dict[str, Any]:
        return {
            "createdAt": snapshot.get("createdAt"),
            "reservations": [
                {**entry, "resuming": True} if entry.get("id") == reservation_id else entry
                for entry in snapshot.get("reservations", [])
            ],
        }

    def _settle_refused_resume(self, scope: policy.PolicyScope, reservation_id: str) -> None:
        from . import policy

        self._policy_finalized = True
        self.policy_reservation_id = None
        with contextlib.suppress(OSError, policy.PolicyError):
            scope.settle(reservation_id, usage=self._resume_pre_spawn_usage())

    def _release_policy_before_spawn(self) -> None:
        if (
            self._policy_finalized
            or self.policy_scope is None
            or self.policy_reservation_id is None
        ):
            return
        from . import policy

        self._policy_finalized = True
        try:
            if self.resume_mode:
                self.policy_scope.settle(
                    self.policy_reservation_id, usage=self._resume_pre_spawn_usage()
                )
            else:
                self.policy_scope.release(self.policy_reservation_id)
        except (OSError, policy.PolicyError) as exc:
            print(f"{self.harness_id}-shim: cannot update policy scope: {exc}", file=sys.stderr)

    def _pause_policy(self) -> None:
        if (
            self._policy_finalized
            or self.policy_scope is None
            or self.policy_reservation_id is None
        ):
            return
        from . import policy

        self._policy_finalized = True
        try:
            self.policy_scope.pause(self.policy_reservation_id, usage=self.usage)
        except (OSError, policy.PolicyError) as exc:
            print(f"{self.harness_id}-shim: cannot update policy scope: {exc}", file=sys.stderr)

    def _settle_policy_at_terminal(self) -> None:
        if (
            self._policy_finalized
            or self.policy_scope is None
            or self.policy_reservation_id is None
        ):
            return
        from . import policy

        self._policy_finalized = True
        try:
            if not self._child_started and not self.resume_mode:
                self.policy_scope.release(self.policy_reservation_id)
            else:
                self.policy_scope.settle(self.policy_reservation_id, usage=self.usage)
        except (OSError, policy.PolicyError) as exc:
            print(f"{self.harness_id}-shim: cannot settle policy scope: {exc}", file=sys.stderr)

    def check_binary(self) -> int | None:
        adapter, env = self.adapter, self.env
        self.binary = adapter.resolve_binary(env, self.home)
        if adapter.preflight_binary and self.binary is None:
            print(adapter.missing_binary_message(), file=sys.stderr)
            print(_missing_binary_hint(self.harness_id), file=sys.stderr)
            self._end_active_phase()
            self.clock.begin("persistence")
            terminal_record = None
            if adapter.missing_binary_ledger == "finished":
                terminal_record = self._ledger(
                    "finished",
                    profile=adapter.policy_profile(env),
                    exit_code=127,
                    wall_seconds=0,
                    wall_ms=self._elapsed_end_to_end_ms(),
                    outcome="error",
                )
            self.store.record_request(
                self.request.source, None, retain_prompt=False, error="harness binary unavailable"
            )
            self._release_policy_before_spawn()
            code = self._finish_early(
                state="preflight_failed",
                event="dispatch.preflight_failed",
                exit_code=127,
                outcome="error",
                workspace={
                    "mode": self.routing.workspace,
                    "path": str(Path.cwd()),
                    "baseSha": None,
                    "finalSha": None,
                },
                receipt=terminal_record if self.receipts else None,
            )
            self.clock.end("persistence")
            self._write_timing_record()
            return code
        assert self.binary is not None
        self.preflight_data = adapter.preflight(self.request, self.binary, env)
        self.profile = adapter.policy_profile(env, self.preflight_data)
        self.lifecycle.transition("ready")
        self.emitter.emit("dispatch.preflight_succeeded")
        if adapter.start_ledger_before_prompt:
            self._ledger("started", profile=self.profile)
            self.ledger_started = True
        return None

    def load_prompt(self) -> int | None:
        request, harness_id = self.request, self.harness_id
        try:
            self.prompt = _read_prompt(request.source)
        except OSError:
            print(f"{harness_id}-shim: cannot read {request.source}", file=sys.stderr)
            self.store.record_request(
                request.source, None, retain_prompt=False, error="unreadable prompt source"
            )
            return self._fail_before_start(66)
        findings = secret_findings(self.prompt.decode("utf-8", errors="replace"))
        for line, kind in findings[:5]:
            print(
                f"{harness_id}-shim: warning: the prompt looks like it holds a secret "
                f"({kind} on line {line}); the harness and its provider will see it.",
                file=sys.stderr,
            )
        if len(findings) > 5:
            print(
                f"{harness_id}-shim: warning: ... and {len(findings) - 5} more",
                file=sys.stderr,
            )
        self.ask_support = resolve_ask_support(self.routing, self.env)
        self.previous_channel = load_channel_config(self.store.path)
        self.max_asks = self.routing.max_asks or (
            self.previous_channel.max_asks if self.previous_channel else DEFAULT_MAX_ASKS
        )
        # Registered-harness detection loads the capability inventory; ordinary
        # dispatches must not pay that import cost.
        self.channel_tier = "4"
        if self.ask_support:
            from .capability_inventory import mcp_channel_registered

            self.channel_tier = (
                "1" if mcp_channel_registered(harness_id, self.env, self.home) else "4"
            )
        if self.ask_support:
            # Recorded now, not at launch, so a steer sent while the run is still
            # preparing already sees the channel; launch rewrites the epoch.
            self._write_channel_record()
        # A resumed run replays prompt.deliver.md, which already carries the
        # tier-4 suffix from its first attempt; appending again would stack one
        # duplicate contract block per resume.
        if self.ask_support and not self.resume_mode:
            suffix = tier4_prompt_suffix(
                self.store.path / "mailbox",
                self.dispatch_id,
                max_asks=self.max_asks,
                deadline_cap_s=derive_deadline_s(self.timeout_seconds),
            )
            if self.channel_tier == "1":
                suffix = tier1_prompt_block(max_asks=self.max_asks) + suffix
            self.prompt = self.prompt + suffix.encode("utf-8")
        try:
            self.adapter.check_prompt_size(self.prompt)
        except UsageError as exc:
            print(str(exc), file=sys.stderr)
            self.store.record_request(
                request.source,
                None,
                retain_prompt=False,
                error="prompt too large for argv delivery",
            )
            return self._fail_before_start(64)
        return None

    def _write_channel_record(self) -> None:
        write_channel_config(
            self.store,
            ChannelConfig(
                self.dispatch_id,
                max_asks=self.max_asks,
                timeout_seconds=self.timeout_seconds,
                attempt_started_epoch=time.time(),
                wall_seconds_prior=self.previous_channel.wall_seconds_prior
                if self.previous_channel
                else 0,
                tier=self.channel_tier,
                orchestrator_session=(
                    None
                    if self.env.get(MANAGED_LAUNCH_ENV) == "1"
                    else self.env.get(ORCHESTRATOR_SESSION_ENV)
                    or (
                        self.previous_channel.orchestrator_session
                        if self.previous_channel
                        else None
                    )
                ),
                harness=self.harness_id,
            ),
        )

    def _fail_before_start(self, exit_code: int) -> int:
        self._release_policy_before_spawn()
        self._end_active_phase()
        self.clock.begin("persistence")
        terminal_record = self._ledger(
            "finished",
            profile=self.profile,
            exit_code=exit_code,
            wall_seconds=0,
            wall_ms=self._elapsed_end_to_end_ms(),
            outcome="error",
        )
        code = self._finish_early(
            state="failed",
            event="dispatch.failed",
            exit_code=exit_code,
            outcome="error",
            receipt=terminal_record if self.receipts else None,
        )
        self.clock.end("persistence")
        self._write_timing_record()
        return code

    def deliver_prompt(self) -> int | None:
        adapter, store, request = self.adapter, self.store, self.request
        store.record_request(
            request.source,
            self.prompt,
            retain_prompt=self.routing.retain_prompt,
            delivery="file" if adapter.prompt_delivery == "file" else "inline",
        )
        if adapter.prompt_delivery == "file":
            if self.ask_support or request.source == "-" or adapter.private_prompt_file:
                # Ask-support runs always execute the assembled prompt (original +
                # tier-4 suffix) from the retained delivery file so resume rebuilds
                # from exactly what the subagent saw. Adapters that take a private
                # prompt file always get their own mode-0600 copy in the run directory.
                prompt_file = store.write_delivery_prompt(self.prompt)
            else:
                prompt_file = Path(request.source)
            self.preflight_data = {**self.preflight_data, "promptFile": str(prompt_file)}
        elif self.ask_support:
            store.write_delivery_prompt(self.prompt)
        if self.ask_support:
            resume_record: dict[str, Any] = {
                "schemaVersion": 1,
                "dispatchId": self.dispatch_id,
                "provider": self.harness_id,
                "model": request.model,
                "extraArgs": list(request.extra_args),
                "workspace": self.routing.workspace,
                "base": self.routing.base,
                "askSupport": True,
                "maxAsks": self.max_asks,
                "retainPrompt": self.routing.retain_prompt,
            }
            if self.policy_scope is not None and self.policy_file_path is not None:
                resume_record["policyScope"] = self.policy_scope.key
                resume_record["policyFile"] = str(self.policy_file_path)
            store.write_json("resume.json", resume_record)
        if not self.ledger_started:
            self.ledger_started_monotonic = time.monotonic()
            self._ledger("started", profile=self.profile)
        return None

    def prepare_workspace(self) -> int | None:
        routing, env = self.routing, self.env
        self.lifecycle.transition("workspace_preparing")
        self.emitter.emit("dispatch.workspace_preparing", {"mode": routing.workspace})
        self.workspace_path = Path.cwd()
        self.workspace_result = {
            "mode": "shared",
            "path": str(self.workspace_path),
            "baseSha": None,
            "finalSha": None,
        }
        try:
            if routing.workspace == "isolated":
                if routing.adopt:
                    # A fix round continues the task's worktree instead of
                    # creating one, so the branch name stays the first
                    # dispatch's.
                    self.worktree_metadata = adopt_worktree(
                        env,
                        from_dispatch_id=routing.adopt,
                        to_dispatch_id=self.dispatch_id,
                    )
                elif self.resume_mode:
                    # A resumed run keeps the workspace its earlier attempt
                    # prepared, including one it adopted.
                    try:
                        self.worktree_metadata = load_worktree_metadata(env, self.dispatch_id)
                    except OwnershipError:
                        self.worktree_metadata = prepare_isolated_worktree(
                            env,
                            self.dispatch_id,
                            Path.cwd(),
                            base_ref=routing.base,
                        )
                else:
                    self.worktree_metadata = prepare_isolated_worktree(
                        env,
                        self.dispatch_id,
                        Path.cwd(),
                        base_ref=routing.base,
                    )
                self.workspace_path = Path(self.worktree_metadata.path)
                self.workspace_result = {
                    "mode": "isolated",
                    "path": self.worktree_metadata.path,
                    "baseSha": self.worktree_metadata.baseSha,
                    "finalSha": self.worktree_metadata.baseSha,
                }
                base = env.get(replay.POLICY)
                if (
                    base
                    and base == self.worktree_metadata.baseSha
                    and routing.base == base
                    and not routing.adopt
                    and not self.resume_mode
                    and self.request.source != "-"
                ):
                    self.replay_snapshot = replay.clean_snapshot(self.workspace_path, base)
            self.lifecycle.transition("workspace_ready")
            self.emitter.emit(
                "dispatch.workspace_ready",
                {"mode": routing.workspace, "path": str(self.workspace_path)},
            )
        except WorkspaceError as exc:
            print(f"{self.harness_id}-shim: workspace preflight failed: {exc}", file=sys.stderr)
            self._release_policy_before_spawn()
            self._end_active_phase()
            self.clock.begin("persistence")
            terminal_record = self._ledger(
                "finished",
                profile=self.profile,
                exit_code=1,
                wall_seconds=0,
                wall_ms=self._elapsed_end_to_end_ms(),
                outcome="error",
            )
            code = self._finish_early(
                state="failed",
                event="dispatch.failed",
                exit_code=1,
                outcome="error",
                workspace={
                    "mode": routing.workspace,
                    "path": str(Path.cwd()),
                    "baseSha": None,
                    "finalSha": None,
                },
                receipt=terminal_record if self.receipts else None,
            )
            self.clock.end("persistence")
            self._write_timing_record()
            return code
        self.preflight_data = {
            **self.preflight_data,
            "workspacePath": str(self.workspace_path),
            "usageFile": str(self.store.artifact("harness-usage.json")),
        }
        return None

    def launch_child(self) -> None:
        env, store = self.env, self.store
        harness_env = dict(env)
        for key in _DISPATCHER_IDENTITY:
            harness_env.pop(key, None)
        harness_env[CHANNEL_DISPATCH_ENV] = self.dispatch_id
        harness_env[SESSION_ENV] = self.caller.session
        harness_env[CHANNEL_STATE_ROOT_ENV] = str(state_root(env))
        harness_env[CHANNEL_ATTEMPT_ENV] = str(self.context.attempt)
        if self.policy_scope is not None and self.policy_file_path is not None:
            harness_env[POLICY_ENV_VAR] = self.policy_scope.key
            harness_env[POLICY_FILE_ENV_VAR] = str(self.policy_file_path)
        if self.harness_id == "claude":
            harness_env.setdefault("MCP_TOOL_TIMEOUT", "3660000")
        assert self.binary is not None
        self.prepared = self.adapter.prepare(
            self.request, self.binary, self.prompt, harness_env, self.preflight_data
        )
        self.started_at = utc_now()
        self.lifecycle.transition("running")
        self.emitter.emit("dispatch.started", {"arguments": self.prepared.sanitized_args})
        if self.ask_support:
            self._write_channel_record()
        self.watcher = SteerWatcher(store, self.emitter, self.abort)
        self.grace = 10.0
        raw_grace = env.get("PITWALL_AGENTS_ABORT_GRACE_SECS")
        if raw_grace:
            try:
                parsed_grace = float(raw_grace)
                if parsed_grace > 0:
                    self.grace = parsed_grace
            except ValueError:
                pass
        try:
            if self.abort.is_set():
                # An abort signal arrived before the child started: skip the spawn
                # and finish the same way an in-flight abort would.
                self.process_result = ProcessResult(
                    143, int(signal.SIGTERM), False, False, 0, 0, 0, aborted=True
                )
            else:
                # A managed launcher already captures the supervisor's own streams
                # in launches/<id>/; copying child output there too doubled every byte.
                managed = env.get(MANAGED_LAUNCH_ENV) == "1"
                json_mode = self.adapter.output_mode == "json"

                def _record_child_start(pid: int) -> None:
                    self._child_started = True
                    self.lifecycle.record_harness(pid)

                self.process_result = run_process(
                    self.prepared.argv,
                    env=self.prepared.env,
                    stdin=self.prepared.stdin,
                    stdout_path=store.artifact(
                        "harness-output.jsonl" if json_mode else "stdout.log"
                    ),
                    stderr_path=store.artifact("stderr.log"),
                    timeout_seconds=self.timeout_seconds,
                    cwd=self.workspace_path,
                    output_callback=None,
                    abort_event=self.abort,
                    abort_grace_seconds=self.grace,
                    watch=self.watcher,
                    terminal_stdout_fd=None if managed or json_mode else 1,
                    terminal_stderr_fd=None if managed else 2,
                    on_start=_record_child_start,
                    capture_cleanup=_owned_cleanup(env, store)
                    or self.replay_snapshot is not None
                    or (store.path / "channel.json").exists(),
                )
        except OSError as exc:
            print(f"{self.harness_id}-shim: cannot execute {self.binary}: {exc}", file=sys.stderr)
            if isinstance(exc, FileNotFoundError):
                print(_missing_binary_hint(self.harness_id), file=sys.stderr)
            self.process_result = ProcessResult(127, None, False, False, 0, 0, 0)
        self.clock.add("harnessRuntime", self.process_result.wall_ms)

    def render_output(self) -> None:
        self.child_exit = self.process_result.exit_code
        self.usage: TokenUsage | None = None
        self.usage_error: str | None = None
        self._rendered_raw = None
        self._rendered_answer = None
        self._output_write_error = None
        mode = self.adapter.output_mode
        if mode == "usage-file":
            path = self.store.artifact("harness-usage.json")
            try:
                self.usage = self.adapter.parse_usage_file(
                    json.loads(path.read_text(encoding="utf-8"))
                )
            except (OSError, ValueError) as exc:
                self.usage_error = f"no usage report: {exc.__class__.__name__}"
            return
        if mode != "json":
            self.usage_error = f"{self.harness_id} reports no token usage"
            return
        raw_path = self.store.artifact("harness-output.jsonl")
        raw = raw_path.read_bytes() if raw_path.is_file() else b""
        parsed = self.adapter.parse_output(raw)
        answer = parsed.answer
        if parsed.usage is None and not answer:
            answer = raw  # Never hide what the harness printed.
        try:
            self.store.write_bytes("stdout.log", answer)
        except OSError as exc:
            self._output_write_error = f"cannot write stdout.log: {exc.strerror or exc}"
            print(f"{self.harness_id}-shim: {self._output_write_error}", file=sys.stderr)
            self.process_result = replace(
                self.process_result,
                exit_code=self.process_result.exit_code or 74,
                stdout_bytes=0,
            )
            self.usage = parsed.usage
            if parsed.usage is None:
                self.usage_error = parsed.diagnostic or "harness output carried no usage"
            return
        self._rendered_raw = raw
        self._rendered_answer = answer
        self.process_result = replace(self.process_result, stdout_bytes=len(answer))
        if parsed.diagnostic:
            with self.store.artifact("stderr.log").open("ab") as handle:
                handle.write(parsed.diagnostic.encode() + b"\n")
            print(f"{self.harness_id}-shim: {parsed.diagnostic}", file=sys.stderr)
        if self.env.get(MANAGED_LAUNCH_ENV) != "1" and answer:
            # os.write may write less than asked; a large answer must reach the caller whole.
            view = memoryview(answer)
            while view:
                view = view[os.write(1, view) :]
        self.usage = parsed.usage
        if parsed.usage is None:
            self.usage_error = parsed.diagnostic or "harness output carried no usage"

    def apply_soft_denial(self) -> None:
        result = self.process_result
        if result.exit_code != 0 or result.timed_out or result.cancelled:
            return
        output_tails: list[bytes] = []
        # JSON-mode harnesses report a failed turn in their raw stream, not on stderr.
        for artifact_name in ("stderr.log", "stdout.log", "harness-output.jsonl"):
            try:
                output_tails.append(
                    _read_tail(self.store.artifact(artifact_name), _OUTPUT_TAIL_BYTES)
                )
            except OSError:
                output_tails.append(b"")
        soft_denial = next(
            (
                reason
                for output_tail in output_tails
                if (reason := self.adapter.detect_soft_denial(result.exit_code, output_tail))
                is not None
            ),
            None,
        )
        if (
            soft_denial is None
            and self.adapter.empty_stdout_is_failure
            and (
                not hasattr(self, "routing")
                or (
                    self.routing.expected
                    or ("change" if self.routing.task_mode == "write" else "answer")
                )
                == "answer"
            )
            and _stdout_is_blank(result.stdout_bytes, output_tails[1])
        ):
            soft_denial = "exited 0 without writing anything to stdout; recording exit 77"
        if soft_denial is not None:
            print(f"{self.harness_id}-shim: {soft_denial}", file=sys.stderr)
            self.soft_denial_reason = soft_denial
            self.process_result = replace(result, exit_code=EX_NOPERM)

    def check_response(self) -> None:
        from .response import inspect_response

        self.expected = self.routing.expected or (
            "change" if self.routing.task_mode == "write" else "answer"
        )
        self.answer_digest: str | None = None
        cached_answer = self._rendered_answer
        cached_raw = self._rendered_raw
        # Drop cached large buffers immediately so they are never held through finish().
        self._rendered_answer = None
        self._rendered_raw = None
        if self._output_write_error is not None:
            del cached_answer, cached_raw
            self.response, self.reported_model, self.identity = "unparseable", None, "unknown"
            return
        try:
            answer = (
                cached_answer
                if cached_answer is not None
                else self.store.artifact("stdout.log").read_bytes()
            )
            cached_answer = None
            if self.adapter.output_mode == "json":
                raw = (
                    cached_raw
                    if cached_raw is not None
                    else self.store.artifact("harness-output.jsonl").read_bytes()
                )
            else:
                raw = answer
            cached_raw = None
            self.response, self.reported_model, self.identity = inspect_response(
                self.harness_id,
                raw,
                answer,
                self.request.model,
                usage_report=self.store.artifact("harness-usage.json").read_bytes()
                if self.adapter.output_mode == "usage-file"
                and self.store.artifact("harness-usage.json").is_file()
                else None,
            )
            del raw
        except ValueError, OSError:
            answer = b""
            self.response, self.reported_model, self.identity = "unparseable", None, "unknown"
        if self.response == "valid" and answer and not answer.isspace():
            self.answer_digest = hashlib.sha256(answer).hexdigest()
        del answer
        if self.identity == "mismatch":
            print(
                f"{self.harness_id}-shim: reported model differs from requested target",
                file=sys.stderr,
            )
        if self.process_result.exit_code != 0:
            return
        reason = response_issue(
            self.response,
            self.expected,
            self.answer_digest is not None,
            self.identity,
            self.routing.strict_identity,
        )
        if reason:
            print(f"{self.harness_id}-shim: {reason}, recording exit 77", file=sys.stderr)
            self.soft_denial_reason = reason
            self.process_result = replace(self.process_result, exit_code=EX_NOPERM)

    def _classify(self) -> tuple[str, str, str]:
        result = self.process_result
        if result.aborted:
            return "cancelled", "cancelled", "dispatch.cancelled"
        if result.timed_out:
            return "timed_out", "timeout", "dispatch.timed_out"
        if result.cancelled:
            return "cancelled", "cancelled", "dispatch.cancelled"
        if result.exit_code == 0:
            return "succeeded", "ok", "dispatch.succeeded"
        return "failed", "error", "dispatch.failed"

    def _pause_reason(self, state: str) -> str | None:
        """Why this attempt should pause instead of finishing, or None."""
        store, result, harness_id = self.store, self.process_result, self.harness_id
        has_mailbox = (store.path / "mailbox").is_dir()
        # Quarantine over-cap asks before counting what is pending: an attempt whose
        # only open ask is past max_asks must not pause on an empty ask list.
        capped: list[str] = []
        if state == "failed" and result.exit_code == PAUSED_EXIT_CODE and has_mailbox:
            capped = store.mailbox(max_asks=self.max_asks).enforce_cap()
        pending_asks = (
            state == "failed"
            and has_mailbox
            and bool(store.mailbox(max_asks=self.max_asks).pending_asks())
        )
        if capped and not pending_asks:
            print(
                f"{harness_id}-shim: ask cap exceeded: ask(s) {', '.join(capped)} were quarantined and no "
                "ask remains open; recording a failure instead of a pause",
                file=sys.stderr,
            )
        # Asks are answered while an attempt runs, so an answer can land before this
        # point. An attempt that asked and exited 75 paused either way; the resumed
        # attempt delivers the answer. Only an ask written during this attempt counts,
        # and not when the exit was for an ask past the cap, which stays a failure.
        answered_before_exit = (
            state == "failed"
            and result.exit_code == PAUSED_EXIT_CODE
            and not pending_asks
            and not capped
            and has_mailbox
            and any(
                str(ask.get("created_at", "")) >= self.started_at
                for ask in store.mailbox(max_asks=self.max_asks).asks()
            )
        )
        if (pending_asks or answered_before_exit) and result.exit_code == PAUSED_EXIT_CODE:
            return "question"
        if pending_asks and self.ask_support:
            print(
                f"{harness_id}-shim: attempt ended with exit {result.exit_code} while ask(s) "
                "were pending; pausing so `runs resume` can apply their defaults",
                file=sys.stderr,
            )
            return "orphaned-ask"
        if state == "failed" and result.exit_code == PAUSED_EXIT_CODE:
            print(
                f"{harness_id}-shim: exit 75 without a mailbox ask from this attempt; "
                "recording a failure (the pause contract requires an ask)",
                file=sys.stderr,
            )
        return None

    def finish(self) -> int:
        env, store, result = self.env, self.store, self.process_result
        wall_seconds = max(0, int(time.monotonic() - self.ledger_started_monotonic))
        self.clock.begin("persistence")
        for channel, byte_count in (
            ("stdout", result.stdout_bytes),
            ("stderr", result.stderr_bytes),
        ):
            if byte_count:
                self.emitter.emit("dispatch.output", {"channel": channel, "bytes": byte_count})
        state, outcome, terminal_event = self._classify()
        with locked(store.path / "stop-resume-admission"):
            box = store.mailbox_if_present()
            stops = (
                [r["steer_id"] for r in box.steers() if r["kind"] == "stop"]
                if box is not None
                else []
            )
            stopped = bool(stops) or store.artifact("project-stop.json").exists()
            pause_reason = None if stopped else self._pause_reason(state)
            if not pause_reason:
                cleanup = result.cleanup or {}
                confirmed = (
                    all(
                        cleanup.get(k) is True
                        for k in ("identity_bound_cleanup", "group_absent", "leader_reaped")
                    )
                    and cleanup.get("known_escaped_descendants") is False
                )
                acked = {a["steer_id"] for a in box.acks()} if stops and box is not None else set()
                self.control = (
                    "stopped"
                    if stopped
                    else {"cancelled": "cancelled", "timed_out": "timed-out"}.get(
                        state, "completed"
                    )
                )
                store.write_json(
                    "control.json",
                    {
                        "schemaVersion": 1,
                        "dispatchId": self.dispatch_id,
                        "attempt": self.context.attempt,
                        "requested": stopped,
                        "delivered": stops,
                        "acknowledged": [k for k in stops if k in acked],
                        "childExit": self.child_exit,
                        "control": self.control,
                        "cleanupConfirmed": confirmed,
                    },
                )
                if stopped:
                    self.process_result = result = replace(result, exit_code=self.child_exit or 130)
                    state, outcome, terminal_event = "cancelled", "cancelled", "dispatch.cancelled"
        if pause_reason is not None:
            self._pause_policy()
            code = _finish_paused(
                env=env,
                store=store,
                lifecycle=self.lifecycle,
                emitter=self.emitter,
                harness_id=self.harness_id,
                request=self.request,
                process_result=result,
                wall_seconds=wall_seconds,
                routing_workspace=self.routing.workspace,
                profile=self.profile,
                route_spec=self.route_spec,
                route_revived=self.route_revived,
                receipts=self.receipts,
                worktree_metadata=self.worktree_metadata,
                workspace_result=self.workspace_result,
                reason=pause_reason,
            )
            self.clock.end("persistence")
            self._write_timing_record()
            return code
        code = result.exit_code
        try:
            self._write_terminal(state, outcome, terminal_event, wall_seconds)
        except OSError, RuntimeError, TypeError, ValueError:
            print(
                f"{self.harness_id}-shim: cannot finalize run metadata, reconcile before retry",
                file=sys.stderr,
            )
            if (
                not self.store.artifact("result.json").is_file()
                or not self.store.artifact(EVIDENCE_FILE).is_file()
            ):
                code = code or 74
                if self._terminal_record is not None:
                    self._terminal_record = {
                        **self._terminal_record,
                        "childExit": self.child_exit,
                        "exit": code,
                        "outcome": "error",
                        "resultSaved": self.store.artifact("result.json").is_file(),
                    }
        finally:
            _emit_sentinel(
                code, leading_newline=True, receipt=self._terminal_record if self.receipts else None
            )
            if store.artifact(EVIDENCE_FILE).is_file():
                from .result import completion

                try:
                    store.write_json("completion.json", completion(store.path, code))
                except OSError:
                    print("cannot confirm wrapper completion, reconcile this run", file=sys.stderr)
                    code = code or 74
        self.clock.end("persistence")
        self._write_timing_record()
        return code

    def _failure_member(self, state: str) -> dict[str, Any] | None:
        """Clear the subject's rest on success, or record this attempt's failure class."""
        subject = self.rest_subject
        if subject is None:
            return None
        env = self.env
        now = datetime.now(UTC)
        try:
            if state == "succeeded":
                rests.record_success(
                    env, subject, started_at=datetime.fromisoformat(self.started_at)
                )
                return None
            failure = classify_run(self.store.path, now=now)
            rest = rests.record_failure(
                env,
                subject,
                failure,
                now=now,
                started_at=datetime.fromisoformat(self.started_at),
                dispatch_id=self.dispatch_id,
                harness=self.harness_id,
                route=self.route.name if self.route is not None else None,
                quota_default=self._quota_default(now) if failure.kind == "quota" else None,
            )
        except (OSError, ValueError) as exc:
            print(
                f"{self.harness_id}-shim: note: could not record the failure class: {exc}",
                file=sys.stderr,
            )
            return None
        return {
            "kind": failure.kind,
            "source": "output",
            "resetsAt": failure.resets_at.isoformat() if failure.resets_at is not None else None,
            "evidence": failure.evidence,
            "failoverSafe": failure.retryable and self._failover_safe(failure.kind),
            "rest": _rest_member(rest) if rest is not None else None,
        }

    def _quota_default(self, now: datetime) -> datetime | None:
        """The default rest end for a Token Plan quota failure: the cycle end, else one day."""
        if self.route is None:
            return None
        endpoint = resolved_endpoint(self.route.entry)
        if endpoint is None or endpoint.get("kind") != model_studio.KIND:
            return None
        if not model_studio.is_token_plan(str(endpoint["plan"])):
            return None
        renews_on = endpoint.get("renewsOn")
        if renews_on:
            return model_studio.credits_window(str(renews_on), now)[1]
        return now + timedelta(days=1)

    def _failover_safe(self, kind: str) -> bool:
        """Whether another account can take this attempt over without losing any work."""
        if kind not in {"quota", "rate", "credit"}:
            return False
        if self.replay_snapshot is None:
            return False
        changeset = self.changeset
        return (
            self.workspace_result.get("mode") != "shared"
            and changeset is not None
            and changeset.changedFileCount == 0
            and not changeset.commits
        )

    def _write_terminal(
        self, state: str, outcome: str, terminal_event: str, wall_seconds: int
    ) -> None:
        env, store, result = self.env, self.store, self.process_result
        _write_cleanup_receipt(store, self.lifecycle, result)
        channel_fields: dict[str, Any] | None = None
        if (store.path / "mailbox").is_dir():
            config = load_channel_config(store.path)
            prior = config.wall_seconds_prior if config is not None else 0
            channel_fields = ledger_fields(store, wall_seconds_total=prior + wall_seconds)
        abort_reason = self.watcher.reason or (
            self.abort_reasons[0] if self.abort_reasons else None
        )
        if result.aborted:
            ledger_outcome = "killed" if result.killed else "cancelled"
            if channel_fields is None:
                channel_fields = {}
            if abort_reason:
                channel_fields["abortReason"] = abort_reason
        elif self.control == "stopped":
            ledger_outcome = "cancelled"
        else:
            ledger_outcome = (
                "timeout" if result.exit_code == 124 else "ok" if result.exit_code == 0 else "error"
            )
        self._terminal_record = self._ledger(
            "finished",
            hold=True,
            profile=self.profile,
            exit_code=result.exit_code,
            wall_seconds=wall_seconds,
            wall_ms=self._elapsed_end_to_end_ms(),
            outcome=ledger_outcome,
            supervisor_timeout=result.timed_out,
            channel=channel_fields,
            soft_denial_reason=self.soft_denial_reason,
            usage=self.usage,
            usage_error=self.usage_error,
        )
        try:
            store.write_json(
                f"ledger-{self._terminal_record['attempt']}-finished.json", self._terminal_record
            )
            staged = True
        except OSError:
            staged = False
            print("pitwall agents: ledger staging failed", file=sys.stderr)
        self.lifecycle.soft_denial_reason = self.soft_denial_reason
        self.lifecycle.transition(state)
        # The run is terminal from here on, so the delivery prompt goes even if a later step
        # fails. A paused run keeps it for `runs resume` (_finish_paused never gets here);
        # a finished run keeps it only on explicit request.
        try:
            if result.aborted:
                store.write_json(
                    "abort.json",
                    {
                        "schemaVersion": 1,
                        "reason": abort_reason,
                        "signal": result.signal,
                        "killed": result.killed,
                        "graceSeconds": self.grace,
                    },
                )
            if self.worktree_metadata is not None:
                try:
                    changes = capture_changes(
                        env, self.dispatch_id, metadata=self.worktree_metadata
                    )
                    self.changeset = changes
                    self.workspace_result["finalSha"] = changes.finalSha
                except WorkspaceError as exc:
                    print(
                        f"{self.harness_id}-shim: cannot capture isolated changes: {exc}",
                        file=sys.stderr,
                    )
            document = _base_result(
                store,
                self.lifecycle,
                self.request,
                status=state,
                outcome=outcome,
                exit_code=result.exit_code,
                started_at=self.started_at,
                wall_ms=result.wall_ms,
                signal_number=result.signal,
                arguments=self.prepared.sanitized_args,
                workspace=self.workspace_result,
                route=self.route,
                caller=self.caller,
                usage=self.usage,
                usage_error=self.usage_error,
                group=self.group,
            )
            document["timeout"] = {"seconds": self.timeout_seconds, "expired": result.timed_out}
            if (
                self.replay_snapshot
                and state != "succeeded"
                and (
                    not replay.safe_execution(
                        self.replay_snapshot,
                        self.workspace_path,
                        env[replay.POLICY],
                        result.cleanup,
                    )
                    or _read_prompt(self.request.source) != self.prompt
                )
            ):
                self.replay_snapshot = None
            failure = self._failure_member(state)
            if failure is not None:
                document["failure"] = failure
            validate_result(document)
            store.write_json("result.json", document)
            self._settle_policy_at_terminal()
            self._terminal_record = ledger_repair.publish(env, self._terminal_record, staged=staged)
            evidence = {
                "schemaVersion": 2,
                "policyVersion": POLICY_VERSION,
                "dispatchId": self.dispatch_id,
                "resultDigest": result_digest(document),
                "answerDigest": self.answer_digest,
                "childExit": self.child_exit,
                "response": self.response,
                "identity": self.identity,
                "reportedModel": self.reported_model,
                "strictIdentity": self.routing.strict_identity,
                "expected": self.expected,
                "control": self.control,
                "persistence": self._terminal_record.get("persistence", "appended"),
            }
            validate_evidence(document, evidence)
            store.write_json(EVIDENCE_FILE, evidence)
            if self.replay_snapshot and state in {"failed", "timed_out"}:
                store.write_json(
                    "result.replay.json",
                    {
                        "snapshot": self.replay_snapshot,
                        "sha256": hashlib.sha256(
                            store.artifact("result.json").read_bytes()
                        ).hexdigest(),
                    },
                )
            unacked = self.watcher.report_unacked_at_exit()
            terminal_data: dict[str, Any] = {"exitCode": result.exit_code, "outcome": outcome}
            if unacked:
                terminal_data["unackedSteerIds"] = unacked
            if self.soft_denial_reason is not None:
                terminal_data["softDenialReason"] = self.soft_denial_reason
            if failure is not None:
                terminal_data["failureKind"] = failure["kind"]
            terminal_data["decision"] = (
                self.control
                if self.control != "completed"
                else ("failed" if result.exit_code else "awaiting-review")
            )
            self.emitter.emit(terminal_event, terminal_data)
        finally:
            if not self.routing.retain_prompt:
                store.remove_delivery_prompt()


def _owned_cleanup(env: Mapping[str, str], store: RunStore) -> bool:
    """Project-issued runs publish cleanup proof on every attempt, resumed ones included."""
    marker = store.artifact("owned-cleanup")
    if env.get(OWNED_CLEANUP_ENV) == "1":
        marker.touch(mode=FILE_MODE, exist_ok=True)
    return marker.exists()


def resume_legacy(
    dispatch_id: str,
    *,
    environ: Mapping[str, str] | None = None,
    clock: timing.PhaseClock | None = None,
    wall_started_at: datetime | None = None,
) -> int:
    """Resume a paused tier-4 run with its answers appended.

    Reads the retained prompt (``prompt.deliver.md``, else the retained
    request ``prompt.md``), rebuilds it with the resolved Q&A appendix, and
    re-dispatches with the same ``PITWALL_AGENTS_DISPATCH_ID`` and
    ``ATTEMPT+1`` so worktree linkage and the ask cap survive. Fails closed
    when the run is not paused, when asks are still unresolved, when no
    prompt was retained (never re-dispatch a guessed prompt), or when the
    dispatch inputs needed for a faithful replay are missing.
    """
    phase_clock = _ensure_clock(clock)
    entry_wall = wall_started_at if wall_started_at is not None else _wall_now()
    env = dict(os.environ if environ is None else environ)
    try:
        run_path = find_run(env, dispatch_id)
    except FileNotFoundError as exc:
        print(f"pitwall agents: {exc}", file=sys.stderr)
        return 1
    full_id = run_path.name
    if (run_path / "project-stop.json").exists():
        print(
            "pitwall agents: project stop was admitted; this dispatch cannot resume",
            file=sys.stderr,
        )
        return 1
    try:
        run_doc = json.loads((run_path / "run.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"pitwall agents: cannot read run {full_id!r}: {exc}", file=sys.stderr)
        return 1
    if not isinstance(run_doc, dict) or run_doc.get("state") != "paused":
        print(
            f"pitwall agents: run {full_id!r} is not paused "
            f"(state {run_doc.get('state') if isinstance(run_doc, dict) else '?'}); "
            "only paused runs resume",
            file=sys.stderr,
        )
        return 1
    harness = run_doc.get("provider")
    if not isinstance(harness, str) or not harness:
        print(
            f"pitwall agents: run {full_id!r} has no harness; cannot resume",
            file=sys.stderr,
        )
        return 1
    try:
        attempt = int(run_doc.get("attempt", 1))
    except TypeError, ValueError:
        attempt = 1

    store = RunStore(state_root(env), full_id)
    box = store.mailbox()
    emitter = EventEmitter(
        store,
        harness=harness,
        model=str(run_doc.get("model") or "unknown"),
        callback=HookRunner(env),
    )
    for expired in expire_overdue(store, emitter=emitter):
        print(
            f"pitwall agents: ask {expired['ask_id']} expired; "
            f"applied its default {str(expired['choice'])!r}",
            file=sys.stderr,
        )
    pending = box.pending_asks()
    if pending:
        ids = ", ".join(ask["ask_id"] for ask in pending)
        print(
            f"pitwall agents: run {full_id!r} still waits on ask(s) {ids}; "
            "answer them before resuming",
            file=sys.stderr,
        )
        return 1

    deliver_path = store.artifact("prompt.deliver.md")
    retained_path = store.artifact("prompt.md")
    try:
        if deliver_path.is_file():
            original = deliver_path.read_bytes()
        elif retained_path.is_file():
            original = retained_path.read_bytes()
        else:
            print(
                f"pitwall agents: run {full_id!r} kept no prompt "
                "(re-dispatch with --routing-retain-prompt or ask support); "
                "refusing to resume a guessed prompt",
                file=sys.stderr,
            )
            return 1
    except OSError as exc:
        print(f"pitwall agents: cannot read retained prompt: {exc}", file=sys.stderr)
        return 1

    resolved: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for ask in box.asks():
        answer = box.get_answer(ask["ask_id"])
        if answer is not None:
            resolved.append((ask, answer))

    acked = {ack["steer_id"] for ack in box.acks()}
    undelivered_steers = [s for s in box.steers() if s["steer_id"] not in acked]

    new_attempt = attempt + 1

    try:
        resume_doc = json.loads(store.artifact("resume.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(
            f"pitwall agents: run {full_id!r} kept no replay inputs ({exc}); "
            "only ask-support dispatches resume",
            file=sys.stderr,
        )
        return 1
    if not isinstance(resume_doc, dict):
        print(f"pitwall agents: run {full_id!r} has a corrupt resume record", file=sys.stderr)
        return 1
    extra_args = resume_doc.get("extraArgs", [])
    if not isinstance(extra_args, list) or not all(isinstance(a, str) for a in extra_args):
        print(f"pitwall agents: run {full_id!r} has a corrupt resume record", file=sys.stderr)
        return 1
    # Only rewrite the retained prompt once every replay input has validated,
    # so a refused resume never clobbers what the paused attempt actually saw.
    store.write_delivery_prompt(
        build_resume_prompt(original, resolved, new_attempt, steers=undelivered_steers)
    )
    resume_emitter = EventEmitter(
        store,
        harness=harness,
        model=str(run_doc.get("model") or "unknown"),
        callback=HookRunner(env),
    )
    for steer in undelivered_steers:
        box.write_ack(steer["steer_id"], note="delivered on resume")
        resume_emitter.emit_steer_acked(steer["steer_id"], {"delivery": "resume"})
    argv: list[str] = []
    model = resume_doc.get("model") or run_doc.get("model")
    if get_adapter(harness).model_positional and isinstance(model, str) and model:
        # opencode takes the model as a leading positional; re-emit it so the
        # resumed parse sees ``<model> <prompt-source>`` again.
        argv.append(model)
    argv.append(str(store.artifact(RunStore.DELIVERY_NAME)))
    workspace_mode = resume_doc.get("workspace", "shared")
    if workspace_mode in ("shared", "isolated", "auto"):
        argv.append(f"--routing-workspace={workspace_mode}")
    base = resume_doc.get("base")
    if isinstance(base, str) and base:
        argv.append(f"--routing-base={base}")
    if resume_doc.get("askSupport"):
        argv.append("--routing-ask-support")
    if isinstance(resume_doc.get("maxAsks"), int):
        argv.append(f"--routing-max-asks={resume_doc['maxAsks']}")
    if resume_doc.get("retainPrompt") is True:
        argv.append("--routing-retain-prompt")
    argv.extend(extra_args)

    child_env = {
        **env,
        "PITWALL_AGENTS_DISPATCH_ID": full_id,
        "PITWALL_AGENTS_ATTEMPT": str(new_attempt),
        "PITWALL_AGENTS_RESUME": "1",
    }
    policy_scope_key = resume_doc.get("policyScope")
    policy_file = resume_doc.get("policyFile")
    if isinstance(policy_scope_key, str) and policy_scope_key:
        child_env[POLICY_ENV_VAR] = policy_scope_key
    else:
        child_env.pop(POLICY_ENV_VAR, None)
    if isinstance(policy_file, str) and policy_file:
        child_env[POLICY_FILE_ENV_VAR] = policy_file
    else:
        child_env.pop(POLICY_FILE_ENV_VAR, None)
    return dispatch_legacy(
        harness, argv, environ=child_env, clock=phase_clock, wall_started_at=entry_wall
    )
