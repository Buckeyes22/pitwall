"""Controller-locked, crash-conservative cooperative stop admission.

The caller must hold the project controller lock. This module never signals a
PID or equates mailbox acknowledgement/terminal state with child cleanup.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import uuid
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from .mailbox import Mailbox, MailboxError, validate_ack, validate_steer_request
from .managed_channel import STEERABLE_STATES
from .mcp_server import ToolError
from .run_store import TERMINAL_STATES, atomic_write_json, state_root


def _hash(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    ).hexdigest()


def project_stop(
    env: Mapping[str, str],
    root: Path,
    path: Path,
    args: dict[str, Any],
    record: dict[str, Any] | None,
    read: Callable[[Path], dict[str, Any] | None],
) -> dict[str, Any]:
    from .project_control import locked

    dispatch_id = args.get("dispatch_id")
    try:
        if not isinstance(dispatch_id, str) or str(uuid.UUID(dispatch_id)) != dispatch_id:
            raise ValueError
    except ValueError:
        raise ToolError("project stop requires canonical full dispatch UUID") from None
    launch_key = args.get("launch_key")
    if not isinstance(launch_key, str) or not 1 <= len(launch_key) <= 128:
        raise ToolError("project stop requires launch key")
    launch = read(root / (_hash(launch_key) + ".json"))
    if not launch or launch.get("kind") != "dispatch" or launch.get("dispatch_id") != dispatch_id:
        raise ToolError("project stop does not match admitted dispatch")
    run_dir = state_root(env) / "runs" / dispatch_id
    if not run_dir.is_dir():
        raise ToolError("project stop requires correlated run directory")
    with locked(run_dir / "stop-resume-admission"):
        return _project_stop_locked(env, root, path, args, record, read)


def _project_stop_locked(
    env: Mapping[str, str],
    root: Path,
    path: Path,
    args: dict[str, Any],
    record: dict[str, Any] | None,
    read: Callable[[Path], dict[str, Any] | None],
) -> dict[str, Any]:
    """Admit or observe one stop while ownership replacement is excluded."""
    operation = args["operation"]
    allowed = {
        "operation",
        "controller_id",
        "binding_hash",
        "owner",
        "epoch",
        "key",
        "launch_key",
        "dispatch_id",
    }
    if operation == "stop":
        allowed.add("request")
    if set(args) - allowed:
        raise ToolError("invalid project stop fields")
    launch_key, dispatch_id = args.get("launch_key"), args.get("dispatch_id")
    if not isinstance(launch_key, str) or not 1 <= len(launch_key) <= 128:
        raise ToolError("project stop requires launch key")
    try:
        if not isinstance(dispatch_id, str) or str(uuid.UUID(dispatch_id)) != dispatch_id:
            raise ValueError
    except ValueError:
        raise ToolError("project stop requires canonical full dispatch UUID") from None
    launch = read(root / (_hash(launch_key) + ".json"))
    if not launch or launch.get("kind") != "dispatch" or launch.get("dispatch_id") != dispatch_id:
        raise ToolError("project stop does not match admitted dispatch")
    request = args.get("request", {})
    if operation == "stop":
        if not isinstance(request, dict) or set(request) - {"message", "deadline_s"}:
            raise ToolError("invalid project stop request")
        request = {
            "message": request.get("message", "Project controller requested stop"),
            "deadline_s": request.get("deadline_s", 30),
        }
        # Avoid bool-as-int and bound enforcement delay independently of waits.
        if type(request["deadline_s"]) is not int or not 1 <= request["deadline_s"] <= 300:
            raise ToolError("project stop deadline must be 1..300 seconds")
        try:
            validate_steer_request(
                dispatch_id,
                kind="stop",
                message=request["message"],
                requires_ack=True,
                deadline_s=request["deadline_s"],
            )
        except MailboxError as exc:
            raise ToolError(str(exc)) from exc
    correlation = {"launch_key": launch_key, "dispatch_id": dispatch_id}
    request_hash = _hash({**correlation, "request": request})
    if record is not None:
        if record.get("kind") != "stop" or any(record.get(k) != v for k, v in correlation.items()):
            raise ToolError("project stop key conflict")
        if operation == "stop" and record.get("request_hash") != request_hash:
            raise ToolError("project stop key conflict")
    elif operation == "observe_stop":
        return {
            "event": "absent",
            "key": args["key"],
            **correlation,
            "termination_confirmed": False,
        }
    run_dir = state_root(env) / "runs" / dispatch_id
    if record is None:
        run = read(run_dir / "run.json")
        if (
            not run
            or run.get("dispatchId") != dispatch_id
            or run.get("state") not in STEERABLE_STATES | TERMINAL_STATES
        ):
            raise ToolError("project stop requires a correlated steerable run")
        record = {
            "kind": "stop",
            **correlation,
            "request_hash": request_hash,
            "request": request,
            "delivery_id": "project-stop-"
            + _hash([args["controller_id"], args["binding_hash"], args["key"]]),
            "process_identity": run.get("harnessProcess"),
            "supervisor": run.get("supervisor"),
            "attempt": run.get("attempt"),
        }
        # Fence resume before publishing controller intent, all under the shared
        # admission lock. A crash cannot leave a durable stop with resume allowed.
        record["terminal_observation"] = (
            run.get("state") in TERMINAL_STATES
            or run.get("state") == "paused"
            or (run_dir / "control.json").exists()
        )
        atomic_write_json(
            run_dir / "project-stop.json",
            {
                "dispatch_id": dispatch_id,
                "attempt": record["attempt"],
                "key": args["key"],
                "controller_id": args["controller_id"],
                "binding_hash": args["binding_hash"],
                "owner": args["owner"],
                "epoch": args["epoch"],
            },
        )
        atomic_write_json(path, record)
        if record["terminal_observation"]:
            return _observe(run_dir, args["key"], record, read)
        mailbox = Mailbox(run_dir, dispatch_id)

        def journal(stage: str, document: dict[str, Any]) -> None:
            if stage == "sending":
                assert record is not None
                record["steer"] = document
                atomic_write_json(path, record)

        # Preserve the durable intent if publication fails.
        with contextlib.suppress(MailboxError, OSError):
            mailbox.write_steer(
                kind="stop",
                message=request["message"],
                requires_ack=True,
                deadline_s=request["deadline_s"],
                delivery_id=record["delivery_id"],
                journal=journal,
            )
    assert record is not None
    _pin_first_recorded_harness(run_dir, path, record, read)
    if not (run_dir / "project-stop.json").exists():
        atomic_write_json(
            run_dir / "project-stop.json",
            {
                "dispatch_id": dispatch_id,
                "attempt": record["attempt"],
                "key": args["key"],
                "controller_id": args["controller_id"],
                "binding_hash": args["binding_hash"],
                "owner": args["owner"],
                "epoch": args["epoch"],
            },
        )
    return _observe(run_dir, args["key"], record, read)


def _pin_first_recorded_harness(
    run_dir: Path,
    path: Path,
    record: dict[str, Any],
    read: Callable[[Path], dict[str, Any] | None],
) -> None:
    """A stop can arrive before its attempt starts a harness; the first one recorded is that one.

    Only the same supervisor and attempt count. After this, any change is refused as before.
    """
    if record.get("process_identity") is not None:
        return
    try:
        run = read(run_dir / "run.json")
    except ToolError, OSError:
        return  # _observe reports unreadable evidence
    if (
        run
        and isinstance(run.get("harnessProcess"), dict)
        and run.get("supervisor") == record.get("supervisor")
        and run.get("attempt") == record.get("attempt")
    ):
        record["process_identity"] = run["harnessProcess"]
        atomic_write_json(path, record)


def _observe(
    run_dir: Path, key: str, record: dict[str, Any], read: Callable[[Path], dict[str, Any] | None]
) -> dict[str, Any]:
    receipt = {
        "event": "stop",
        "key": key,
        "launch_key": record["launch_key"],
        "dispatch_id": record["dispatch_id"],
        "delivery_id": record["delivery_id"],
        "stop_state": "unknown",
        "termination_confirmed": False,
    }
    terminal_observation = record.get("terminal_observation") is True
    steer_id = None
    publication_error = None
    if not terminal_observation:
        steer = record.get("steer")
        if not isinstance(steer, dict):
            publication_error = "stop intent has no proven mailbox publication"
        else:
            steer_id = steer.get("steer_id")
            if (
                not isinstance(steer_id, str)
                or len(steer_id) != 4
                or not steer_id.isascii()
                or not steer_id.isdigit()
            ):
                publication_error = "invalid reserved steer identity"
            else:
                receipt["steer_id"] = steer_id
    try:
        if not terminal_observation and publication_error is None:
            assert isinstance(steer_id, str)
            published = read(run_dir / "mailbox" / "steer" / (steer_id + ".json"))
            if published != steer:
                publication_error = "reserved stop publication is missing or changed"
        run = read(run_dir / "run.json")
        if not run or run.get("dispatchId") != record["dispatch_id"]:
            return {**receipt, "reason": "run correlation is unavailable"}
        ack = None
        # ACK filenames are independent append sequence IDs, not steer IDs.
        # Read without mailbox quarantine: observing this receipt has no effects.
        for ack_path in (
            []
            if terminal_observation or publication_error
            else sorted((run_dir / "mailbox" / "acks").glob("*.json"))
        ):
            candidate = read(ack_path)
            if candidate is None:
                continue
            validate_ack(candidate)
            if candidate.get("steer_id") == steer_id:
                ack = candidate
        receipt["stop_state"] = (
            "unknown"
            if terminal_observation or publication_error
            else "acknowledged"
            if ack
            else "requested"
        )
        receipt["terminal_observation"] = terminal_observation
        receipt["acknowledged"] = bool(ack)
        if (
            run.get("harnessProcess") != record["process_identity"]
            or run.get("supervisor") != record["supervisor"]
            or run.get("attempt") != record["attempt"]
        ):
            return {
                **receipt,
                "stop_state": "unknown",
                "reason": "recorded process identity changed",
            }
        if (
            run.get("state") in TERMINAL_STATES
            or run.get("state") == "paused"
            or (run_dir / "control.json").exists()
        ):
            cleanup = read(run_dir / "cleanup.json")
            harness = record.get("process_identity")
            supervisor = record.get("supervisor")
            if (
                isinstance(harness, dict)
                and type(harness.get("pgid")) is int
                and harness["pgid"] > 1
                and isinstance(harness.get("pidStartIdentity"), str)
                and harness["pidStartIdentity"]
                and isinstance(supervisor, dict)
                and type(supervisor.get("pid")) is int
                and supervisor["pid"] > 1
                and isinstance(supervisor.get("pidStartIdentity"), str)
                and supervisor["pidStartIdentity"]
                and type(record.get("attempt")) is int
                and cleanup
                and cleanup.get("schemaVersion") == 1
                and cleanup.get("dispatch_id") == record["dispatch_id"]
                and cleanup.get("attempt") == record["attempt"]
                and cleanup.get("harness") == harness
                and cleanup.get("supervisor") == supervisor
                and cleanup.get("pgid") == harness["pgid"]
                and cleanup.get("pidStartIdentity") == harness["pidStartIdentity"]
                and cleanup.get("termination_scope") == "recorded_process_group"
                and cleanup.get("leader_reaped") is True
                and cleanup.get("group_absent") is True
                and cleanup.get("known_escaped_descendants") is False
                and cleanup.get("cleanup_method") == "pidfd"
                and str(harness["pidStartIdentity"]).startswith("linux:")
                and cleanup.get("identity_bound_cleanup") is True
            ):
                return {
                    **receipt,
                    "stop_state": "terminated",
                    "termination_confirmed": True,
                    "termination_scope": "recorded_process_group",
                    "cleanup": cleanup,
                }
            return {
                **receipt,
                "stop_state": "unknown",
                "reason": "terminal state does not prove descendant cleanup",
            }
        if publication_error:
            return {**receipt, "reason": publication_error}
        return receipt
    except ToolError, MailboxError, OSError:
        return {**receipt, "stop_state": "unknown", "reason": "stop evidence is unreadable"}
