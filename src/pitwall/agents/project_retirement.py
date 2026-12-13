"""Controller-only retirement of an admitted intent that never reserved a launch.

All callers hold the same controller lock used by issue/start_dispatch. The
immutable intent is the fence; the immutable proof records its ownership change.
Neither file is a specialist receipt or evidence of completed work.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from .mcp_server import ToolError
from .run_store import atomic_create_json, atomic_write_json


def sync_directory(root: Path) -> None:
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def publish(path: Path, value: dict[str, Any]) -> None:
    if not atomic_create_json(path, value):
        raise ToolError("immutable retirement file already exists")
    sync_directory(path.parent)


def paths(root: Path, key: str) -> tuple[Path, Path]:
    from .project_control import digest

    prefix = digest(key)
    return root / (prefix + "-retire-intent.json"), root / (prefix + "-retired.json")


def fenced(root: Path, key: str) -> bool:
    # Even unreadable/dangling intent paths fail closed.
    return os.path.lexists(paths(root, key)[0])


def require_finished(root: Path) -> None:
    from .project_control import read

    for intent_path in root.glob("*-retire-intent.json"):
        intent = read(intent_path)
        proof_path = intent_path.with_name(intent_path.name.replace("-retire-intent", "-retired"))
        proof = read(proof_path)
        if not intent or proof != {"status": "retired", "proof": intent["proof"]}:
            raise ToolError("unfinished dispatch retirement must be reconciled before acquire")


def retire(root: Path, state: dict[str, Any] | None, args: dict[str, Any]) -> dict[str, Any]:
    from .project_control import digest, read
    from .project_dispatch import validate_intent

    request = args.get("request")
    if not isinstance(request, dict) or set(request) != {
        "admission",
        "new_owner",
        "checkpoint_hash",
        "run_revision",
        "mission_revision",
    }:
        raise ToolError("retirement requires exact admission and checkpoint correlation")
    if (
        not isinstance(request["new_owner"], str)
        or not 1 <= len(request["new_owner"]) <= 128
        or request["new_owner"] == args["owner"]
        or not isinstance(request["checkpoint_hash"], str)
        or len(request["checkpoint_hash"]) != 64
        or any(c not in "0123456789abcdef" for c in request["checkpoint_hash"])
        or any(
            type(request[k]) is not int or request[k] < 1
            for k in ("run_revision", "mission_revision")
        )
    ):
        raise ToolError("invalid retirement correlation")
    key = args.get("key")
    if not isinstance(key, str) or not 1 <= len(key) <= 128:
        raise ToolError("project action key is required")
    # Never inspect/parse an issued record to infer that launch did not happen.
    # A reservation, damaged file or lost acknowledgement all refuse retirement.
    if os.path.lexists(root / (digest(key) + ".json")):
        raise ToolError("issued or uncertain dispatch cannot be retired as unissued")
    admission = read(root / (digest(key) + "-admission.json"))
    old = {
        "owner": args["owner"],
        "epoch": args["epoch"],
        "binding_hash": args["binding_hash"],
        "cwd": str(Path.cwd().resolve()),
        "provenance_only": True,
    }
    if admission is None or admission != request["admission"]:
        raise ToolError("retirement admission differs from preserved intent")
    candidate = validate_intent(
        {**args, "request": {"intent": admission.get("intent"), "issuer": admission.get("issuer")}},
        old,
    )
    if candidate != admission:
        raise ToolError("cancelled or malformed admission cannot be retired")
    new = {**old, "owner": request["new_owner"], "epoch": args["epoch"] + 1}
    proof = {
        "schema_version": 1,
        "controller_id": args["controller_id"],
        "binding_hash": args["binding_hash"],
        "cwd": old["cwd"],
        "key": key,
        "request_hash": admission["request_hash"],
        "admission_hash": digest(admission),
        "old_owner": old["owner"],
        "old_epoch": old["epoch"],
        "new_owner": new["owner"],
        "new_epoch": new["epoch"],
        "checkpoint_hash": request["checkpoint_hash"],
        "run_revision": request["run_revision"],
        "mission_revision": request["mission_revision"],
    }
    proof["proof_id"] = "project-retirement-" + digest(proof)
    intent = {"admission": admission, "proof": proof}
    intent_path, proof_path = paths(root, key)
    existing = read(intent_path)
    committed = read(proof_path)
    if (existing is None and os.path.lexists(intent_path)) or (
        committed is None and os.path.lexists(proof_path)
    ):
        raise ToolError("unreadable retirement file")
    if existing is None:
        if state != old or committed is not None:
            raise ToolError("retirement requires exact current old ownership")
        require_finished(root)
        # Crash here fences both prepare and issue, even before owner changes.
        publish(intent_path, intent)
    elif existing != intent or state not in (old, new):
        raise ToolError("retirement intent or ownership conflict")
    result = {"status": "retired", "proof": proof}
    if committed is not None and committed != result:
        raise ToolError("retirement proof conflict")
    if state == old:
        atomic_write_json(root / "owner.json", new)
        sync_directory(root)
    if committed is None:
        publish(proof_path, result)
    return result
