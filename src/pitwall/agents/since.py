"""Away summary and per-task cost for the project queue (spec 7.3).

:func:`since_report` reads the queue and the observations ledger only. It never
runs a task, a gate or a merge. ``mark=True`` is the one write: it records the
seen time so the next ``last-seen`` report starts where this one ended.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from .decisions import open_decisions
from .queue_store import QueueError, QueueStore
from .run_store import utc_now
from .session_usage import iter_finished
from .token_usage import TokenUsage

__all__ = ["render_text", "since_report"]

_WINDOWS = ("last-seen", "24h", "7d")
_EPOCH = datetime.min.replace(tzinfo=UTC)


def _parse_time(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _iso(moment: datetime) -> str:
    return moment.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _at(task: Mapping[str, Any]) -> str | None:
    for field in ("finishedAt", "parkedAt", "startedAt"):
        value = task.get(field)
        if isinstance(value, str) and value:
            return value
    return None


def _in_window(value: Any, since: datetime | None, now: datetime) -> bool:
    at = _parse_time(value)
    if at is None or at > now:
        return False
    return since is None or at >= since


def _title(task: Mapping[str, Any]) -> str:
    title = task.get("title")
    return title if isinstance(title, str) else ""


def _dispatch_ids(task: Mapping[str, Any]) -> set[str]:
    """Every dispatch id the task used, attempts and fix rounds alike."""

    found: set[str] = set()
    for field in ("attempts", "gateRounds"):
        entries = task.get(field)
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, Mapping):
                continue
            dispatch = entry.get("dispatchId")
            if isinstance(dispatch, str) and dispatch:
                found.add(dispatch)
    return found


def _usage_by_dispatch(
    env: Mapping[str, str], *, dispatch_ids: set[str] | None = None
) -> dict[str, TokenUsage]:
    if dispatch_ids is not None and not dispatch_ids:
        return {}
    rows: dict[str, TokenUsage] = {}
    for row in iter_finished(env):
        dispatch = row.get("dispatch_id")
        if not isinstance(dispatch, str) or not dispatch:
            continue
        if dispatch_ids is not None and dispatch not in dispatch_ids:
            continue
        raw = row.get("usage")
        if not isinstance(raw, Mapping):
            continue
        try:
            parsed = TokenUsage.from_public_dict(raw)
        except ValueError:
            continue
        rows[dispatch] = parsed if dispatch not in rows else rows[dispatch] + parsed
    return rows


def _task_cost(task: Mapping[str, Any], usage: Mapping[str, TokenUsage]) -> TokenUsage | None:
    total: TokenUsage | None = None
    for dispatch in sorted(_dispatch_ids(task)):
        found = usage.get(dispatch)
        if found is not None:
            total = found if total is None else total + found
    return total


def _sort_newest(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(items, key=lambda item: _parse_time(item.get("at")) or _EPOCH, reverse=True)


def since_report(
    env: Mapping[str, str],
    repo_root: Path,
    *,
    window: str = "last-seen",
    mark: bool = False,
    now: str | None = None,
) -> dict[str, Any]:
    """Report what finished, what is stuck and what cost since the last look."""

    if window not in _WINDOWS:
        raise QueueError(f"unknown window {window!r}; expected one of {', '.join(_WINDOWS)}")
    now_value = now if isinstance(now, str) and now else utc_now()
    now_at = _parse_time(now_value)
    if now_at is None:
        raise QueueError(f"now must be an ISO-8601 time, got {now_value!r}")

    store = QueueStore(env, Path(repo_root))
    document = store.read()

    since: str | None = None
    since_at: datetime | None = None
    if window == "last-seen":
        raw_since = document.get("lastSeenAt")
        if isinstance(raw_since, str) and raw_since:
            since = raw_since
            since_at = _parse_time(raw_since)
    else:
        span = timedelta(hours=24) if window == "24h" else timedelta(days=7)
        since_at = now_at - span
        since = _iso(since_at)

    merged: list[dict[str, Any]] = []
    stuck: list[dict[str, Any]] = []
    latest: list[dict[str, Any]] = []
    for task in document["tasks"]:
        if not isinstance(task, Mapping):
            continue
        task_id = str(task["id"])
        state = task.get("state")
        finished = task.get("finishedAt")
        if (
            state == "merged" or (state == "succeeded" and task.get("mode") == "read")
        ) and _in_window(finished, since_at, now_at):
            merged.append({"id": task_id, "title": _title(task), "at": str(finished)})
        if state == "failed":
            if _in_window(finished, since_at, now_at):
                reason = task.get("error") or task.get("outcome") or ""
                stuck.append(
                    {
                        "id": task_id,
                        "title": _title(task),
                        "state": "failed",
                        "reason": str(reason),
                        "at": str(finished) if finished else "",
                    }
                )
        elif state == "parked":
            # Stuck means "needs you now": a task still parked is listed
            # whatever its age, even when it parked before the window.
            stuck.append(
                {
                    "id": task_id,
                    "title": _title(task),
                    "state": "parked",
                    "reason": str(task.get("parkReason") or ""),
                    "at": str(task.get("parkedAt") or ""),
                }
            )
        at = _at(task)
        if at is not None:
            latest.append({"task_id": task_id, "state": state, "at": at})

    waiting = [
        {
            "task_id": decision.task_id,
            "reason": decision.reason,
            "unblocks": decision.unblocks,
            "age_seconds": decision.age_seconds,
        }
        for decision in open_decisions(document, now=now_value, env=env)
    ]

    needed_dispatches: set[str] = set()
    for task in document["tasks"]:
        if isinstance(task, Mapping):
            needed_dispatches.update(_dispatch_ids(task))
    usage = _usage_by_dispatch(env, dispatch_ids=needed_dispatches)
    cost_tasks: dict[str, dict[str, Any] | None] = {}
    cost_total: TokenUsage | None = None
    for task in document["tasks"]:
        if not isinstance(task, Mapping):
            continue
        task_id = str(task["id"])
        total = _task_cost(task, usage)
        cost_tasks[task_id] = None if total is None else total.to_public_dict()
        if total is not None:
            cost_total = total if cost_total is None else cost_total + total

    report: dict[str, Any] = {
        "window": window,
        "since": since,
        "now": now_value,
        "merged": _sort_newest(merged),
        "stuck": _sort_newest(stuck),
        "waiting_on_you": waiting,
        "cost": {
            "tasks": cost_tasks,
            "total": None if cost_total is None else cost_total.to_public_dict(),
        },
        "pushed": False,
        "latest_events": _sort_newest(latest)[:10],
    }

    if mark:

        def remember(state: dict[str, Any]) -> None:
            state["lastSeenAt"] = now_value

        store.edit(remember)

    return report


def _tokens(public: Mapping[str, Any]) -> int:
    total = public.get("totalTokens")
    if isinstance(total, int) and not isinstance(total, bool):
        return total
    return int(public.get("inputTokens") or 0) + int(public.get("outputTokens") or 0)


def _cost_line(report: Mapping[str, Any]) -> str:
    cost = report.get("cost") or {}
    total = cost.get("total")
    if not isinstance(total, Mapping):
        return "cost: n/a"
    line = f"cost: {_tokens(total):,} tokens"
    amount = total.get("costUsd")
    if isinstance(amount, int | float) and not isinstance(amount, bool):
        line += f", ${amount:.2f}"
    return line


def render_text(report: Mapping[str, Any]) -> str:
    """Render a short plain report for ``queue since``."""

    lines = [
        f"since {report.get('window')}: {report.get('since') or '-'} -> {report.get('now')}",
        f"merged ({len(report.get('merged') or [])})",
    ]
    for item in report.get("merged") or []:
        lines.append(f"  {item.get('id')}  {item.get('title') or ''}  {item.get('at')}")
    lines.append(f"stuck ({len(report.get('stuck') or [])})")
    for item in report.get("stuck") or []:
        lines.append(
            f"  {item.get('id')}  {item.get('state')}  {item.get('reason') or ''}"
            f"  {item.get('at') or '-'}"
        )
    lines.append(f"waiting on you ({len(report.get('waiting_on_you') or [])})")
    for item in report.get("waiting_on_you") or []:
        lines.append(
            f"  {item.get('task_id')}  {item.get('reason') or ''}"
            f"  unblocks {item.get('unblocks', 0)}"
        )
    lines.append(_cost_line(report))
    lines.append("pushed: no")
    return "\n".join(lines)
