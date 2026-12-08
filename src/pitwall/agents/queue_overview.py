"""Read-only integration overview for ``queue show`` (audit item C23).

``queue show`` answers what is in the queue; the maintainer also needs to know
what the queue is building on and what is waiting to land. This module reads
that from the files the runtime already wrote — the pinned base in ``run.json``,
the integration worktree under the agents state root, the queue's own tasks and
the saved base-health record — and from the Git tracking ref as of the last
fetch. It never fetches, never locks and never writes; a field that cannot be
determined is ``None``.

The module imports only the standard library and other ``pitwall.agents``
modules, and the CLI imports it lazily inside the command.
"""

from __future__ import annotations

import contextlib
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .base_pin import pinned_base_branch
from .landing import BaseHealth, BaseHealthError, upstream_position
from .merge import (
    MergeStateError,
    _common_dir,
    _rev,
    _worktree_for_branch,
    integration_branch_name,
)
from .queue_store import QueueStore, queue_directory
from .workspace import WorkspaceError, _run_git

__all__ = ["overview"]

_RUN_FILE = "run.json"


def _read_object(path: Path) -> dict[str, Any] | None:
    """A JSON object from *path*, or ``None`` for a missing or unreadable one."""

    try:
        raw = path.read_bytes()
    except OSError:
        return None
    try:
        value = json.loads(raw)
    except json.JSONDecodeError, UnicodeDecodeError:
        return None
    return value if isinstance(value, dict) else None


def _current_branch(repo: Path) -> str | None:
    """The checked-out branch, or ``None`` when HEAD is detached or Git fails."""

    try:
        result = _run_git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=repo, check=False)
    except WorkspaceError:
        return None
    name = result.stdout.decode("utf-8", errors="replace").strip()
    return name if name and name != "HEAD" else None


def _is_run_record(directory: Path | None) -> bool:
    return directory is not None and (directory / _RUN_FILE).is_file()


def _pinned_branch(directory: Path | None) -> str | None:
    """The pinned base branch; a corrupt record means no usable pin, not a crash."""

    if directory is None:
        return None
    try:
        return pinned_base_branch(directory)
    except OSError, ValueError:
        return None


def _string(document: Mapping[str, Any] | None, key: str) -> str | None:
    if document is None:
        return None
    value = document.get(key)
    return value if isinstance(value, str) and value else None


def _merged_unlanded(directory: Path | None) -> int | None:
    """How many queue tasks are merged into the integration branch but not landed."""

    if directory is None:
        return 0
    path = directory / QueueStore.QUEUE_NAME
    if not path.exists():
        return 0
    document = _read_object(path)
    if document is None:
        return None
    tasks = document.get("tasks")
    if not isinstance(tasks, list):
        return None
    return sum(1 for task in tasks if isinstance(task, dict) and task.get("state") == "merged")


def _integration_branch(document: Mapping[str, Any] | None) -> str | None:
    queue_id = _string(document, "queueId")
    if queue_id is None:
        return None
    try:
        return integration_branch_name(queue_id)
    except ValueError:
        return None


def _integration_tip(repo: Path, branch: str | None) -> str | None:
    """The integration worktree's HEAD, or ``None`` when that worktree is absent."""

    if branch is None:
        return None
    try:
        common_dir = _common_dir(repo)
        worktree = _worktree_for_branch(common_dir, branch)
    except OSError, WorkspaceError, MergeStateError:
        return None
    if worktree is None:
        return None
    return _rev(worktree, "HEAD")


def _upstream(env: Mapping[str, str], repo: Path, base_branch: str | None) -> dict[str, Any] | None:
    """How the base stands against its tracking ref, as of the last fetch."""

    if base_branch is None:
        return None
    try:
        position = upstream_position(env, repo, base_branch)
    except OSError, WorkspaceError:
        return None
    if position is None:
        return None
    ref, ahead, behind = position
    return {"ref": ref, "ahead": ahead, "behind": behind}


def _base_health(directory: Path | None) -> str:
    """The saved base-health verdict: ``green``, ``red`` or ``unknown``.

    A missing record is ``unknown``; a corrupt one is ``red``, matching the
    fail-closed rule landing and merging use.
    """

    if directory is None:
        return "unknown"
    try:
        record = BaseHealth(directory).read()
    except BaseHealthError:
        return "red"
    if record.get("updatedAt") is None:
        return "unknown"
    return "red" if record.get("red") is True else "green"


def overview(env: Mapping[str, str], repo_root: Path) -> dict[str, Any]:
    """The queue's base, integration branch and landing position; never raises."""

    repo = Path(repo_root).resolve()
    directory: Path | None
    try:
        directory = queue_directory(env, repo)
    except OSError, WorkspaceError, ValueError:
        directory = None

    document = _read_object(directory / _RUN_FILE) if directory is not None else None
    base_branch: str | None = None
    base_sha: str | None = None
    integration_branch: str | None = None
    if _is_run_record(directory):
        base_branch = _pinned_branch(directory) or _current_branch(repo)
        recorded_sha = _string(document, "baseSha")
        base_sha = recorded_sha
        if base_sha is None and base_branch is not None:
            with contextlib.suppress(OSError, WorkspaceError):
                base_sha = _rev(repo, base_branch)
        integration_branch = _integration_branch(document)

    return {
        "baseBranch": base_branch,
        "baseSha": base_sha,
        "integrationBranch": integration_branch,
        "integrationTip": _integration_tip(repo, integration_branch),
        "mergedUnlanded": _merged_unlanded(directory),
        "upstream": _upstream(env, repo, base_branch),
        "baseHealth": _base_health(directory),
    }
