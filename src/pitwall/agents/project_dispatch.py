"""Scoped dispatch production on the existing controller lock and managed launcher.

A host-authenticated per-session resolver supplies the principal out of band.
Tool arguments and environment role labels never authenticate an enrolled agent.
The stock stdio server has no enrollment resolver and cannot issue this tool; only
``pitwall agents project-issuer``, started by a trusted host with an identity socket, can.
"""

from __future__ import annotations

import json
import threading
import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from .mcp_server import ToolError
from .pids import process_identity
from .run_store import OWNED_CLEANUP_ENV, atomic_write_json, state_root


@dataclass(frozen=True)
class ProjectDispatchPrincipal:
    subject_key: str
    generation: int
    role: str
    native_session: str
    process_id: int
    process_started_at: str
    project_id: str
    controller_id: str
    binding_hash: str
    scope_hash: str


IdentityResolver = Callable[[], ProjectDispatchPrincipal | None]

PROJECT_DISPATCH_TOOL: dict[str, Any] = {
    "name": "project_dispatch",
    "description": "Issue the exact admitted specialist intent as the authenticated enrolled orchestrator. Unknown launch intent is never retried.",
    "inputSchema": {
        "type": "object",
        "additionalProperties": False,
        "required": ["controller_id", "binding_hash", "key", "request_hash"],
        "properties": {
            k: {"type": "string"} for k in ("controller_id", "binding_hash", "key", "request_hash")
        },
    },
    "annotations": {
        "readOnlyHint": False,
        "destructiveHint": True,
        "idempotentHint": True,
        "openWorldHint": True,
    },
}


def validate_intent(args: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
    from .project_control import digest

    request = args.get("request")
    if not isinstance(request, dict) or set(request) != {"intent", "issuer"}:
        raise ToolError("scoped dispatch admission needs exact intent and expected issuer")
    intent, issuer = request["intent"], request["issuer"]
    if not isinstance(intent, dict) or not isinstance(issuer, dict):
        raise ToolError("invalid scoped intent")
    if set(issuer) != {"subject_key", "generation", "role"} or (
        type(issuer.get("generation")) is not int
        or issuer["generation"] < 1
        or not all(isinstance(issuer.get(k), str) and issuer[k] for k in ("subject_key", "role"))
    ):
        raise ToolError("invalid expected orchestrator issuer")
    if "route_admission" in intent:
        raise ToolError("native route v2 trusted owner is unavailable")
    if "isolated_review" in intent:
        raise ToolError("isolated review capsule is unavailable")
    reject_spending(intent)
    if set(intent) != {
        "mission_id",
        "run_id",
        "project_id",
        "binding_hash",
        "scope",
        "action_key",
        "action",
        "request",
        "session_ref",
        "decision_ref",
        "decision_hash",
    }:
        raise ToolError("invalid dispatch intent fields")
    action, launch, scope = intent.get("action"), intent.get("request"), intent.get("scope")
    if not isinstance(action, dict) or not isinstance(launch, dict) or not isinstance(scope, dict):
        raise ToolError("invalid dispatch action/request/scope")
    if (
        intent["run_id"] != args["controller_id"]
        or intent["binding_hash"] != args["binding_hash"]
        or intent["action_key"] != args["key"]
        or intent["session_ref"] != state["owner"]
        or type(action.get("issuer_epoch")) is not int
        or action["issuer_epoch"] != state["epoch"]
        or action.get("issuer_role") != issuer["role"]
        or action.get("kind") not in {"builder", "fixer", "reviewer"}
        or set(launch) != {"route", "prompt", "task_mode"}
        or launch["task_mode"] != ("read" if action["kind"] == "reviewer" else "write")
        or not all(isinstance(launch.get(k), str) and launch[k] for k in ("route", "prompt"))
        or len(launch["prompt"].encode()) > 16384
    ):
        raise ToolError("dispatch intent differs from current owner, epoch or scoped request")
    for name in ("mission_id", "project_id", "decision_ref", "session_ref"):
        if not isinstance(intent[name], str) or not intent[name]:
            raise ToolError("dispatch correlation is incomplete")
    if not isinstance(intent["decision_hash"], str) or len(intent["decision_hash"]) != 64:
        raise ToolError("invalid decision hash")
    if set(scope) != {"include_paths", "exclude_paths", "max_changed_files"} or (
        type(scope.get("max_changed_files")) is not int
        or scope["max_changed_files"] < 1
        or not all(
            isinstance(scope.get(k), list) and all(isinstance(p, str) and p for p in scope[k])
            for k in ("include_paths", "exclude_paths")
        )
        or not scope["include_paths"]
    ):
        raise ToolError("invalid admitted file scope")
    # Snapshot once; mutable caller dictionaries cannot alter a reserved request.
    snapshot: dict[str, Any] = json.loads(
        json.dumps(
            {"intent": intent, "issuer": issuer, "request_hash": digest(intent)}, allow_nan=False
        )
    )
    return snapshot


def reject_spending(intent: dict[str, Any]) -> None:
    if {"spend_binding", "spend_policy_sha256", "spend_receipt"} & intent.keys():
        raise ToolError("native spending owner is unavailable")


def controller_operation(
    root: Path,
    state: dict[str, Any],
    args: dict[str, Any],
) -> dict[str, Any]:
    """Called only inside ProjectControl's current-owner lock."""
    from .project_control import digest, read

    admission_path = root / (digest(args["key"]) + "-admission.json")
    cancelled_path = root / (digest(args["key"]) + "-cancelled.json")
    cancelled = read(cancelled_path)
    admission = read(admission_path)
    operation = args["operation"]
    if operation == "prepare_dispatch":
        from .project_retirement import fenced

        if fenced(root, args["key"]):
            raise ToolError("scoped dispatch key was retired")
        candidate = validate_intent(args, state)
        if cancelled is not None:
            if cancelled.get("request_hash") != candidate["request_hash"]:
                raise ToolError("cancelled scoped dispatch key conflict")
            return {"status": "cancelled"}
        # Close the legacy actuator route before publishing an admission that
        # an authenticated issuer could consume, including across crashes.
        if not state.get("provenance_only"):
            atomic_write_json(root / "owner.json", {**state, "provenance_only": True})
        if admission is not None:
            # A new controller may reconcile an old receipt, but never re-admit
            # the old epoch. The consumer first performs receipt lookup.
            if digest({k: v for k, v in admission.items() if k != "cancelled"}) != digest(
                candidate
            ):
                raise ToolError("scoped dispatch admission conflict")
        else:
            atomic_write_json(admission_path, candidate)
        return {"status": "prepared", "request_hash": candidate["request_hash"]}
    request = args.get("request")
    if not isinstance(request, dict) or set(request) != {"request_hash"}:
        raise ToolError("receipt lookup requires exact request hash")
    if admission is None:
        if cancelled is not None:
            if cancelled != request:
                raise ToolError("cancelled scoped dispatch key conflict")
            return {"status": "cancelled"}
        if operation == "cancel_dispatch":
            atomic_write_json(cancelled_path, request)
            return {"status": "cancelled"}
        return {"status": "absent"}
    if request["request_hash"] != admission["request_hash"]:
        raise ToolError("scoped dispatch receipt key conflict")
    record = read(root / (digest(args["key"]) + ".json"))
    if record is not None:
        receipt = record.get("issuer_receipt")
        if not isinstance(receipt, dict):
            raise ToolError("controller dispatch cannot substitute for authenticated issuer")
        reject_spending(receipt["intent"])
        reject_spending(record)
        return {"status": "admitted", "receipt": receipt}
    if operation == "cancel_dispatch":
        atomic_write_json(admission_path, {**admission, "cancelled": True})
        return {"status": "cancelled"}
    if admission.get("cancelled"):
        return {"status": "cancelled"}
    return {"status": "absent"}


def issue(
    control: Any,
    resolver: IdentityResolver | None,
    args: dict[str, Any],
    cancel: threading.Event,
    progress: Callable[[str], None],
) -> dict[str, Any]:
    """Authenticate each call, reserve provenance, then use existing launch code."""
    from . import project_control
    from .project_control import digest, locked, read
    from .project_retirement import fenced

    if resolver is None:
        raise ToolError("authenticated enrolled-session identity resolver is unavailable")
    principal = resolver()
    if not isinstance(principal, ProjectDispatchPrincipal):
        raise ToolError("caller is not an authenticated project orchestrator")
    if set(args) != {"controller_id", "binding_hash", "key", "request_hash"} or not all(
        isinstance(v, str) and 0 < len(v) <= 128 for v in args.values()
    ):
        raise ToolError("invalid scoped dispatch lookup")
    if (
        principal.controller_id != args["controller_id"]
        or principal.binding_hash != args["binding_hash"]
    ):
        raise ToolError("authenticated issuer belongs to another project binding")
    if (
        type(principal.process_id) is not int
        or principal.process_id < 1
        or not principal.native_session
        or not principal.process_started_at
        or process_identity(principal.process_id) != principal.process_started_at
    ):
        raise ToolError("authenticated issuer process identity is stale or unavailable")
    root = state_root(control.env) / "controllers" / digest(args["controller_id"])
    with locked(root):
        if fenced(root, args["key"]):
            raise ToolError("scoped dispatch key was retired")
        state = read(root / "owner.json")
        if (
            not state
            or state["binding_hash"] != args["binding_hash"]
            or state["cwd"] != str(Path.cwd().resolve())
        ):
            raise ToolError("project binding or working directory changed")
        admission = read(root / (digest(args["key"]) + "-admission.json"))
        if admission is None or admission["request_hash"] != args["request_hash"]:
            raise ToolError("specialist request has no matching admitted intent")
        intent, expected = admission["intent"], admission["issuer"]
        reject_spending(intent)
        if (
            expected
            != {
                "subject_key": principal.subject_key,
                "generation": principal.generation,
                "role": principal.role,
            }
            or type(principal.generation) is not int
            or principal.generation < 1
            or intent["project_id"] != principal.project_id
            or digest(intent["scope"]) != principal.scope_hash
        ):
            raise ToolError("authenticated issuer generation, role or file scope differs")
        path = root / (digest(args["key"]) + ".json")
        record = read(path)
        if record is not None:
            receipt = record.get("issuer_receipt")
            if not isinstance(receipt, dict) or receipt["request_hash"] != args["request_hash"]:
                raise ToolError("dispatch provenance conflict")
            reject_spending(record)
            return {"status": "admitted", "receipt": receipt}
        if admission.get("cancelled") or cancel.is_set():
            raise ToolError("scoped dispatch was cancelled")
        if (
            state["epoch"] != intent["action"]["issuer_epoch"]
            or state["owner"] != intent["session_ref"]
        ):
            raise ToolError("stale orchestrator dispatch epoch")
        prepared = {**intent["request"], "workspace": "shared", "ask_support": True}
        harness = control.orchestrator._require_child_channel(prepared)
        dispatch_id = str(
            uuid.uuid5(
                uuid.NAMESPACE_URL,
                args["controller_id"] + ":" + args["binding_hash"] + ":" + args["key"],
            )
        )
        request = control.orchestrator._launch_request(prepared, dispatch_id)
        # Recheck revocation/process at the last synchronous launch boundary.
        if (
            resolver() != principal
            or process_identity(principal.process_id) != principal.process_started_at
            or cancel.is_set()
        ):
            raise ToolError("orchestrator identity revoked before admission")
        issuer = {
            k: v
            for k, v in asdict(principal).items()
            if k
            in {
                "subject_key",
                "generation",
                "role",
                "native_session",
                "process_id",
                "process_started_at",
            }
        }
        receipt = {
            "schema_version": 1,
            "issuer": issuer,
            "intent": intent,
            "request_hash": args["request_hash"],
            "dispatch_id": dispatch_id,
        }
        # Same durable record observed by existing project_control/stop. A crash
        # after reservation never reruns start_dispatch; observation is unknown.
        atomic_write_json(
            path,
            {
                "kind": "dispatch",
                "dispatch_id": dispatch_id,
                "request_hash": digest(intent["request"]),
                "issuer_receipt": receipt,
            },
        )
        result = {"status": "admitted", "receipt": receipt}
        launch_env = {
            **control.env,
            "PITWALL_AGENTS_MANAGED_EXPECTED_HARNESS": harness,
            OWNED_CLEANUP_ENV: "1",
        }
        if (
            resolver() != principal
            or process_identity(principal.process_id) != principal.process_started_at
            or cancel.is_set()
        ):
            raise ToolError("orchestrator identity revoked or cancelled before launch")
        project_control.start_dispatch(launch_env, request)
        return result
