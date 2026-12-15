"""Persistent host-neutral dependency workflow scheduler."""

from __future__ import annotations

import contextlib
import fcntl
import functools
import hashlib
import json
import os
import signal
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from . import policy, replay, timing
from .delivery import deliver
from .errors import ProfileConfigError, UsageError
from .evidence import EvidenceStore, GateRunLog
from .execution import ExecutionDescriptor, child_execution
from .gate_config import DEFAULT_TIMEOUT_SECONDS, GateConfig, parse_gate_config
from .gates import GateResult, _is_clean, run_gates
from .git_guard import push_block_env
from .harnesses import get_adapter
from .mailbox import DEFAULT_MAX_ASKS
from .merge import ensure_integration, integration_branch_name, merge_task
from .process import run_bounded_capture
from .profiles import ProfilesError, load_profiles
from .profiles_resolve import resolve_profile
from .queue_store import queue_directory
from .result import POLICY_VERSION, read_evidence, result_digest, verdict
from .run_store import (
    FILE_MODE,
    atomic_write_bytes,
    atomic_write_json,
    ensure_private_directory,
    state_root,
    utc_now,
)
from .workflow import apply_task_class_env, load_workflow, validate_workflow, workflow_digest
from .workspace import (
    RepositoryLock,
    WorkspaceError,
    _capture_snapshot,
    _load_workspace_metadata,
    _run_git,
    _run_store,
    load_worktree_metadata,
)

TERMINAL_SUCCESS = {"succeeded", "verified", "merged"}
TERMINAL_FAILURE = {"failed", "timed_out", "cancelled", "verification_failed", "blocked", "skipped"}
TERMINAL_STATES = TERMINAL_SUCCESS | TERMINAL_FAILURE
TERMINAL_WORKFLOW_STATES = {"succeeded", "failed", "cancelled"}
MAX_CONTEXT_BYTES = 1024 * 1024
POLICY_FILE_ENV_VAR = "PITWALL_AGENTS_POLICY_FILE"


class WorkflowRunError(RuntimeError):
    """Raised when a persisted workflow cannot safely run or resume."""


def _validate_named_routes(
    normalized: Mapping[str, Any],
    *,
    env: Mapping[str, str],
    registry: Mapping[str, Any],
) -> None:
    """Resolve every named workflow route before creating or resuming a run.

    A workflow keeps the harness/model pair as an auditable declaration. The
    named route is an execution selector, so its resolved harness and model
    must agree with that declaration. Resolving here also performs the normal
    endpoint sync/key checks before a workflow is advertised as runnable.
    """
    named = [
        (task_id, task["route"])
        for task_id, task in normalized["tasks"].items()
        if isinstance(task, Mapping)
        and isinstance(task.get("route"), Mapping)
        and task["route"].get("name") is not None
    ]
    if not named:
        return
    try:
        routes = load_profiles(env, registry=registry)
        home = Path(env.get("HOME", "~")).expanduser()
        for task_id, route in named:
            name = str(route["name"])
            resolved = resolve_profile(
                name,
                registry=registry,
                routes=routes,
                env=env,
                home=home,
                prompt_source="<workflow>",
                caller_args=(),
            )
            if resolved.harness != route["provider"] or resolved.model != route["model"]:
                raise WorkflowRunError(
                    f"tasks.{task_id}.route named route {name!r} resolves to "
                    f"{resolved.harness}/{resolved.model}, expected "
                    f"{route['provider']}/{route['model']}"
                )
            declared_effort = route.get("effort")
            if declared_effort is not None and resolved.effort != declared_effort:
                raise WorkflowRunError(
                    f"tasks.{task_id}.route named route {name!r} resolves with effort "
                    f"{resolved.effort!r}, expected {declared_effort!r}"
                )
    except WorkflowRunError:
        raise
    except (ProfileConfigError, ProfilesError, UsageError, ValueError) as exc:
        raise WorkflowRunError(f"named workflow route cannot be resolved: {exc}") from exc


@dataclass(slots=True)
class AttemptOutcome:
    dispatch_id: str
    status: str
    exit_code: int
    result_path: str | None = None
    workspace_path: str | None = None
    transport_error: bool = False
    stdout_path: str | None = None
    stderr_path: str | None = None
    not_started: bool = False


class TaskRunner(Protocol):
    def __call__(
        self,
        task_id: str,
        task: Mapping[str, Any],
        prompt: bytes,
        attempt: int,
        dispatch_id: str,
        workflow_id: str,
        workflow_dir: Path,
        env: Mapping[str, str],
        repo_root: Path,
    ) -> AttemptOutcome: ...

    def resume(
        self,
        task_id: str,
        task: Mapping[str, Any],
        attempt: int,
        dispatch_id: str,
        workflow_id: str,
        workflow_dir: Path,
        env: Mapping[str, str],
        repo_root: Path,
    ) -> AttemptOutcome: ...


def _canonical_digest(value: Any) -> str:
    payload = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )
    return hashlib.sha256(payload).hexdigest()


def _workflow_root(env: Mapping[str, str]) -> Path:
    return state_root(env) / "workflows"


def _load_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise WorkflowRunError(f"cannot read workflow state {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise WorkflowRunError(f"workflow state {path} is not an object")
    return value


def _find_workflow_dir(env: Mapping[str, str], workflow_id: str) -> Path:
    root = _workflow_root(env)
    if not root.is_dir():
        raise WorkflowRunError(f"workflow {workflow_id!r} not found")
    matches = [
        path
        for path in root.iterdir()
        if path.is_dir() and (path.name == workflow_id or path.name.startswith(workflow_id))
    ]
    if len(matches) != 1:
        raise WorkflowRunError(
            f"workflow {workflow_id!r} {'not found' if not matches else 'ambiguous'}"
        )
    return matches[0]


def _git_common_dir(repo_root: Path) -> str | None:
    try:
        result = subprocess.run(
            ["git", "-C", str(repo_root), "rev-parse", "--git-common-dir"],
            capture_output=True,
            check=False,
            timeout=5,
        )
    except OSError, subprocess.TimeoutExpired:
        return None
    if result.returncode != 0:
        return None
    path = Path(result.stdout.decode("utf-8", errors="replace").strip())
    if not path.is_absolute():
        path = repo_root / path
    return str(path.resolve())


def _pid_alive(pid: Any) -> bool:
    if type(pid) is not int or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except OSError, ProcessLookupError:
        return False
    return True


def _dispatch_is_alive(env: Mapping[str, str], dispatch_id: Any) -> bool:
    """True while a dispatch's supervisor process still watches its run.

    A run is over once its ``run.json`` names a terminal state even if the
    supervisor pid was reused; otherwise the supervisor pid decides. This is
    the scheduler's own copy of ``queue_runner._dispatch_alive`` so the queue
    runner does not depend on scheduler internals (or the reverse).
    """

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


class _WorkflowFileLock:
    def __init__(self, directory: Path, name: str, *, nonblocking: bool = False) -> None:
        self.path = directory / name
        self.nonblocking = nonblocking
        self.descriptor: int | None = None

    def acquire(self) -> bool:
        ensure_private_directory(self.path.parent)
        descriptor = os.open(self.path, os.O_WRONLY | os.O_CREAT, FILE_MODE)
        flags = fcntl.LOCK_EX | (fcntl.LOCK_NB if self.nonblocking else 0)
        try:
            fcntl.flock(descriptor, flags)
        except BlockingIOError:
            os.close(descriptor)
            return False
        self.descriptor = descriptor
        return True

    def release(self) -> None:
        if self.descriptor is None:
            return
        try:
            fcntl.flock(self.descriptor, fcntl.LOCK_UN)
        finally:
            os.close(self.descriptor)
            self.descriptor = None

    def __enter__(self) -> _WorkflowFileLock:
        if not self.acquire():
            raise WorkflowRunError(f"workflow lock is already held: {self.path}")
        return self

    def __exit__(self, _exc_type: Any, _exc: Any, _tb: Any) -> None:
        self.release()


def _runner_active(directory: Path) -> bool:
    probe = _WorkflowFileLock(directory, "runner.lock", nonblocking=True)
    if not probe.acquire():
        return True
    probe.release()
    return False


class _StateController:
    def __init__(self, directory: Path, state: dict[str, Any]) -> None:
        self.directory = directory
        self.state = state
        self.lock = threading.RLock()

    def write(self) -> None:
        with self.lock, _WorkflowFileLock(self.directory, "state.lock"):
            state_path = self.directory / "state.json"
            if state_path.is_file():
                persisted = _load_json(state_path)
                if persisted.get("cancellationRequested"):
                    self.state["cancellationRequested"] = True
            self.state["updatedAt"] = utc_now()
            atomic_write_json(state_path, self.state)

    def mutate(self, callback: Callable[[dict[str, Any]], None]) -> None:
        with self.lock:
            callback(self.state)
            self.write()

    def policy_scope_key(self, task_id: str) -> str:
        return policy.scope_key(workflow_id=str(self.state["workflowId"]), task_id=task_id)


def _controller_policy_scope_key(controller: Any, task_id: str) -> str:
    getter = getattr(controller, "policy_scope_key", None)
    if callable(getter):
        return str(getter(task_id))
    return policy.scope_key(workflow_id=str(controller.state["workflowId"]), task_id=task_id)


def _prepare_task_policy_env(
    env: Mapping[str, str],
    raw_policy: Any,
    *,
    scope_key_str: str,
) -> dict[str, str]:
    """Open the task policy scope, persist its normalized policy file, and update *env*."""
    loaded_policy = (
        raw_policy if isinstance(raw_policy, policy.Policy) else policy.parse_policy(raw_policy)
    )
    scope = policy.PolicyScope(env, scope_key_str).open(loaded_policy)
    policy_file = scope.directory / f"{scope.key_hash}.policy.json"
    atomic_write_json(policy_file, loaded_policy.to_dict())
    updated = dict(env)
    updated[policy.POLICY_ENV_VAR] = scope.key
    updated[POLICY_FILE_ENV_VAR] = str(policy_file)
    return updated


class _ProductionRunner:
    def __init__(self, registry: Mapping[str, Any], env: Mapping[str, str]) -> None:
        self.registry = registry
        self.execution: ExecutionDescriptor = child_execution(env)
        self._lock = threading.Lock()
        self._active: dict[str, subprocess.Popen[bytes]] = {}

    def cancel_active(self) -> None:
        with self._lock:
            processes = list(self._active.values())
        for process in processes:
            if process.poll() is None:
                with contextlib.suppress(ProcessLookupError):
                    process.send_signal(signal.SIGINT)

    def __call__(
        self,
        task_id: str,
        task: Mapping[str, Any],
        prompt: bytes,
        attempt: int,
        dispatch_id: str,
        workflow_id: str,
        workflow_dir: Path,
        env: Mapping[str, str],
        repo_root: Path,
    ) -> AttemptOutcome:
        attempt_dir = workflow_dir / "tasks" / task_id / f"attempt-{attempt}"
        ensure_private_directory(attempt_dir)
        prompt_path = attempt_dir / "prompt.md"
        stdout_path = attempt_dir / "wrapper.stdout.log"
        stderr_path = attempt_dir / "wrapper.stderr.log"
        fix_output = task.get("fixOutput")
        if isinstance(fix_output, str) and fix_output:
            prompt = (
                b"## Fix round\n\nThe previous attempt failed:\n\n"
                + fix_output.encode("utf-8", errors="replace")
                + b"\n\n"
                + prompt
            )
        atomic_write_bytes(prompt_path, prompt)
        route = task["route"]
        harness = route["provider"]
        if route.get("name") is not None:
            args = [str(route["name"]), str(prompt_path)]
            command_harness = "route"
        else:
            args = get_adapter(harness).workflow_args(
                str(route["model"]), route.get("effort"), prompt_path
            )
            command_harness = harness
        args.extend(["--routing-workspace", task["workspace"], "--routing-task-mode", task["mode"]])
        if task.get("expect"):
            args.extend(["--routing-expect", str(task["expect"])])
        if task.get("strictIdentity"):
            args.append("--routing-strict-identity")
        if task.get("base"):
            args.extend(["--routing-base", str(task["base"])])
        if task.get("adopt"):
            args.extend(["--routing-adopt", str(task["adopt"])])
        if task.get("askSupport"):
            args.append("--routing-ask-support")
        else:
            args.append("--routing-no-ask-support")
        if task.get("maxAsks"):
            args.append(f"--routing-max-asks={task['maxAsks']}")
        command = [*self.execution.argv, "_shim", command_harness, *args]
        child_env = self._child_env(
            task, env, dispatch_id, workflow_id, task_id, attempt, repo_root=repo_root
        )
        return self._launch(
            command,
            child_env,
            env,
            repo_root,
            dispatch_id,
            stdout_path,
            stderr_path,
        )

    def resume(
        self,
        task_id: str,
        task: Mapping[str, Any],
        attempt: int,
        dispatch_id: str,
        workflow_id: str,
        workflow_dir: Path,
        env: Mapping[str, str],
        repo_root: Path,
    ) -> AttemptOutcome:
        """Re-enter a paused dispatch through `runs resume` (the dispatch id and attempt are the run's own)."""
        attempt_dir = workflow_dir / "tasks" / task_id / f"attempt-{attempt}"
        ensure_private_directory(attempt_dir)
        stdout_path = attempt_dir / "wrapper.stdout.log"
        stderr_path = attempt_dir / "wrapper.stderr.log"
        command = [*self.execution.argv, "runs", "resume", dispatch_id]
        child_env = {
            key: value
            for key, value in self._child_env(
                task, env, dispatch_id, workflow_id, task_id, attempt, repo_root=repo_root
            ).items()
            if key not in ("PITWALL_AGENTS_DISPATCH_ID", "PITWALL_AGENTS_ATTEMPT")
        }
        return self._launch(
            command,
            child_env,
            env,
            repo_root,
            dispatch_id,
            stdout_path,
            stderr_path,
        )

    def _child_env(
        self,
        task: Mapping[str, Any],
        env: Mapping[str, str],
        dispatch_id: str,
        workflow_id: str,
        task_id: str,
        attempt: int,
        *,
        repo_root: Path,
    ) -> dict[str, str]:
        child_env = dict(env)
        child_env.update(
            {
                "PITWALL_AGENTS_DISPATCH_ID": dispatch_id,
                "PITWALL_AGENTS_WORKFLOW_ID": workflow_id,
                "PITWALL_AGENTS_TASK_ID": task_id,
                "PITWALL_AGENTS_ATTEMPT": str(attempt),
                "PITWALL_AGENTS_TIMEOUT_SECS": str(task["timeoutSeconds"]),
            }
        )
        if not child_env.get("PITWALL_AGENTS_QUEUED_AT"):
            child_env["PITWALL_AGENTS_QUEUED_AT"] = utc_now()
        if task["route"].get("effort") is not None:
            child_env["PITWALL_AGENTS_EFFORT"] = str(task["route"]["effort"])
        if _task_uses_delivery(task) and task["mode"] == "write":
            child_env.update(push_block_env(env, state_dir=queue_directory(env, repo_root)))
        if task.get("policy") is not None and policy.POLICY_ENV_VAR not in child_env:
            queue_id = child_env.get("PITWALL_AGENTS_QUEUE_ID") or None
            queue_task_id = child_env.get("PITWALL_AGENTS_QUEUE_TASK_ID") or None
            scope_key_str = (
                policy.scope_key(queue_id=queue_id, queue_task_id=queue_task_id)
                if queue_id is not None and queue_task_id is not None
                else policy.scope_key(workflow_id=workflow_id, task_id=task_id)
            )
            child_env = _prepare_task_policy_env(
                child_env, task["policy"], scope_key_str=scope_key_str
            )
        apply_task_class_env(child_env, task)
        return child_env

    def _launch(
        self,
        command: list[str],
        child_env: Mapping[str, str],
        env: Mapping[str, str],
        repo_root: Path,
        dispatch_id: str,
        stdout_path: Path,
        stderr_path: Path,
    ) -> AttemptOutcome:
        stdout_fd = os.open(stdout_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, FILE_MODE)
        stderr_fd = os.open(stderr_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, FILE_MODE)
        try:
            process = subprocess.Popen(
                command, cwd=repo_root, env=child_env, stdout=stdout_fd, stderr=stderr_fd
            )
        except OSError:
            os.close(stdout_fd)
            os.close(stderr_fd)
            return AttemptOutcome(
                dispatch_id,
                "failed",
                127,
                transport_error=True,
                not_started=True,
                stdout_path=str(stdout_path),
                stderr_path=str(stderr_path),
            )
        os.close(stdout_fd)
        os.close(stderr_fd)
        with self._lock:
            self._active[dispatch_id] = process
        try:
            exit_code = process.wait()
        finally:
            with self._lock:
                self._active.pop(dispatch_id, None)
        result_path = state_root(env) / "runs" / dispatch_id / "result.json"
        result: dict[str, Any] | None = None
        with contextlib.suppress(OSError, json.JSONDecodeError):
            result = json.loads(result_path.read_text(encoding="utf-8"))
        status = (
            str(result.get("status"))
            if isinstance(result, dict)
            else (
                "timed_out" if exit_code == 124 else "cancelled" if exit_code == 130 else "failed"
            )
        )
        if status == "succeeded":
            from .result import completed

            if exit_code or not completed(result_path.parent, exit_code, stdout_path):
                status, exit_code = "failed", exit_code or 74
        if result is None:
            # A tier-4 pause writes no result document; classify it as paused
            # rather than a transport failure so the scheduler can wait on asks.
            # The run's own state decides: an exit-75 pause and a crash with an
            # orphaned ask (which keeps the harness's exit code) both land here.
            run_path = state_root(env) / "runs" / dispatch_id / "run.json"
            try:
                if json.loads(run_path.read_text(encoding="utf-8")).get("state") == "paused":
                    status = "paused"
            except OSError, json.JSONDecodeError:
                pass
        workspace_path = None
        if isinstance(result, dict) and isinstance(result.get("workspace"), dict):
            value = result["workspace"].get("path")
            workspace_path = value if isinstance(value, str) else None
        transport_error = (
            result is None
            and status != "paused"
            or status == "preflight_failed"
            or exit_code == 127
        )
        return AttemptOutcome(
            dispatch_id=dispatch_id,
            status=status,
            exit_code=max(0, min(255, exit_code)),
            result_path=str(result_path) if result_path.is_file() else None,
            workspace_path=workspace_path,
            transport_error=transport_error,
            stdout_path=str(stdout_path),
            stderr_path=str(stderr_path),
        )


def _snapshot_prompts(
    normalized: Mapping[str, Any], source_path: Path, directory: Path
) -> dict[str, str]:
    prompt_dir = directory / "prompts"
    ensure_private_directory(prompt_dir)
    snapshots: dict[str, str] = {}
    for task_id, task in normalized["tasks"].items():
        prompt = task["prompt"]
        if "text" in prompt:
            content = prompt["text"].encode("utf-8")
        else:
            content = (source_path.parent / prompt["file"]).resolve().read_bytes()
        relative = f"prompts/{task_id}.md"
        atomic_write_bytes(directory / relative, content)
        snapshots[task_id] = relative
    return snapshots


def _contained_file(root: Path, relative: str, label: str) -> Path:
    candidate = (root / relative).resolve()
    try:
        candidate.relative_to(root.resolve())
    except ValueError as exc:
        raise WorkflowRunError(f"{label} escapes its workflow directory") from exc
    if not candidate.is_file():
        raise WorkflowRunError(f"{label} is missing: {candidate}")
    return candidate


def _artifact_payload(
    env: Mapping[str, str],
    dep: Mapping[str, Any],
    artifact: str,
    maximum: int,
) -> tuple[bytes, int]:
    attempts = dep.get("attempts", [])
    if not attempts:
        raise WorkflowRunError("dependency has no attempt artifacts")
    dispatch_id = attempts[-1]["dispatchId"]
    try:
        uuid.UUID(dispatch_id)
    except (ValueError, TypeError, AttributeError) as exc:
        raise WorkflowRunError("dependency attempt has an invalid dispatch ID") from exc
    run_dir = state_root(env) / "runs" / dispatch_id
    names = {
        "stdout": "stdout.log",
        "stderr": "stderr.log",
        "result": "result.json",
        "patch": "changes.patch",
        "diffstat": "changeset.json",
    }
    path = run_dir / names[artifact]
    proof = dep.get("acceptance")
    if path.is_symlink() or run_dir.is_symlink() or not path.is_file():
        raise WorkflowRunError("unsafe dependency artifact")
    if proof and (
        proof.get("dispatchId") != dispatch_id
        or proof["decision"] not in {"usable", "verified"}
        or (artifact == "stdout" and proof["expect"] != "answer")
    ):
        raise WorkflowRunError("dependency cannot provide this artifact")
    try:
        original_size = path.stat().st_size
        with path.open("rb") as handle:
            content = handle.read(maximum)
            if proof:
                if artifact == "result":
                    if result_digest(_load_json(path)) != proof["result"]:
                        raise WorkflowRunError("result changed after acceptance")
                else:
                    digest = hashlib.sha256(content)
                    while chunk := handle.read(65536):
                        digest.update(chunk)
                    if proof["outputs"].get(names[artifact]) != digest.hexdigest():
                        raise WorkflowRunError("dependency changed after acceptance")
    except OSError as exc:
        raise WorkflowRunError(f"cannot read dependency artifact {path}: {exc}") from exc
    if artifact == "diffstat":
        try:
            value = json.loads(content)
            content = json.dumps(value.get("diffstat", value), sort_keys=True, indent=2).encode(
                "utf-8"
            )[:maximum]
        except json.JSONDecodeError, AttributeError:
            pass
    return content, original_size


def _compose_prompt(
    directory: Path,
    state: Mapping[str, Any],
    normalized: Mapping[str, Any],
    task_id: str,
    env: Mapping[str, str],
) -> bytes:
    snapshot = state["promptSnapshots"].get(task_id)
    if not isinstance(snapshot, str):
        raise WorkflowRunError(f"task {task_id} is missing its prompt snapshot")
    original = _contained_file(directory, snapshot, f"task {task_id} prompt snapshot").read_bytes()
    sections = [original]
    task = normalized["tasks"][task_id]
    for selection in task["contextFrom"]:
        dep_id = selection["task"]
        artifact = selection["artifact"]
        maximum = min(selection["maxBytes"], MAX_CONTEXT_BYTES)
        selected, original_size = _artifact_payload(env, state["tasks"][dep_id], artifact, maximum)
        truncated = original_size > maximum
        dep_route = normalized["tasks"][dep_id]["route"]
        header = (
            f"\n\n--- dependency context ---\n"
            f"task: {dep_id}\nprovider: {dep_route['provider']}\nmodel: {dep_route['model']}\n"
            f"status: {state['tasks'][dep_id]['state']}\nartifact: {artifact}\n"
            f"bytes: {original_size}\ntruncated: {'true' if truncated else 'false'}\n---\n"
        ).encode()
        sections.extend([header, selected, b"\n--- end dependency context ---\n"])
    return b"".join(sections)


def _record_timing_acceptance(
    env: Mapping[str, str],
    dispatch_id: str,
    *,
    verification_ms: int | None,
    accepted_at: datetime | None,
) -> None:
    """Record acceptance time, and verification duration when verification ran.

    ``verification_ms is None`` means verification was not measured. Only
    ``acceptedAt`` is written, so a null verification phase stays null.
    """
    try:
        run_dir = state_root(env) / "runs" / dispatch_id
        if verification_ms is None:
            if accepted_at is None:
                return
            record, _reason = timing.read_timing(run_dir)
            if record is None:
                return
            record["acceptedAt"] = timing._format_utc(accepted_at)
            timing.write_timing(run_dir, record)
            return
        timing.record_acceptance(
            run_dir,
            verification_ms=max(0, int(verification_ms)),
            accepted_at=accepted_at,
        )
    except Exception:  # reason: timing failures must never alter scheduler or queue outcomes
        return


def _run_verification(
    task_id: str,
    task: Mapping[str, Any],
    outcome: AttemptOutcome,
    directory: Path,
    env: Mapping[str, str],
) -> tuple[str, str | None]:
    commands = task["verify"]
    if not commands:
        return "succeeded", None
    workspace = Path(outcome.workspace_path or ".")
    records: list[dict[str, Any]] = []
    status = "verified"
    for argv in commands:
        started = time.monotonic()
        try:
            result = run_bounded_capture(
                list(argv),
                cwd=workspace,
                env=env,
                timeout_seconds=float(task["timeoutSeconds"]),
                max_bytes=MAX_CONTEXT_BYTES,
            )
            exit_code = 124 if result.timed_out else result.returncode
            stdout = result.stdout.decode("utf-8", errors="replace")
            stderr = result.stderr.decode("utf-8", errors="replace")
            stdout_bytes = result.stdout_bytes
            stderr_bytes = result.stderr_bytes
            stdout_truncated = result.stdout_truncated
            stderr_truncated = result.stderr_truncated
        except OSError as exc:
            exit_code, stdout, stderr = 127, "", str(exc)
            stdout_bytes, stderr_bytes = 0, len(stderr.encode("utf-8"))
            stdout_truncated = stderr_truncated = False
        records.append(
            {
                "argv": list(argv),
                "exitCode": exit_code,
                "stdout": stdout,
                "stderr": stderr,
                "stdoutBytes": stdout_bytes,
                "stderrBytes": stderr_bytes,
                "stdoutTruncated": stdout_truncated,
                "stderrTruncated": stderr_truncated,
                "wallMs": max(0, int((time.monotonic() - started) * 1000)),
            }
        )
        if exit_code != 0:
            status = "verification_failed"
            break
    path = directory / "tasks" / task_id / "verification.json"
    atomic_write_json(path, {"schemaVersion": 1, "status": status, "commands": records})
    return status, str(path)


def _should_retry(task: Mapping[str, Any], outcome: AttemptOutcome, attempt_in_run: int) -> bool:
    retry = task["retry"]
    if attempt_in_run >= retry["maxAttempts"] or outcome.exit_code in {64, 66}:
        return False
    if _policy_refusal_evidence(outcome) is not None:
        return False
    if not replay.can_retry(
        outcome.result_path, outcome.dispatch_id, not_started=outcome.not_started
    ):
        return False
    reasons = set(retry["on"])
    return (outcome.status == "timed_out" and "timeout" in reasons) or (
        outcome.transport_error and "transport-error" in reasons
    )


@dataclass(frozen=True, slots=True)
class _AutoAnswer:
    route_name: str | None
    entry: Mapping[str, Any] | None
    timeout: float
    missing_reason: str | None


def _auto_answer(
    normalized: Mapping[str, Any], env: Mapping[str, str], registry: Mapping[str, Any]
) -> _AutoAnswer:
    config = normalized.get("defaults", {}).get("autoAnswer")
    if not config:
        return _AutoAnswer(None, None, 0.0, "no autoAnswer route is configured")
    name = str(config["route"])
    try:
        entry = load_profiles(env, registry=registry)["models"].get(name)
    except ProfilesError as exc:
        return _AutoAnswer(name, None, 0.0, f"agent profiles are unusable: {exc}")
    if entry is None:
        return _AutoAnswer(name, None, 0.0, f"autoAnswer route {name} is not in [agents.profiles]")
    return _AutoAnswer(name, entry, float(config.get("timeoutSeconds", 30)), None)


def _wait_for_answers(
    task_id: str,
    dispatch_id: str,
    controller: _StateController,
    env: Mapping[str, str],
    cancel_event: threading.Event,
    auto: _AutoAnswer,
    *,
    poll_seconds: float = 1.0,
    task_policy: Mapping[str, Any] | None = None,
) -> str:
    from .channel import expire_overdue
    from .events import EventEmitter
    from .hooks import HookRunner
    from .run_store import RunStore

    store = RunStore(state_root(env), dispatch_id)
    emitter = EventEmitter(
        store,
        harness="workflow",
        model="channel",
        workflow_id=controller.state["workflowId"],
        task_id=task_id,
        callback=HookRunner(env),
    )
    tried: set[str] = set()

    def mark(state_name: str, waiting: list[str]) -> None:
        def update(state: dict[str, Any]) -> None:
            state["tasks"][task_id].update({"state": state_name, "waitingOn": waiting})

        controller.mutate(update)

    mark("waiting_for_answer", [ask["ask_id"] for ask in store.mailbox().pending_asks()])
    while True:
        expire_overdue(store, emitter=emitter)
        pending = store.mailbox().pending_asks()
        if not pending:
            mark("running", [])
            return "answered"
        _answer_or_escalate(
            pending,
            tried,
            task_id,
            dispatch_id,
            controller,
            env,
            auto,
            store,
            emitter,
            task_policy=task_policy,
        )
        if cancel_event.wait(poll_seconds):
            return "cancelled"


def _resolve_task_policy_for_answer(
    controller: _StateController,
    task_id: str,
    task_policy: Mapping[str, Any] | None,
) -> Mapping[str, Any] | None:
    if isinstance(task_policy, Mapping):
        return task_policy
    state_task = controller.state.get("tasks", {}).get(task_id)
    if isinstance(state_task, Mapping):
        raw_state_policy = state_task.get("policy")
        if isinstance(raw_state_policy, Mapping):
            return raw_state_policy
    workflow_path = controller.directory / "workflow.json"
    if workflow_path.is_file():
        with contextlib.suppress(OSError, json.JSONDecodeError):
            wf = json.loads(workflow_path.read_text(encoding="utf-8"))
            if isinstance(wf, Mapping):
                wf_task = wf.get("tasks", {}).get(task_id)
                if isinstance(wf_task, Mapping):
                    raw_wf_policy = wf_task.get("policy")
                    if isinstance(raw_wf_policy, Mapping):
                        return raw_wf_policy
    return None


def _answer_or_escalate(
    pending: list[dict[str, Any]],
    tried: set[str],
    task_id: str,
    dispatch_id: str,
    controller: _StateController,
    env: Mapping[str, str],
    auto: _AutoAnswer,
    store: Any,
    emitter: Any,
    *,
    task_policy: Mapping[str, Any] | None = None,
) -> None:
    """Give each new pending ask to the policy answerer, or escalate it to the operator."""
    from .channel import answer_ask, load_channel_config
    from .channel_policy import check_auto_answer_policy, escalation_reason, request_choice
    from .mailbox import MailboxError

    for ask in pending:
        ask_id = str(ask["ask_id"])
        if ask_id in tried:
            continue
        tried.add(ask_id)
        reason = auto.missing_reason or escalation_reason(ask)
        if reason is None and auto.entry is not None and auto.route_name is not None:
            effective_policy = _resolve_task_policy_for_answer(controller, task_id, task_policy)
            if effective_policy is not None:
                reason = check_auto_answer_policy(
                    effective_policy, route_name=auto.route_name, entry=auto.entry
                )
        if reason is None and auto.entry is not None and auto.route_name is not None:
            decision = request_choice(
                ask, route_name=auto.route_name, entry=auto.entry, env=env, timeout=auto.timeout
            )
            if decision.choice is not None and decision.answered_by is not None:
                try:
                    answer_ask(
                        env,
                        dispatch_id,
                        ask_id,
                        choice=decision.choice,
                        answered_by=decision.answered_by,
                        note=decision.reason,
                        harness="workflow",
                    )
                    continue
                except MailboxError as exc:
                    if store.mailbox().get_answer(ask_id) is not None:
                        continue  # someone answered first
                    reason = f"policy answer rejected: {exc}"
            else:
                reason = decision.reason
        config = load_channel_config(store.path)
        emitter.emit(
            "ask.escalated",
            {
                "askId": ask_id,
                "reason": reason,
                "orchestratorSession": (
                    config.orchestrator_session if config is not None else None
                ),
                "harness": config.harness if config is not None else None,
            },
        )
        print(
            f"pitwall agents: workflow {controller.state['workflowId']} task {task_id}: ask {ask_id} "
            f"needs the operator ({reason}); answer with "
            f"`pitwall agents answer {dispatch_id} {ask_id} <choice>`",
            file=sys.stderr,
        )


def _answer_while_running(
    task_id: str,
    dispatch_id: str,
    controller: _StateController,
    env: Mapping[str, str],
    stop: threading.Event,
    auto: _AutoAnswer,
    *,
    poll_seconds: float = 0.5,
    task_policy: Mapping[str, Any] | None = None,
) -> None:
    """Answer asks a running attempt blocks on (tier 1) until the attempt ends.

    A tier-1 child waits inside its MCP ask tool instead of pausing, so the
    paused-attempt loop never sees its asks.
    """
    from .channel import expire_overdue
    from .events import EventEmitter
    from .hooks import HookRunner
    from .run_store import RunStore

    store = RunStore(state_root(env), dispatch_id)
    emitter = EventEmitter(
        store,
        harness="workflow",
        model="channel",
        workflow_id=controller.state["workflowId"],
        task_id=task_id,
        callback=HookRunner(env),
    )
    tried: set[str] = set()
    waiting = False
    while not stop.wait(poll_seconds):
        # mailbox() creates the run directory; wait until the child has actually asked.
        if not (store.path / "mailbox" / "asks").is_dir():
            continue
        expire_overdue(store, emitter=emitter)
        pending = store.mailbox().pending_asks()
        if bool(pending) != waiting and not stop.is_set():
            waiting = bool(pending)
            ids = [ask["ask_id"] for ask in pending]

            def update(
                state: dict[str, Any],
                name: str = "waiting_for_answer" if waiting else "running",
                ids: list[str] = ids,
            ) -> None:
                if state["tasks"][task_id]["state"] in {"running", "waiting_for_answer"}:
                    state["tasks"][task_id].update({"state": name, "waitingOn": ids})

            controller.mutate(update)
        if pending:
            _answer_or_escalate(
                pending,
                tried,
                task_id,
                dispatch_id,
                controller,
                env,
                auto,
                store,
                emitter,
                task_policy=task_policy,
            )


def _run_answering(
    task: Mapping[str, Any],
    task_id: str,
    dispatch_id: str,
    controller: _StateController,
    env: Mapping[str, str],
    auto: _AutoAnswer,
    launch: Callable[[], AttemptOutcome],
) -> AttemptOutcome:
    """Run one attempt; for ask-enabled tasks, answer tier-1 asks while it runs."""
    if not task.get("askSupport"):
        return launch()
    stop = threading.Event()
    raw_policy = task.get("policy")
    task_policy = raw_policy if isinstance(raw_policy, Mapping) else None
    watcher = threading.Thread(
        target=_answer_while_running,
        args=(task_id, dispatch_id, controller, env, stop, auto),
        kwargs={"task_policy": task_policy},
        daemon=True,
    )
    watcher.start()
    try:
        return launch()
    finally:
        stop.set()
        watcher.join()


def _policy_refusal_evidence(outcome: AttemptOutcome) -> str | None:
    if outcome.exit_code != 78 or not outcome.result_path:
        return None
    with contextlib.suppress(OSError, ValueError):
        doc = json.loads(Path(outcome.result_path).read_text(encoding="utf-8"))
        if isinstance(doc, Mapping):
            failure = doc.get("failure")
            if isinstance(failure, Mapping) and failure.get("kind") == "restricted":
                evidence = failure.get("evidence")
                if isinstance(evidence, str) and evidence.startswith("policy."):
                    return evidence
    return None


def _policy_failure_message(outcome: AttemptOutcome) -> str | None:
    if outcome.exit_code != 78:
        return None
    evidence = _policy_refusal_evidence(outcome)
    if evidence is not None:
        code, sep, reason = evidence.partition(": ")
        return f"policy refused ({code}): {reason}" if sep else evidence
    if outcome.stderr_path:
        with contextlib.suppress(OSError):
            for line in (
                Path(outcome.stderr_path).read_text(encoding="utf-8", errors="replace").splitlines()
            ):
                if "policy refused (" in line:
                    return line.strip()
    return None


def _record_attempt_outcome(
    controller: _StateController, task_id: str, outcome: AttemptOutcome
) -> None:
    policy_error = _policy_failure_message(outcome)

    def finished(state: dict[str, Any]) -> None:
        record = state["tasks"][task_id]["attempts"][-1]
        record.update(
            {
                "status": outcome.status,
                "exitCode": outcome.exit_code,
                "resultPath": outcome.result_path,
                "workspacePath": outcome.workspace_path,
                "transportError": outcome.transport_error,
                "stdoutPath": outcome.stdout_path,
                "stderrPath": outcome.stderr_path,
                "finishedAt": utc_now(),
            }
        )
        if policy_error is not None:
            state["tasks"][task_id]["error"] = policy_error

    controller.mutate(finished)


def _task_uses_delivery(task: Mapping[str, Any]) -> bool:
    """A task opts into delivery when it declares gate commands or a merge."""

    return bool(task.get("gates")) or task.get("merge") is True


def _run_uses_merge(normalized: Mapping[str, Any]) -> bool:
    return any(
        isinstance(task, Mapping) and task.get("merge") is True
        for task in normalized["tasks"].values()
    )


def _task_gate_config(normalized: Mapping[str, Any], task: Mapping[str, Any]) -> GateConfig:
    """The task's effective gate snapshot: defaults plus its own extra commands."""

    defaults = normalized.get("defaults")
    raw = defaults.get("gates") if isinstance(defaults, Mapping) else None
    config = parse_gate_config(raw if isinstance(raw, Mapping) else None)
    extra = task.get("gates") or ()
    if extra:
        return config.with_extra(extra, timeout_seconds=DEFAULT_TIMEOUT_SECONDS)
    return config


def _merge_state_path(env: Mapping[str, str], repo_root: Path, task_id: str) -> Path:
    return queue_directory(env, repo_root) / f"merge-state-{task_id}.json"


def _merge_state_in_progress(env: Mapping[str, str], repo_root: Path, task_id: str) -> bool:
    path = _merge_state_path(env, repo_root, task_id)
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except OSError, json.JSONDecodeError:
        return False
    return isinstance(value, dict) and value.get("status") == "in_progress"


def _update_task(controller: _StateController, task_id: str, fields: Mapping[str, Any]) -> None:
    def update(state: dict[str, Any]) -> None:
        state["tasks"][task_id].update(fields)

    controller.mutate(update)


def _last_attempt_succeeded(record: Mapping[str, Any]) -> bool:
    attempts = record.get("attempts") or []
    if not attempts:
        return False
    latest = attempts[-1]
    return (
        isinstance(latest, Mapping)
        and latest.get("status") == "succeeded"
        and int(latest.get("exitCode", 1)) == 0
    )


def _interrupted_fix_attempt(
    record: Mapping[str, Any], env: Mapping[str, str]
) -> Mapping[str, Any] | None:
    """The latest attempt when it is a fix round whose supervisor died.

    A killed scheduler leaves the fix attempt ``running`` with no result; the
    worktree was already handed to that dispatch, so recovery continues from
    it instead of cancelling the task. A live supervisor keeps today's
    behaviour: only the owning scheduler may touch the round.
    """

    attempts = record.get("attempts") or []
    if not attempts:
        return None
    latest = attempts[-1]
    if not isinstance(latest, Mapping):
        return None
    if latest.get("status") != "running" or latest.get("fixRound") is not True:
        return None
    dispatch_id = latest.get("dispatchId")
    if not isinstance(dispatch_id, str) or not dispatch_id:
        return None
    if _dispatch_is_alive(env, dispatch_id):
        return None
    return latest


def _append_gate_round(
    controller: _StateController, task_id: str, record: Mapping[str, Any]
) -> None:
    def update(state: dict[str, Any]) -> None:
        rounds = state["tasks"][task_id].setdefault("gateRounds", [])
        # A base-red retry reruns the gates for the same dispatch and fix round.
        # Keep each actual gate execution without charging another fix attempt.
        rounds.append(dict(record))

    controller.mutate(update)


def _integration_tip(
    env: Mapping[str, str],
    repo_root: Path,
    workflow_id: str,
    base_sha: str,
) -> str:
    integration = ensure_integration(env, repo_root, queue_id=workflow_id, base_sha=base_sha)
    return (
        _run_git(["rev-parse", "HEAD"], cwd=integration.path)
        .stdout.decode("utf-8", errors="replace")
        .strip()
    )


def _task_base_sha(
    controller: _StateController, env: Mapping[str, str], repo_root: Path
) -> str | None:
    """The commit a new deliverable worktree branches from.

    A run that merges pins its base once; every write task starts from the
    integration tip current at that moment so a dependent sees its merged
    dependencies. A run without merges keeps today's implicit ``HEAD`` base.
    """

    pinned = controller.state.get("baseSha")
    if not isinstance(pinned, str) or not pinned:
        return None
    return _integration_tip(env, repo_root, str(controller.state["workflowId"]), pinned)


def _fix_outcome_state(outcome: AttemptOutcome) -> tuple[str, str | None]:
    if outcome.status == "cancelled":
        return "cancelled", None
    return ("timed_out" if outcome.status == "timed_out" else "failed"), None


def _dispatch_fix(
    task_id: str,
    task: Mapping[str, Any],
    controller: _StateController,
    env: Mapping[str, str],
    repo_root: Path,
    runner: TaskRunner,
    cancel_event: threading.Event,
    auto: _AutoAnswer,
    prompt: bytes,
    adopt_dispatch_id: str,
    fix_output: str,
) -> AttemptOutcome:
    """Dispatch one fix round that adopts the task's existing worktree."""

    with controller.lock:
        attempt = len(controller.state["tasks"][task_id]["attempts"]) + 1
    dispatch_id = str(uuid.uuid4())
    fix_task = dict(task)
    # Fix rounds are runtime-driven: the runner is told to proceed without asking, so a
    # question cannot pause the round with nobody to answer it. The task itself (and its
    # first attempt) keeps its ask settings.
    fix_task["askSupport"] = False
    fix_task.pop("maxAsks", None)
    fix_task["adopt"] = adopt_dispatch_id
    fix_task["fixOutput"] = fix_output
    if task.get("fixRoute") is not None:
        fix_task["route"] = task["fixRoute"]
    started_at = utc_now()
    fix_env = {**env, "PITWALL_AGENTS_QUEUED_AT": started_at}
    if fix_task.get("policy") is not None and not cancel_event.is_set():
        fix_env = _prepare_task_policy_env(
            fix_env,
            fix_task["policy"],
            scope_key_str=_controller_policy_scope_key(controller, task_id),
        )

    def started(state: dict[str, Any]) -> None:
        state["tasks"][task_id]["state"] = "running"
        state["tasks"][task_id]["attempts"].append(
            {
                "attempt": attempt,
                "dispatchId": dispatch_id,
                "status": "running",
                "startedAt": started_at,
                "finishedAt": None,
                "fixRound": True,
            }
        )

    controller.mutate(started)
    if cancel_event.is_set():
        outcome = AttemptOutcome(dispatch_id, "cancelled", 130)
    else:
        outcome = _run_answering(
            fix_task,
            task_id,
            dispatch_id,
            controller,
            env,
            auto,
            functools.partial(
                runner,
                task_id,
                fix_task,
                prompt,
                attempt,
                dispatch_id,
                controller.state["workflowId"],
                controller.directory,
                fix_env,
                repo_root,
            ),
        )
    _record_attempt_outcome(controller, task_id, outcome)
    return outcome


def _delivery_input(
    task: Mapping[str, Any],
    task_id: str,
    workflow_id: str,
    env: Mapping[str, str],
    dispatch_id: str,
    config: GateConfig,
    *,
    production: bool,
) -> dict[str, Any]:
    """Pin what the executor supplied, separately from the independent gate."""
    metadata = load_worktree_metadata(env, dispatch_id)
    worktree = Path(metadata.path)
    run = state_root(env) / "runs" / dispatch_id
    patch = _capture_snapshot(worktree, metadata.baseSha, run / f"delivery-{uuid.uuid4()}.index")[0]
    digest = hashlib.sha256(patch).hexdigest()
    result = run / "result.json"
    proof: dict[str, Any] = {
        "policy": POLICY_VERSION,
        "taskId": task_id,
        "dispatchId": dispatch_id,
        "setupHash": config.setup_hash(),
        "patch": digest,
    }
    if production:
        observed = _acceptance(task, task_id, workflow_id, env, dispatch_id, live=False)
        if (
            observed["decision"] not in {"usable", "needs-verification"}
            or observed["outputs"].get("changes.patch") != digest
        ):
            raise WorkflowRunError("delivery does not match accepted executor output")
        proof["executor"] = observed
    elif result.exists():
        raw = _load_json(result)
        if (raw.get("workflowId"), raw.get("taskId"), raw.get("dispatchId"), raw.get("status")) != (
            workflow_id,
            task_id,
            dispatch_id,
            "succeeded",
        ):
            raise WorkflowRunError("stale delivery result")
        proof["result"] = result_digest(raw)
    return proof


def _check_delivery(
    task: Mapping[str, Any],
    record: Mapping[str, Any],
    task_id: str,
    workflow_id: str,
    env: Mapping[str, str],
    normalized: Mapping[str, Any],
    repo_root: Path,
    *,
    production: bool = True,
) -> None:
    """Do not trust a persisted terminal status without its matching proof."""
    proof = record.get("deliveryInput")
    dispatch_id = record["attempts"][-1]["dispatchId"]
    config = _task_gate_config(normalized, task)
    if not isinstance(proof, dict) or proof != _delivery_input(
        task,
        task_id,
        workflow_id,
        env,
        dispatch_id,
        config,
        production=production or "executor" in proof,
    ):
        raise WorkflowRunError("delivery evidence changed since verification")
    sha = record.get("deliverySha")
    if not sha:
        if record.get("mergeState") or record.get("gateRounds"):
            raise WorkflowRunError("missing delivery commit")
        return
    worktree = Path(load_worktree_metadata(env, dispatch_id).path)
    if (
        not _is_clean(worktree, env)
        or _run_git(["rev-parse", "HEAD"], cwd=worktree).stdout.decode().strip() != sha
    ):
        raise WorkflowRunError("delivery tip moved")
    store = EvidenceStore(queue_directory(env, repo_root))

    def check_gate(commit: str) -> None:
        entry = store.latest(commit, "quick")
        if not entry or not entry.approves(config, task_id, dispatch_id):
            raise WorkflowRunError("missing or stale delivery gate evidence")

    check_gate(sha)
    merge = record.get("mergeState") or {}
    if task.get("merge") and proof.get("executor", {}).get("expect") != "no-change":
        tip = merge.get("mergedSha")
        if not tip or merge.get("deliverySha") != sha or merge.get("status") != "merged":
            raise WorkflowRunError("incomplete delivery merge proof")
        check_gate(tip)
        # Later tasks can legitimately advance the integration branch, but a
        # manual or interrupted commit on top must never inherit their green.
        branch = integration_branch_name(workflow_id)
        current_tip = _run_git(["rev-parse", branch], cwd=repo_root).stdout.decode().strip()
        if current_tip != tip:
            later = store.latest(current_tip, "quick")
            later_task = normalized["tasks"].get(later.task_id) if later else None
            if (
                not later
                or not later_task
                or not later.approves(
                    _task_gate_config(normalized, later_task), later.task_id, later.dispatch_id
                )
            ):
                raise WorkflowRunError("integration tip moved without current gate evidence")
        for ancestor, descendant in ((sha, tip), (tip, branch)):
            if _run_git(
                ["merge-base", "--is-ancestor", ancestor, descendant], cwd=repo_root, check=False
            ).returncode:
                raise WorkflowRunError("merged delivery is no longer on the integration branch")
    if "executor" in proof:
        current = _acceptance(
            task, task_id, workflow_id, env, dispatch_id, verified=True, live=False
        )
        if current != record.get("acceptance") or current["decision"] != "verified":
            raise WorkflowRunError("stale accepted delivery")


def _deliver_and_gate(
    task_id: str,
    task: Mapping[str, Any],
    normalized: Mapping[str, Any],
    controller: _StateController,
    env: Mapping[str, str],
    repo_root: Path,
    runner: TaskRunner,
    cancel_event: threading.Event,
    auto: _AutoAnswer,
    prompt: bytes,
    dispatch_id: str,
    *,
    round_number: int = 0,
) -> tuple[str, str | None]:
    """Deliver, gate, fix and merge one task (spec 5.1-5.4).

    Returns the same ``(state, path)`` shape as :func:`_run_verification`.
    """

    config = _task_gate_config(normalized, task)
    state_directory = queue_directory(env, repo_root)
    store = EvidenceStore(state_directory)
    log = GateRunLog(state_directory)
    slot_dir = state_directory / "gate-slots"
    workflow_id = str(controller.state["workflowId"])
    max_fix_rounds = int(task.get("maxFixRounds") or 0)
    merge = task.get("merge") is True
    evidence_path = str(store.path)

    production = isinstance(runner, _ProductionRunner) or bool(
        task.get("expect") or task.get("requireVerification") or task.get("strictIdentity")
    )
    while True:
        current = controller.state["tasks"][task_id]
        prior = current.get("deliveryInput") or {}
        proof = _delivery_input(
            task, task_id, workflow_id, env, dispatch_id, config, production=production
        )
        if prior.get("dispatchId") == dispatch_id:
            if prior != proof:
                raise WorkflowRunError("executor artifacts or delivery changed before recovery")
            if current.get("deliverySha"):
                tree = Path(load_worktree_metadata(env, dispatch_id).path)
                if (
                    _run_git(["rev-parse", "HEAD"], cwd=tree).stdout.decode().strip()
                    != current["deliverySha"]
                ):
                    raise WorkflowRunError("delivery tip moved before recovery")
        else:
            _update_task(
                controller,
                task_id,
                {"deliveryInput": proof, "deliverySha": None, "mergeState": None},
            )
        delivery = deliver(env, dispatch_id)
        _update_task(controller, task_id, {"deliverySha": delivery.sha})
        if delivery.sha is None:
            if not production:
                return "succeeded", None
            if proof["executor"]["expect"] != "no-change":
                return "verification_failed", None
            # An explicit no-change assertion still needs verification on the base.
            delivery = replace(delivery, sha=load_worktree_metadata(env, dispatch_id).baseSha)
            _update_task(controller, task_id, {"deliverySha": delivery.sha})
            merge = False
        assert delivery.sha is not None
        worktree = Path(load_worktree_metadata(env, dispatch_id).path)
        gate_start_ns = time.monotonic_ns()
        result = run_gates(
            env,
            worktree=worktree,
            config=config,
            kind="quick",
            store=store,
            log=log,
            task_id=task_id,
            dispatch_id=dispatch_id,
            round=round_number,
            slot_dir=slot_dir,
        )
        gate_ms = max(0, (time.monotonic_ns() - gate_start_ns) // 1_000_000)
        if (
            cancel_event.is_set()
            or not result.entry.clean
            or result.entry.tampered
            or result.entry.sha != delivery.sha
            or _run_git(["rev-parse", "HEAD"], cwd=worktree).stdout.decode().strip() != delivery.sha
            or _delivery_input(
                task, task_id, workflow_id, env, dispatch_id, config, production=production
            )
            != proof
        ):
            _record_timing_acceptance(env, dispatch_id, verification_ms=gate_ms, accepted_at=None)
            return "verification_failed", evidence_path
        _append_gate_round(
            controller,
            task_id,
            {
                "round": round_number,
                "dispatchId": dispatch_id,
                "green": result.green,
                "evidencePath": evidence_path,
                "exitCodes": [int(record.get("exitCode", -1)) for record in result.entry.commands],
            },
        )
        if not result.green:
            _record_timing_acceptance(env, dispatch_id, verification_ms=gate_ms, accepted_at=None)
            if round_number >= max_fix_rounds:
                return "verification_failed", evidence_path
            round_number += 1
            outcome = _dispatch_fix(
                task_id,
                task,
                controller,
                env,
                repo_root,
                runner,
                cancel_event,
                auto,
                prompt,
                dispatch_id,
                result.output_tail,
            )
            if outcome.status != "succeeded" or outcome.exit_code != 0:
                return _fix_outcome_state(outcome)
            dispatch_id = outcome.dispatch_id
            continue
        if production:
            accepted = _acceptance(
                task, task_id, workflow_id, env, dispatch_id, verified=True, live=False
            )
            if accepted["decision"] != "verified" or accepted != {
                **proof["executor"],
                "decision": "verified",
            }:
                _record_timing_acceptance(
                    env, dispatch_id, verification_ms=gate_ms, accepted_at=None
                )
                return "verification_failed", evidence_path
            _update_task(controller, task_id, {"acceptance": accepted})
        if not merge:
            _record_timing_acceptance(
                env, dispatch_id, verification_ms=gate_ms, accepted_at=datetime.now(UTC)
            )
            return "verified", evidence_path

        _record_timing_acceptance(env, dispatch_id, verification_ms=gate_ms, accepted_at=None)
        delivery_sha = delivery.sha
        # Persist the merge phase before calling it: a crash between the gate
        # and the merge must resume without a second merge commit.
        _update_task(
            controller,
            task_id,
            {
                "mergeState": {
                    "status": "merging",
                    "deliverySha": delivery_sha,
                    "round": round_number,
                }
            },
        )
        resume = _merge_state_in_progress(env, repo_root, task_id)
        merge_start_ns = time.monotonic_ns()
        merge_outcome = merge_task(
            env,
            repo_root,
            queue_id=workflow_id,
            task_id=task_id,
            branch=delivery.branch,
            delivery_sha=delivery_sha,
            config=config,
            store=store,
            log=log,
            dispatch_id=dispatch_id,
            resume=resume,
        )
        merge_ms = max(0, (time.monotonic_ns() - merge_start_ns) // 1_000_000)
        if merge_outcome.status == "merged":
            _update_task(
                controller,
                task_id,
                {
                    "mergeState": {
                        "status": "merged",
                        "mergedSha": merge_outcome.merged_sha,
                        "tipSha": merge_outcome.tip_sha,
                        "deliverySha": delivery_sha,
                    }
                },
            )
            _check_delivery(
                task,
                controller.state["tasks"][task_id],
                task_id,
                workflow_id,
                env,
                normalized,
                repo_root,
                production=production,
            )
            _record_timing_acceptance(
                env, dispatch_id, verification_ms=merge_ms, accepted_at=datetime.now(UTC)
            )
            return "merged", evidence_path
        _record_timing_acceptance(env, dispatch_id, verification_ms=merge_ms, accepted_at=None)
        if merge_outcome.status in {"conflict", "red"}:
            if round_number >= max_fix_rounds:
                _update_task(
                    controller,
                    task_id,
                    {
                        "mergeState": {
                            "status": merge_outcome.status,
                            "detail": merge_outcome.detail,
                            "deliverySha": delivery_sha,
                        }
                    },
                )
                return "verification_failed", evidence_path
            if merge_outcome.status == "conflict":
                fix_output = (
                    f"The integration branch is at {merge_outcome.tip_sha}. "
                    "Merge it into the task branch, resolve every conflict, and commit "
                    "nothing yourself; the runtime makes the commit."
                )
            else:
                fix_output = merge_outcome.detail
            round_number += 1
            outcome = _dispatch_fix(
                task_id,
                task,
                controller,
                env,
                repo_root,
                runner,
                cancel_event,
                auto,
                prompt,
                dispatch_id,
                fix_output,
            )
            if outcome.status != "succeeded" or outcome.exit_code != 0:
                return _fix_outcome_state(outcome)
            dispatch_id = outcome.dispatch_id
            continue
        # ``refused`` and ``base_red`` cannot be repaired by a fix round.
        _update_task(
            controller,
            task_id,
            {
                "mergeState": {
                    "status": merge_outcome.status,
                    "detail": merge_outcome.detail,
                    "deliverySha": delivery_sha,
                }
            },
        )
        return "verification_failed", evidence_path


def _return_worktree_ownership(env: Mapping[str, str], dispatch_id: str) -> str:
    """Hand a dead fix dispatch's worktree claim back to the first dispatch.

    ``adopt_worktree`` rewrites both dispatch records to name the fix dispatch
    as owner. When that fix dispatch dies without delivering anything, the
    recovery fix round must adopt the worktree from the dispatch that created
    it, so the stale claim is rolled back under the repository lock.
    """

    metadata = load_worktree_metadata(env, dispatch_id)
    root_dispatch = metadata.dispatchId
    if metadata.ownerDispatchId == root_dispatch:
        return root_dispatch
    with RepositoryLock(env, Path(metadata.repositoryCommonDir)):
        source_record = _run_store(env, dispatch_id).artifact("workspace.json")
        root_record = _run_store(env, root_dispatch).artifact("workspace.json")
        live = _load_workspace_metadata(source_record)
        if live.ownerDispatchId != dispatch_id:
            return live.dispatchId
        restored = replace(live, ownerDispatchId=live.dispatchId)
        atomic_write_json(root_record, restored.to_dict())
        atomic_write_json(source_record, restored.to_dict())
    return restored.dispatchId


def _probe_gate(
    task_id: str,
    task: Mapping[str, Any],
    normalized: Mapping[str, Any],
    env: Mapping[str, str],
    repo_root: Path,
    dispatch_id: str,
    round_number: int,
) -> GateResult:
    """Gate a worktree once to recover the real failure output for a fix round.

    The probe result is diagnostic only: it is never appended to the task's
    ``gateRounds``, because the round's verdict is the gate that runs after
    the fix. It does leave an evidence entry for the pre-fix sha, which a red
    row is expected to carry.
    """

    state_directory = queue_directory(env, repo_root)
    worktree = Path(load_worktree_metadata(env, dispatch_id).path)
    return run_gates(
        env,
        worktree=worktree,
        config=_task_gate_config(normalized, task),
        kind="quick",
        store=EvidenceStore(state_directory),
        log=GateRunLog(state_directory),
        task_id=task_id,
        dispatch_id=dispatch_id,
        round=round_number,
        slot_dir=state_directory / "gate-slots",
    )


def _resume_interrupted_fix_round(
    task_id: str,
    task: Mapping[str, Any],
    normalized: Mapping[str, Any],
    controller: _StateController,
    env: Mapping[str, str],
    repo_root: Path,
    runner: TaskRunner,
    cancel_event: threading.Event,
    auto: _AutoAnswer,
    prompt: bytes,
    interrupted: Mapping[str, Any],
    *,
    round_number: int,
    delivery_sha: Any,
) -> tuple[str, str | None]:
    """Continue a task whose fix dispatch died mid-round.

    The interrupted attempt is recorded as cancelled, then the round it was
    fixing is finished: the worktree it owned is delivered and gated as the
    next round, with a further fix dispatched only when that gate is red. If
    the fix delivered nothing there is no new work to gate, so the failing
    gate is re-run for its output and a replacement fix round is dispatched.
    """

    dispatch_id = str(interrupted["dispatchId"])

    def mark_cancelled(state: dict[str, Any]) -> None:
        state["tasks"][task_id]["attempts"][-1].update(
            {"status": "cancelled", "exitCode": 130, "finishedAt": utc_now()}
        )

    controller.mutate(mark_cancelled)
    max_fix_rounds = int(task.get("maxFixRounds") or 0)
    if round_number > max_fix_rounds:
        return "verification_failed", str(EvidenceStore(queue_directory(env, repo_root)).path)

    delivery = deliver(env, dispatch_id)
    if delivery.sha is not None and delivery.sha != delivery_sha:
        # The interrupted fix delivered work: gate it as the round it was fixing.
        return _deliver_and_gate(
            task_id,
            task,
            normalized,
            controller,
            env,
            repo_root,
            runner,
            cancel_event,
            auto,
            prompt,
            dispatch_id,
            round_number=round_number,
        )

    # The interrupted fix delivered nothing, so its round has no work to gate.
    # Re-run the failing gate for real output, then replace the dead fix round.
    probe_start_ns = time.monotonic_ns()
    result = _probe_gate(task_id, task, normalized, env, repo_root, dispatch_id, round_number)
    probe_ms = max(0, (time.monotonic_ns() - probe_start_ns) // 1_000_000)
    _record_timing_acceptance(env, dispatch_id, verification_ms=probe_ms, accepted_at=None)
    if result.green:
        return _deliver_and_gate(
            task_id,
            task,
            normalized,
            controller,
            env,
            repo_root,
            runner,
            cancel_event,
            auto,
            prompt,
            dispatch_id,
            round_number=round_number,
        )
    adopt_from = _return_worktree_ownership(env, dispatch_id)
    outcome = _dispatch_fix(
        task_id,
        task,
        controller,
        env,
        repo_root,
        runner,
        cancel_event,
        auto,
        prompt,
        adopt_from,
        result.output_tail,
    )
    if outcome.status != "succeeded" or outcome.exit_code != 0:
        return _fix_outcome_state(outcome)
    return _deliver_and_gate(
        task_id,
        task,
        normalized,
        controller,
        env,
        repo_root,
        runner,
        cancel_event,
        auto,
        prompt,
        outcome.dispatch_id,
        round_number=round_number,
    )


def _resume_delivery(
    task_id: str,
    task: Mapping[str, Any],
    normalized: Mapping[str, Any],
    controller: _StateController,
    env: Mapping[str, str],
    repo_root: Path,
    runner: TaskRunner,
    cancel_event: threading.Event,
    auto: _AutoAnswer,
    prompt: bytes,
) -> tuple[str, str | None] | None:
    """Continue a task whose executor already succeeded before a scheduler death."""

    with controller.lock:
        record = controller.state["tasks"][task_id]
        merge_state = record.get("mergeState") or {}
        attempts = list(record.get("attempts") or [])
        rounds = list(record.get("gateRounds") or [])
        verification_path = record.get("verificationPath")
        delivery_sha = record.get("deliverySha")
        interrupted = _interrupted_fix_attempt(record, env)
    if isinstance(merge_state, Mapping) and merge_state.get("status") == "merged":
        _check_delivery(
            task,
            record,
            task_id,
            controller.state["workflowId"],
            env,
            normalized,
            repo_root,
            production=isinstance(runner, _ProductionRunner),
        )
        return "merged", verification_path
    if not attempts:
        return None
    latest = attempts[-1]
    round_number = int(rounds[-1].get("round") or 0) if rounds else 0
    if interrupted is not None:
        if isinstance(runner, _ProductionRunner):
            # Never turn an unconfirmed executor exit into a delivery.
            return "verification_failed", None
        return _resume_interrupted_fix_round(
            task_id,
            task,
            normalized,
            controller,
            env,
            repo_root,
            runner,
            cancel_event,
            auto,
            prompt,
            interrupted,
            round_number=round_number + 1,
            delivery_sha=delivery_sha,
        )
    if latest.get("status") != "succeeded" or int(latest.get("exitCode", 1)) != 0:
        return None
    return _deliver_and_gate(
        task_id,
        task,
        normalized,
        controller,
        env,
        repo_root,
        runner,
        cancel_event,
        auto,
        prompt,
        str(latest["dispatchId"]),
        round_number=round_number,
    )


def _artifact_hash(path: Path) -> str:
    if path.is_symlink() or not path.is_file():
        raise WorkflowRunError("missing or unsafe task artifact")
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _acceptance(
    task: Mapping[str, Any],
    task_id: str,
    workflow_id: str,
    env: Mapping[str, str],
    dispatch_id: str,
    *,
    verified: bool = False,
    live: bool = True,
) -> dict[str, Any]:
    run = state_root(env) / "runs" / dispatch_id
    if run.is_symlink() or (run / "result.json").is_symlink():
        raise WorkflowRunError("unsafe run path")
    result = _load_json(run / "result.json")
    if (result.get("dispatchId"), result.get("taskId"), result.get("workflowId")) != (
        dispatch_id,
        task_id,
        workflow_id,
    ):
        raise WorkflowRunError("cross-attempt task result")
    from .result import completed

    if not completed(run, 0):
        raise WorkflowRunError("missing wrapper completion")
    facts = read_evidence(run, result)
    expected = task.get("expect", "change" if task["mode"] == "write" else "answer")
    if (
        not facts
        or facts["persistence"] == "failed"
        or facts["expected"] != expected
        or facts["strictIdentity"] != task.get("strictIdentity", False)
    ):
        raise WorkflowRunError("missing task evidence or policy mismatch")
    outputs = {name: _artifact_hash(run / name) for name in ("stdout.log", "stderr.log")}
    for channel in ("stdout", "stderr"):
        if (
            outputs[channel + ".log"] != result["output"][channel]["sha256"]
            or (run / (channel + ".log")).stat().st_size != result["output"][channel]["bytes"]
        ):
            raise WorkflowRunError("output changed since dispatch")
    answer = (run / "stdout.log").read_bytes()
    decision = verdict(
        result,
        facts,
        answer=answer,
        verified=True if verified else None,
        require_check=task.get("requireVerification", False),
    )
    if expected in ("change", "no-change"):
        patch = run / "changes.patch"
        outputs["changes.patch"] = _artifact_hash(patch)
        outputs["changeset.json"] = _artifact_hash(run / "changeset.json")
        changes = _load_json(run / "changeset.json")
        workspace = result["workspace"]
        if (
            changes.get("dispatchId") != dispatch_id
            or workspace["mode"] != "isolated"
            or changes.get("baseSha") != workspace["baseSha"]
            or changes.get("finalSha") != workspace["finalSha"]
            or (patch.stat().st_size > 0) != (expected == "change")
        ):
            raise WorkflowRunError("expected isolated change evidence is missing")
        if live:
            repo = Path(workspace["path"])
            current = _capture_snapshot(repo, workspace["baseSha"], run / "verification.index")[0]
            if (
                hashlib.sha256(current).hexdigest() != outputs["changes.patch"]
                or _run_git(["rev-parse", "HEAD"], cwd=repo).stdout.decode().strip()
                != workspace["finalSha"]
            ):
                raise WorkflowRunError("workspace changed after dispatch")
    return {
        "decision": decision,
        "dispatchId": dispatch_id,
        "policy": POLICY_VERSION,
        "outputs": outputs,
        "result": result_digest(result),
        "expect": expected,
        "strictIdentity": facts["strictIdentity"],
        "evidence": _canonical_digest(facts),
        "verify": _canonical_digest(task.get("verify", [])),
    }


def _check_accepted(
    task: Mapping[str, Any],
    record: Mapping[str, Any],
    task_id: str,
    workflow_id: str,
    env: Mapping[str, str],
) -> None:
    """Reconcile proof with the original producer before resume or handoff."""
    try:
        latest = record["attempts"][-1]
        proof = record.get("acceptance")
        if not isinstance(proof, dict):
            raise WorkflowRunError("missing task proof, reconcile before continuing")
        observed = _acceptance(
            task,
            task_id,
            workflow_id,
            env,
            latest["dispatchId"],
            verified=proof.get("decision") == "verified",
        )
        if record.get("verificationPath"):
            observed["verificationDigest"] = _artifact_hash(Path(record["verificationPath"]))
        route = record.get("route")
        if isinstance(route, Mapping) and route.get("group") and proof["expect"] == "answer":
            from .group_result import group_path, selected_artifact

            group = group_path(env, latest["dispatchId"])
            if (
                record.get("groupResultPath") != str(group)
                or selected_artifact(group)
                != state_root(env) / "runs" / latest["dispatchId"] / "stdout.log"
            ):
                raise WorkflowRunError("queue group answer changed, reconcile before continuing")
        if observed != proof:
            raise WorkflowRunError("task evidence changed, reconcile before continuing")
    except (OSError, ValueError, TypeError, KeyError, IndexError, WorkspaceError) as exc:
        raise WorkflowRunError("cannot confirm task evidence, reconcile before continuing") from exc


def _finish_executor_success(
    task_id: str,
    task: Mapping[str, Any],
    normalized: Mapping[str, Any],
    controller: _StateController,
    env: Mapping[str, str],
    repo_root: Path,
    runner: TaskRunner,
    cancel_event: threading.Event,
    auto: _AutoAnswer,
    prompt: bytes,
    outcome: AttemptOutcome,
) -> tuple[str, str | None]:
    # Production runners must supply complete, local, dispatch-bound evidence.
    # An injected TaskRunner owns its own process and artifact contract.
    production = isinstance(runner, _ProductionRunner) or bool(
        task.get("expect") or task.get("requireVerification") or task.get("strictIdentity")
    )

    def evidence(verified: bool = False) -> dict[str, Any]:
        return _acceptance(
            task,
            task_id,
            controller.state["workflowId"],
            env,
            outcome.dispatch_id,
            verified=verified,
        )

    try:
        before = evidence() if production else {}
        if production and before["decision"] not in {"usable", "needs-verification", "recorded"}:
            return "failed", None
        if _task_uses_delivery(task):
            return _deliver_and_gate(
                task_id,
                task,
                normalized,
                controller,
                env,
                repo_root,
                runner,
                cancel_event,
                auto,
                prompt,
                outcome.dispatch_id,
            )
        verify_commands = bool(task["verify"])
        verify_start_ns = time.monotonic_ns() if verify_commands else 0
        status, path = _run_verification(task_id, task, outcome, controller.directory, env)
        verify_ms = (
            max(0, (time.monotonic_ns() - verify_start_ns) // 1_000_000) if verify_commands else 0
        )
        if not production or status not in TERMINAL_SUCCESS:
            if verify_commands or status in TERMINAL_SUCCESS:
                _record_timing_acceptance(
                    env,
                    outcome.dispatch_id,
                    verification_ms=verify_ms if verify_commands else None,
                    accepted_at=datetime.now(UTC) if status in TERMINAL_SUCCESS else None,
                )
            return status, path
        after = evidence(status == "verified")
        if {**before, "decision": after["decision"]} != after or after["decision"] not in {
            "usable",
            "verified",
            "recorded",
        }:
            if verify_commands:
                _record_timing_acceptance(
                    env, outcome.dispatch_id, verification_ms=verify_ms, accepted_at=None
                )
            return "verification_failed", path
        if path:
            after["verificationDigest"] = _artifact_hash(Path(path))

        def accept(state: dict[str, Any]) -> None:
            state["tasks"][task_id]["acceptance"] = after

        controller.mutate(accept)
        _record_timing_acceptance(
            env,
            outcome.dispatch_id,
            verification_ms=verify_ms if verify_commands else None,
            accepted_at=datetime.now(UTC),
        )
        return status, path
    except WorkflowRunError, ValueError, KeyError, TypeError, OSError, WorkspaceError:
        return "verification_failed", None


def _execute_task(
    task_id: str,
    normalized: Mapping[str, Any],
    controller: _StateController,
    env: Mapping[str, str],
    repo_root: Path,
    runner: TaskRunner,
    cancel_event: threading.Event,
    auto: _AutoAnswer,
) -> tuple[str, str | None]:
    task = normalized["tasks"][task_id]
    if isinstance(runner, _ProductionRunner):
        for dep in task["dependsOn"]:
            record = controller.state["tasks"][dep]
            producer = record if "mode" in record else normalized["tasks"][dep]
            if _task_uses_delivery(producer):
                _check_delivery(
                    producer,
                    record,
                    dep,
                    controller.state["workflowId"],
                    env,
                    normalized,
                    repo_root,
                )
            else:
                _check_accepted(producer, record, dep, controller.state["workflowId"], env)
                if record["acceptance"]["decision"] == "recorded":
                    raise WorkflowRunError("transport cannot satisfy a dependency")
    prompt = _compose_prompt(controller.directory, controller.state, normalized, task_id, env)
    if _task_uses_delivery(task):
        resumed = _resume_delivery(
            task_id,
            task,
            normalized,
            controller,
            env,
            repo_root,
            runner,
            cancel_event,
            auto,
            prompt,
        )
        if resumed is not None:
            return resumed
    with controller.lock:
        first_attempt = len(controller.state["tasks"][task_id]["attempts"]) + 1
        reentry_dispatch: str | None = (
            controller.state["tasks"][task_id].get("pausedDispatchId") or None
        )
        controller.state["tasks"][task_id]["pausedDispatchId"] = None
    attempt_in_run = 0
    resume_runner = getattr(runner, "resume", None)
    outcome: AttemptOutcome | None = None
    dispatch_id = str(uuid.uuid4())
    while True:
        if reentry_dispatch is not None:
            # A previous scheduler died while this dispatch waited on asks;
            # re-enter the wait loop instead of dispatching fresh.
            dispatch_id = reentry_dispatch
            reentry_dispatch = None
            outcome = AttemptOutcome(dispatch_id, "paused", 75)
        else:
            attempt_in_run += 1
            attempt = first_attempt + attempt_in_run - 1
            started_at = utc_now()
            launch_task: Mapping[str, Any] = task
            if _task_uses_delivery(task) and task["mode"] == "write":
                base_sha = _task_base_sha(controller, env, repo_root)
                if base_sha:
                    launch_task = dict(task)
                    launch_task["base"] = base_sha
            existing_queued_at = env.get("PITWALL_AGENTS_QUEUED_AT")
            queued_at = (
                existing_queued_at if attempt_in_run == 1 and existing_queued_at else started_at
            )
            attempt_env = {**env, "PITWALL_AGENTS_QUEUED_AT": queued_at}
            if task.get("policy") is not None and not cancel_event.is_set():
                attempt_env = _prepare_task_policy_env(
                    attempt_env,
                    task["policy"],
                    scope_key_str=_controller_policy_scope_key(controller, task_id),
                )

            def started(
                state: dict[str, Any],
                attempt: int = attempt,
                dispatch_id: str = dispatch_id,
                started_at: str = started_at,
            ) -> None:
                state["tasks"][task_id]["state"] = "running"
                state["tasks"][task_id]["attempts"].append(
                    {
                        "attempt": attempt,
                        "dispatchId": dispatch_id,
                        "status": "running",
                        "startedAt": started_at,
                        "finishedAt": None,
                    }
                )

            controller.mutate(started)
            if cancel_event.is_set():
                outcome = AttemptOutcome(dispatch_id, "cancelled", 130)
            else:
                outcome = _run_answering(
                    task,
                    task_id,
                    dispatch_id,
                    controller,
                    env,
                    auto,
                    functools.partial(
                        runner,
                        task_id,
                        launch_task,
                        prompt,
                        attempt,
                        dispatch_id,
                        controller.state["workflowId"],
                        controller.directory,
                        attempt_env,
                        repo_root,
                    ),
                )

            _record_attempt_outcome(controller, task_id, outcome)
            if cancel_event.is_set() or outcome.status == "cancelled":
                return "cancelled", None
            if outcome.status == "succeeded" and outcome.exit_code == 0:
                return _finish_executor_success(
                    task_id,
                    task,
                    normalized,
                    controller,
                    env,
                    repo_root,
                    runner,
                    cancel_event,
                    auto,
                    prompt,
                    outcome,
                )
            if outcome.status != "paused":
                if not _should_retry(task, outcome, attempt):
                    return ("timed_out" if outcome.status == "timed_out" else "failed"), None
                if cancel_event.wait(float(task["retry"]["backoffSeconds"])):
                    return "cancelled", None
                dispatch_id = str(uuid.uuid4())
                continue

        # The attempt paused on one or more asks: wait for them to resolve, then
        # resume the same dispatch id as a new attempt record.
        if resume_runner is None:

            def paused_error(state: dict[str, Any], task_id: str = task_id) -> None:
                state["tasks"][task_id]["error"] = "runner cannot resume paused dispatches"

            controller.mutate(paused_error)
            return "failed", None
        resumes = 0
        max_resumes = int(task.get("maxAsks") or DEFAULT_MAX_ASKS)
        while outcome is not None and outcome.status == "paused":
            if resumes >= max_resumes:
                # Every resume answers at least one ask, so a dispatch that pauses
                # more often than it may ask is looping; stop instead of dispatching forever.
                def resume_bound_error(
                    state: dict[str, Any], task_id: str = task_id, resumes: int = resumes
                ) -> None:
                    state["tasks"][task_id]["error"] = (
                        f"dispatch paused again after {resumes} resumes, the task's maxAsks bound"
                    )

                controller.mutate(resume_bound_error)
                return "failed", None
            if (
                _wait_for_answers(
                    task_id,
                    dispatch_id,
                    controller,
                    env,
                    cancel_event,
                    auto,
                    task_policy=task.get("policy"),
                )
                == "cancelled"
            ):
                return "cancelled", None
            resumes += 1
            attempt_in_run += 1
            attempt = first_attempt + attempt_in_run - 1
            started_at = utc_now()
            resume_env = {**env, "PITWALL_AGENTS_QUEUED_AT": started_at}
            if task.get("policy") is not None and not cancel_event.is_set():
                resume_env = _prepare_task_policy_env(
                    resume_env,
                    task["policy"],
                    scope_key_str=_controller_policy_scope_key(controller, task_id),
                )

            def resumed_started(
                state: dict[str, Any],
                attempt: int = attempt,
                dispatch_id: str = dispatch_id,
                started_at: str = started_at,
            ) -> None:
                state["tasks"][task_id]["state"] = "running"
                state["tasks"][task_id]["attempts"].append(
                    {
                        "attempt": attempt,
                        "dispatchId": dispatch_id,
                        "status": "running",
                        "resumed": True,
                        "startedAt": started_at,
                        "finishedAt": None,
                    }
                )

            controller.mutate(resumed_started)
            outcome = _run_answering(
                task,
                task_id,
                dispatch_id,
                controller,
                env,
                auto,
                functools.partial(
                    resume_runner,
                    task_id,
                    task,
                    attempt,
                    dispatch_id,
                    controller.state["workflowId"],
                    controller.directory,
                    resume_env,
                    repo_root,
                ),
            )

            _record_attempt_outcome(controller, task_id, outcome)
            if cancel_event.is_set() or outcome.status == "cancelled":
                return "cancelled", None
            if outcome.status == "succeeded" and outcome.exit_code == 0:
                return _finish_executor_success(
                    task_id,
                    task,
                    normalized,
                    controller,
                    env,
                    repo_root,
                    runner,
                    cancel_event,
                    auto,
                    prompt,
                    outcome,
                )
        if outcome is not None and outcome.status == "paused":
            continue
        if not _should_retry(task, outcome, attempt):
            return ("timed_out" if outcome.status == "timed_out" else "failed"), None
        if cancel_event.wait(float(task["retry"]["backoffSeconds"])):
            return "cancelled", None
        dispatch_id = str(uuid.uuid4())


def _mark_dependency_states(
    state: dict[str, Any], normalized: Mapping[str, Any], fail_fast_triggered: bool
) -> None:
    changed = True
    while changed:
        changed = False
        for task_id, task in normalized["tasks"].items():
            record = state["tasks"][task_id]
            if record["state"] not in {"pending", "ready"}:
                continue
            deps = [state["tasks"][dep]["state"] for dep in task["dependsOn"]]
            if any(dep in TERMINAL_FAILURE for dep in deps):
                record["state"] = "blocked"
                changed = True
            elif fail_fast_triggered:
                record["state"] = "skipped"
                changed = True
            elif all(dep in TERMINAL_SUCCESS for dep in deps):
                if record["state"] != "ready":
                    record["state"] = "ready"
                    changed = True


def _run_state_machine(
    normalized: Mapping[str, Any],
    controller: _StateController,
    env: Mapping[str, str],
    repo_root: Path,
    runner: TaskRunner,
    registry: Mapping[str, Any],
    *,
    resume_digest: str | None = None,
) -> dict[str, Any]:
    cancel_event = threading.Event()
    production = runner if isinstance(runner, _ProductionRunner) else None
    auto = _auto_answer(normalized, env, registry)

    def request_cancel(_signum: int, _frame: Any) -> None:
        cancel_event.set()
        if production is not None:
            production.cancel_active()

    old_handlers: dict[int, Any] = {}
    runner_lease = _WorkflowFileLock(controller.directory, "runner.lock", nonblocking=True)
    if not runner_lease.acquire():
        raise WorkflowRunError("workflow already has an active scheduler")
    try:
        if resume_digest is None:
            controller.write()
        else:
            # A competing resume can finish after our first read but before
            # we acquire the lease. Never publish a reset over its attempts
            # or over a cancellation received while validating our snapshot.
            path = controller.directory / "state.json"
            with _WorkflowFileLock(controller.directory, "state.lock"):
                if _canonical_digest(_load_json(path)) != resume_digest:
                    raise WorkflowRunError(
                        "workflow state changed during resume; reload before retrying"
                    )
                controller.state["updatedAt"] = utc_now()
                atomic_write_json(path, controller.state)
        if threading.current_thread() is threading.main_thread():
            for signum in (signal.SIGINT, signal.SIGTERM):
                old_handlers[signum] = signal.getsignal(signum)
                signal.signal(signum, request_cancel)

        def initialize(state: dict[str, Any]) -> None:
            state.update(
                {"status": "running", "runnerPid": os.getpid(), "cancellationRequested": False}
            )

        controller.mutate(initialize)
        if _run_uses_merge(normalized):
            pinned = controller.state.get("baseSha")
            if not isinstance(pinned, str) or not pinned:
                pinned = (
                    _run_git(["rev-parse", "HEAD"], cwd=repo_root)
                    .stdout.decode("utf-8", errors="replace")
                    .strip()
                )

                def pin(state: dict[str, Any], base: str = pinned) -> None:
                    state["baseSha"] = base

                controller.mutate(pin)
            ensure_integration(
                env,
                repo_root,
                queue_id=str(controller.state["workflowId"]),
                base_sha=str(pinned),
            )
    except BaseException:
        for restore_signum, handler in old_handlers.items():
            signal.signal(restore_signum, handler)
        runner_lease.release()
        raise
    futures: dict[Future[tuple[str, str | None]], tuple[str, str]] = {}
    harness_active: dict[str, int] = {}
    ready_at: dict[str, str] = {}
    failure_triggered = False
    maximum = normalized["defaults"]["maxConcurrency"]
    try:
        with ThreadPoolExecutor(
            max_workers=maximum, thread_name_prefix="pitwall-agents-workflow"
        ) as executor:
            while True:
                if controller.state.get("cancellationRequested"):
                    request_cancel(signal.SIGINT, None)
                with controller.lock:
                    _mark_dependency_states(controller.state, normalized, failure_triggered)
                    running_ids = {task_id for task_id, _harness in futures.values()}
                    ready = [
                        task_id
                        for task_id, record in controller.state["tasks"].items()
                        if record["state"] == "ready" and task_id not in running_ids
                    ]
                for task_id in ready:
                    ready_at.setdefault(task_id, utc_now())
                for task_id in ready:
                    if cancel_event.is_set() or len(futures) >= maximum:
                        break
                    harness = normalized["tasks"][task_id]["route"]["provider"]
                    harness_limit = normalized["defaults"]["providerConcurrency"].get(
                        harness, maximum
                    )
                    if harness_active.get(harness, 0) >= harness_limit:
                        continue
                    task_env = {**env, "PITWALL_AGENTS_QUEUED_AT": ready_at.pop(task_id, utc_now())}
                    future = executor.submit(
                        _execute_task,
                        task_id,
                        normalized,
                        controller,
                        task_env,
                        repo_root,
                        runner,
                        cancel_event,
                        auto,
                    )
                    futures[future] = (task_id, harness)
                    harness_active[harness] = harness_active.get(harness, 0) + 1
                if not futures:
                    with controller.lock:
                        unfinished = [
                            record
                            for record in controller.state["tasks"].values()
                            if record["state"] not in TERMINAL_STATES
                        ]
                    if not unfinished or cancel_event.is_set():
                        break
                    raise WorkflowRunError("workflow scheduler made no progress")
                completed, _ = wait(tuple(futures), return_when=FIRST_COMPLETED)
                for future in completed:
                    task_id, harness = futures.pop(future)
                    harness_active[harness] -= 1
                    try:
                        task_state, verification_path = future.result()
                    except Exception as exc:  # reason: recorded as a task failure; run continues
                        task_state, verification_path = "failed", None

                        def record_error(
                            state: dict[str, Any], task_id: str = task_id, message: str = str(exc)
                        ) -> None:
                            state["tasks"][task_id]["error"] = message

                        controller.mutate(record_error)

                    def complete(
                        state: dict[str, Any],
                        task_id: str = task_id,
                        task_state: str = task_state,
                        verification_path: str | None = verification_path,
                    ) -> None:
                        state["tasks"][task_id]["state"] = task_state
                        state["tasks"][task_id]["verificationPath"] = verification_path
                        state["tasks"][task_id]["finishedAt"] = utc_now()

                    controller.mutate(complete)
                    if task_state in {"failed", "timed_out", "cancelled", "verification_failed"}:
                        failure_triggered = normalized["defaults"]["failurePolicy"] == "fail-fast"
                if cancel_event.is_set() and production is not None:
                    production.cancel_active()
        with controller.lock:
            if cancel_event.is_set():
                for record in controller.state["tasks"].values():
                    if record["state"] in {"pending", "ready", "running", "waiting_for_answer"}:
                        record["state"] = "cancelled"
                overall = "cancelled"
            elif all(
                record["state"] in TERMINAL_SUCCESS for record in controller.state["tasks"].values()
            ):
                overall = "succeeded"
            else:
                overall = "failed"
            controller.state.update(
                {
                    "status": overall,
                    "runnerPid": None,
                    "finishedAt": utc_now(),
                    "resumeCommand": (
                        f"pitwall agents workflow resume {controller.state['workflowId']} "
                        f"--host {controller.state['host']}"
                    ),
                }
            )
            controller.write()
        snapshot: dict[str, Any] = json.loads(json.dumps(controller.state))
        return snapshot
    finally:
        for restore_signum, handler in old_handlers.items():
            signal.signal(restore_signum, handler)
        runner_lease.release()


def _initial_state(
    workflow_id: str,
    normalized: Mapping[str, Any],
    source_path: Path,
    repo_root: Path,
    registry: Mapping[str, Any],
    host: str,
    prompt_snapshots: Mapping[str, str],
    warnings: list[str],
) -> dict[str, Any]:
    created = utc_now()
    task_records: dict[str, dict[str, Any]] = {}
    for task_id, task in normalized["tasks"].items():
        record: dict[str, Any] = {
            "state": "pending",
            "attempts": [],
            "verificationPath": None,
            "finishedAt": None,
        }
        if _task_uses_delivery(task):
            record.update({"deliverySha": None, "gateRounds": [], "mergeState": None})
        task_records[task_id] = record
    value: dict[str, Any] = {
        "schemaVersion": 1,
        "workflowId": workflow_id,
        "name": normalized["name"],
        "workflowDigest": workflow_digest(normalized),
        "registryDigest": _canonical_digest(registry),
        "host": host,
        "sourcePath": str(source_path.resolve()),
        "repoRoot": str(repo_root.resolve()),
        "gitCommonDir": _git_common_dir(repo_root),
        "status": "created",
        "createdAt": created,
        "updatedAt": created,
        "finishedAt": None,
        "runnerPid": None,
        "cancellationRequested": False,
        "warnings": list(warnings),
        "promptSnapshots": dict(prompt_snapshots),
        "tasks": task_records,
    }
    if _run_uses_merge(normalized):
        value["baseSha"] = None
    return value


def run_workflow(
    path: Path,
    *,
    host: str,
    repo_root: Path,
    env: Mapping[str, str],
    registry: Mapping[str, Any],
    runner: TaskRunner | None = None,
) -> dict[str, Any]:
    source_path = Path(path).resolve()
    normalized = load_workflow(source_path, repo_root=repo_root, registry=registry, host=host)
    _validate_named_routes(normalized, env=env, registry=registry)
    raw_source = json.loads(source_path.read_text(encoding="utf-8"))
    _validated, warnings = validate_workflow(
        raw_source,
        source_path=source_path,
        repo_root=repo_root,
        registry=registry,
        host=host,
    )
    workflow_id = str(uuid.uuid4())
    directory = _workflow_root(env) / workflow_id
    ensure_private_directory(directory)
    prompt_snapshots = _snapshot_prompts(normalized, source_path, directory)
    atomic_write_json(directory / "workflow.json", normalized)
    state = _initial_state(
        workflow_id, normalized, source_path, repo_root, registry, host, prompt_snapshots, warnings
    )
    controller = _StateController(directory, state)
    selected_runner: TaskRunner = runner or _ProductionRunner(registry, env)
    return _run_state_machine(
        normalized, controller, env, Path(repo_root).resolve(), selected_runner, registry
    )


def resume_workflow(
    workflow_id: str,
    *,
    repo_root: Path,
    env: Mapping[str, str],
    registry: Mapping[str, Any],
    runner: TaskRunner | None = None,
    declared_host: str | None = None,
) -> dict[str, Any]:
    directory = _find_workflow_dir(env, workflow_id)
    normalized = _load_json(directory / "workflow.json")
    state = _load_json(directory / "state.json")
    resume_digest = _canonical_digest(state)
    if declared_host is not None and state.get("host") != declared_host:
        raise WorkflowRunError(
            f"workflow host mismatch: stored {state.get('host')!r}, declared {declared_host!r}"
        )
    try:
        uuid.UUID(str(state.get("workflowId")))
    except (ValueError, TypeError, AttributeError) as exc:
        raise WorkflowRunError("persisted workflow ID is invalid") from exc
    if state.get("workflowId") != directory.name:
        raise WorkflowRunError("persisted workflow ID does not match its state directory")
    if normalized.get("acceptancePolicy") != POLICY_VERSION:
        raise WorkflowRunError(
            "unknown or legacy workflow policy, reconcile retained attempts before resume"
        )
    if state.get("workflowDigest") != workflow_digest(normalized):
        raise WorkflowRunError("workflow digest mismatch; refusing resume")
    if state.get("registryDigest") != _canonical_digest(registry):
        raise WorkflowRunError("harness registry changed; refusing resume")
    if str(Path(repo_root).resolve()) != state.get("repoRoot") or _git_common_dir(
        Path(repo_root)
    ) != state.get("gitCommonDir"):
        raise WorkflowRunError("workflow repository identity mismatch; refusing resume")
    if _runner_active(directory):
        raise WorkflowRunError("workflow is still running; refusing concurrent resume")
    if set(state.get("tasks", {})) != set(normalized.get("tasks", {})):
        raise WorkflowRunError("persisted workflow task set does not match the workflow digest")
    _validate_named_routes(normalized, env=env, registry=registry)
    snapshots = state.get("promptSnapshots", {})
    if not isinstance(snapshots, dict) or set(snapshots) != set(normalized["tasks"]):
        raise WorkflowRunError("persisted prompt snapshot set does not match the workflow")
    for task_id, relative in snapshots.items():
        if task_id not in normalized["tasks"] or not isinstance(relative, str):
            raise WorkflowRunError("persisted prompt snapshot mapping is invalid")
        _contained_file(directory, relative, f"task {task_id} prompt snapshot")
    for task_id, record in state["tasks"].items():
        if not isinstance(record, dict):
            raise WorkflowRunError(f"task {task_id} has invalid persisted state")
        attempts = record.get("attempts")
        if not isinstance(attempts, list):
            raise WorkflowRunError(f"task {task_id} has invalid attempt history")
        for attempt in attempts:
            if not isinstance(attempt, dict):
                raise WorkflowRunError(f"task {task_id} has an invalid attempt record")
            try:
                uuid.UUID(str(attempt.get("dispatchId")))
            except (ValueError, TypeError, AttributeError) as exc:
                raise WorkflowRunError(f"task {task_id} has an invalid dispatch ID") from exc
        if record["state"] in TERMINAL_SUCCESS:
            if not attempts:
                raise WorkflowRunError(f"successful task {task_id} is missing its result artifact")
            latest = attempts[-1]
            expected_result = (
                state_root(env) / "runs" / latest["dispatchId"] / "result.json"
            ).resolve()
            result_path = latest.get("resultPath")
            if (
                not isinstance(result_path, str)
                or Path(result_path).resolve() != expected_result
                or not expected_result.is_file()
            ):
                raise WorkflowRunError(
                    f"successful task {task_id} has an unsafe or missing result artifact"
                )
            result = _load_json(expected_result)
            if (
                result.get("workflowId") != state["workflowId"]
                or result.get("taskId") != task_id
                or result.get("dispatchId") != latest["dispatchId"]
                or result.get("status") != "succeeded"
            ):
                raise WorkflowRunError(f"successful task {task_id} result lineage/status mismatch")
            task = normalized["tasks"][task_id]
            if _task_uses_delivery(task):
                _check_delivery(
                    task,
                    record,
                    task_id,
                    state["workflowId"],
                    env,
                    normalized,
                    Path(repo_root),
                    production=runner is None or isinstance(runner, _ProductionRunner),
                )
            elif runner is None or record.get("acceptance"):
                _check_accepted(task, record, task_id, state["workflowId"], env)
            if normalized["tasks"][task_id]["mode"] == "write":
                workspace = latest.get("workspacePath")
                if normalized["tasks"][task_id]["workspace"] in {"auto", "isolated"} and (
                    not workspace or not Path(workspace).is_dir()
                ):
                    raise WorkflowRunError(
                        f"successful write task {task_id} is missing its retained worktree"
                    )
        elif record["state"] == "running":
            if _task_uses_delivery(normalized["tasks"][task_id]) and (
                _last_attempt_succeeded(record) or _interrupted_fix_attempt(record, env) is not None
            ):
                # The scheduler died after the executor finished but before the
                # delivery/gate/merge phase completed, or in the middle of a fix
                # round whose supervisor is gone. Re-enter that phase; the
                # executor is not dispatched again.
                record["state"] = "pending"
                record["finishedAt"] = None
            else:
                record["state"] = "cancelled"
        elif record["state"] == "waiting_for_answer":
            # A scheduler died mid-wait: keep the paused dispatch and re-enter
            # the wait loop on resume instead of dispatching fresh.
            attempts_list = record["attempts"]
            latest_dispatch = attempts_list[-1]["dispatchId"] if attempts_list else None
            if not latest_dispatch:
                raise WorkflowRunError(f"task {task_id} waits on asks without a dispatch")
            record["state"] = "pending"
            record["pausedDispatchId"] = latest_dispatch
            record["finishedAt"] = None
        elif record["state"] in TERMINAL_FAILURE | {"pending", "ready"}:
            if record["attempts"] and not (
                _task_uses_delivery(normalized["tasks"][task_id])
                and _last_attempt_succeeded(record)
            ):
                prior = record["attempts"][-1]
                if len(record["attempts"]) >= normalized["tasks"][task_id]["retry"][
                    "maxAttempts"
                ] or not replay.can_retry(prior.get("resultPath"), prior.get("dispatchId", "")):
                    raise WorkflowRunError(f"task {task_id} needs reconciliation before replay")
            record["state"] = "pending"
            record["finishedAt"] = None
    state.update(
        {"status": "created", "runnerPid": None, "cancellationRequested": False, "finishedAt": None}
    )
    controller = _StateController(directory, state)
    return _run_state_machine(
        normalized,
        controller,
        env,
        Path(repo_root).resolve(),
        runner or _ProductionRunner(registry, env),
        registry,
        resume_digest=resume_digest,
    )


def list_workflows(env: Mapping[str, str]) -> list[dict[str, Any]]:
    root = _workflow_root(env)
    if not root.is_dir():
        return []
    values: list[dict[str, Any]] = []
    for directory in root.iterdir():
        if not directory.is_dir():
            continue
        try:
            state = _load_json(directory / "state.json")
        except WorkflowRunError:
            state = {
                "workflowId": directory.name,
                "status": "corrupt",
                "name": None,
                "updatedAt": None,
            }
        values.append(state)
    return sorted(values, key=lambda value: str(value.get("updatedAt") or ""), reverse=True)


def show_workflow(env: Mapping[str, str], workflow_id: str) -> dict[str, Any]:
    return _load_json(_find_workflow_dir(env, workflow_id) / "state.json")


def cancel_workflow(env: Mapping[str, str], workflow_id: str) -> dict[str, Any]:
    directory = _find_workflow_dir(env, workflow_id)
    active = _runner_active(directory)
    with _WorkflowFileLock(directory, "state.lock"):
        state = _load_json(directory / "state.json")
        if state.get("status") in TERMINAL_WORKFLOW_STATES and not active:
            return state
        state["cancellationRequested"] = True
        state["updatedAt"] = utc_now()
        atomic_write_json(directory / "state.json", state)
    pid = state.get("runnerPid")
    if active and type(pid) is int and _pid_alive(pid):
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, signal.SIGINT)
    return state
