"""Plan and apply removal of free landing worktrees (audit items C05 and C07).

A dispatch worktree is removed only when every one of these holds:

* it is owned: a valid ``workspace.json`` names this dispatch, branch and path;
* its run is terminal: the run store state is not ``running``/``paused``/``waiting``;
* no merge, rebase, cherry-pick, revert, sequencer or bisect is in progress;
* ``git status --porcelain --untracked-files=normal`` is empty, unless forced;
* its recorded delivery sha is an ancestor of the base tip.

Foreign worktrees (no owning ``workspace.json``) are never touched, even with
``force``. Anything refused stays on disk and is reported with the reason.
Planning is read-only; applying delegates to :func:`workspace.discard_run`, which
re-verifies ownership under the repository lock before deleting anything.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from .merge import _in_progress_detail, _merge_in_progress, _rev
from .queue_store import QueueStore
from .run_store import utc_now
from .workspace import discard_run
from .worktree_report import (
    _SHA,
    WorktreeReportError,
    _is_ancestor,
    _queue_tasks,
    _recorded_delivery_sha,
    collect,
)

__all__ = ["CleanupItem", "CleanupResult", "apply_cleanup", "plan_cleanup"]

_NON_TERMINAL_STATES = frozenset({"running", "paused", "waiting"})


@dataclass(frozen=True, slots=True)
class CleanupItem:
    """One planned decision for one worktree."""

    dispatch_id: str
    path: str
    action: str
    reason: str
    task: str | None = None


@dataclass(frozen=True, slots=True)
class CleanupResult:
    """What happened when a ``remove`` item was applied."""

    dispatch_id: str
    path: str
    removed: bool
    error: str | None = None


def _base_tip(repo_root: Path, base_ref: str) -> str:
    tip = _rev(repo_root, base_ref)
    if tip is None:
        raise WorktreeReportError(f"cannot resolve base ref {base_ref!r} in {repo_root}")
    return tip


def _delivery_shas(
    env: Mapping[str, str],
    dispatch_id: str,
    task: dict[str, object] | None,
) -> list[str]:
    shas: list[str] = []
    run_sha = _recorded_delivery_sha(env, dispatch_id)
    if run_sha is not None:
        shas.append(run_sha)
    queue_sha = task.get("deliverySha") if task is not None else None
    if isinstance(queue_sha, str) and _SHA.fullmatch(queue_sha) is not None:
        shas.append(queue_sha)
    return list(dict.fromkeys(shas))


def plan_cleanup(
    env: Mapping[str, str],
    repo_root: Path,
    *,
    base_ref: str,
    force: bool,
) -> list[CleanupItem]:
    """Decide, without changing anything, which Pitwall worktrees may be removed."""

    repo_root = Path(repo_root)
    base_tip = _base_tip(repo_root, base_ref)
    tasks = _queue_tasks(env, repo_root)
    items: list[CleanupItem] = []
    for row in collect(env, repo_root):
        task = tasks.get(row.id)
        task_id = task.get("id") if task is not None else None
        item_task = task_id if isinstance(task_id, str) else None
        path = Path(row.path)

        if not row.owned:
            items.append(
                CleanupItem(
                    row.id,
                    row.path,
                    "keep",
                    "not owned by Pitwall (no matching workspace.json)",
                    item_task,
                )
            )
            continue
        if not row.present:
            items.append(
                CleanupItem(row.id, row.path, "keep", "worktree directory is missing", item_task)
            )
            continue
        if row.state in _NON_TERMINAL_STATES:
            items.append(CleanupItem(row.id, row.path, "keep", f"run is {row.state}", item_task))
            continue
        marker = _merge_in_progress(path)
        if marker is not None:
            items.append(
                CleanupItem(
                    row.id,
                    row.path,
                    "keep",
                    _in_progress_detail(path, marker),
                    item_task,
                )
            )
            continue
        if row.changed is None:
            items.append(
                CleanupItem(
                    row.id,
                    row.path,
                    "keep",
                    "cannot inspect the worktree status",
                    item_task,
                )
            )
            continue
        if row.changed > 0 and not force:
            items.append(
                CleanupItem(
                    row.id,
                    row.path,
                    "keep",
                    f"worktree is dirty ({row.changed} changed entries)",
                    item_task,
                )
            )
            continue
        shas = _delivery_shas(env, row.id, task)
        if not shas:
            items.append(
                CleanupItem(row.id, row.path, "keep", "no recorded delivery sha", item_task)
            )
            continue
        if not any(_is_ancestor(path, sha, base_tip) for sha in shas):
            items.append(
                CleanupItem(
                    row.id,
                    row.path,
                    "keep",
                    f"delivery {', '.join(shas)} is not merged into {base_ref}",
                    item_task,
                )
            )
            continue
        items.append(CleanupItem(row.id, row.path, "remove", "merged and free", item_task))
    return items


def apply_cleanup(
    env: Mapping[str, str],
    repo_root: Path,
    items: list[CleanupItem],
) -> list[CleanupResult]:
    """Remove every ``remove`` item; one failure never stops the others."""

    store: QueueStore | None = None
    try:
        store = QueueStore(env, repo_root)
    except Exception:
        # reason: a broken queue only prevents recording worktreeRemovedAt
        store = None

    results: list[CleanupResult] = []
    for item in items:
        if item.action != "remove":
            continue
        try:
            discard_run(env, item.dispatch_id, yes=True)
        except Exception as exc:
            # reason: one failed removal must not stop the others
            results.append(
                CleanupResult(
                    item.dispatch_id,
                    item.path,
                    False,
                    str(exc) or exc.__class__.__name__,
                )
            )
            continue
        error: str | None = None
        if item.task is not None and store is not None:
            try:
                store.set(item.task, worktreeRemovedAt=utc_now())
            except Exception as exc:
                # reason: the worktree is already gone; the timestamp is best effort
                error = f"worktree removed but queue update failed: {exc}"
        results.append(CleanupResult(item.dispatch_id, item.path, True, error))
    return results
