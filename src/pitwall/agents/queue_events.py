"""Queue lifecycle events (audit item C09).

The queue runner records its state transitions as one JSON line in the queue
directory's ``events.jsonl`` and offers each event to the portable lifecycle
hooks. Everything here is fail-open: a broken queue directory, an unwritable
events file, malformed hook configuration or a crashing hook must never change
a task's state or the outcome of a run.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Protocol, cast

from .hooks import HookRunner
from .queue_store import queue_directory
from .run_store import RunStore, append_jsonl, ensure_private_directory, utc_now

__all__ = ["emit_queue_event"]


class _ArtifactStore(Protocol):
    """The only part of a run store the hook runner needs for queue events."""

    def artifact(self, name: str) -> Path: ...


class _QueueArtifactStore:
    """Adapt a queue directory to the hook runner's ``artifact`` surface."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory

    def artifact(self, name: str) -> Path:
        return self.directory / name


def emit_queue_event(
    env: Mapping[str, str],
    repo_root: Path,
    event: str,
    *,
    task_id: str | None = None,
    dispatch_id: str | None = None,
    data: Mapping[str, Any] | None = None,
) -> None:
    """Append one queue event and run its hooks; never raise."""

    envelope: dict[str, Any] = {
        "schemaVersion": 1,
        "eventId": str(uuid.uuid4()),
        "event": event,
        "timestamp": utc_now(),
        "dispatchId": dispatch_id or "",
        "workflowId": None,
        "taskId": task_id,
        "provider": "queue",
        "model": "queue",
        "data": dict(data or {}),
    }
    try:
        directory = queue_directory(env, repo_root)
        ensure_private_directory(directory)
        append_jsonl(directory / "events.jsonl", envelope)
        adapter = _QueueArtifactStore(directory)
        # HookRunner only calls artifact(); the queue adapter supplies that one method.
        HookRunner(env)(envelope, cast(RunStore, adapter))
    except Exception:  # reason: queue events are fail-open by contract
        return
