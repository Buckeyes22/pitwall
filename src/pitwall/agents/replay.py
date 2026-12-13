"""Conservative replay authorization for configured, side-effect-free tasks."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .workspace import WorkspaceError, _run_git

# An operator assertion about the execution environment, never a model response.
POLICY = "PITWALL_AGENTS_REPLAY_BASE"


def clean_snapshot(path: Path, base: str) -> str | None:
    """Reject even pre-existing dirt, ignored files, submodules and uncertain indexes."""

    def git(*args: str) -> bytes:
        return _run_git(list(args), cwd=path).stdout

    try:
        if not base or git("rev-parse", "HEAD").strip() != base.encode():
            return None
        status = git(
            "status",
            "--porcelain=v2",
            "--ignored",
            "--untracked-files=all",
            "--ignore-submodules=none",
            "-z",
        )
        if status or any(
            not row.startswith(b"H ") for row in git("ls-files", "-v", "-z").split(b"\0") if row
        ):
            return None
        index = git("ls-files", "--stage", "-z")
        if any(row.startswith(b"160000 ") for row in index.split(b"\0")):
            return None
        # Include the actual contents, even when git's stat cache was unchanged.
        digest = hashlib.sha256(index)
        for row in index.split(b"\0"):
            if not row:
                continue
            target = path / row.split(b"\t", 1)[1].decode()
            if target.is_symlink() or not target.is_file():
                return None
            with target.open("rb") as stream:
                digest.update(hashlib.file_digest(stream, "sha256").digest())
        if git("rev-parse", "HEAD").strip() == base.encode():
            return digest.hexdigest()
    except OSError, WorkspaceError, ValueError, IndexError:
        pass
    return None


def safe_execution(
    before: str | None, path: Path, base: str, cleanup: Mapping[str, Any] | None
) -> bool:
    return bool(
        before
        and cleanup
        and cleanup.get("group_absent") is True
        and cleanup.get("identity_bound_cleanup") is True
        and cleanup.get("leader_reaped") is True
        and cleanup.get("known_escaped_descendants") is False
        and clean_snapshot(path, base) == before
    )


def can_retry(result_path: str | None, dispatch_id: str, *, not_started: bool = False) -> bool:
    """Require launch evidence. A missing result is ambiguous after a successful spawn."""
    if not_started:
        return True
    if not result_path or not dispatch_id:
        return False
    try:
        path = Path(result_path)
        data = path.read_bytes()
        doc = json.loads(data)
        if not isinstance(doc, dict) or doc.get("dispatchId") != dispatch_id:
            return False
        if doc.get("status") == "preflight_failed":
            return True
        proof = json.loads(path.with_suffix(".replay.json").read_bytes())
        workspace = doc.get("workspace")
        return bool(
            isinstance(proof, dict)
            and proof.get("sha256") == hashlib.sha256(data).hexdigest()
            and isinstance(workspace, dict)
            and workspace.get("mode") == "isolated"
            and proof.get("snapshot")
            and proof["snapshot"] == clean_snapshot(Path(workspace["path"]), workspace["baseSha"])
        )
    except OSError, ValueError, KeyError, TypeError, AttributeError:
        return False
