"""JSON endpoints for the queue board (plan Task 28b, parts 1 and 2).

Every handler calls the same functions the ``pitwall agents queue`` commands
call, so the page shows exactly what the operator sees on the terminal. The
read handlers never write and never mark anything seen; the write handlers call
the command functions themselves, with the same validation and the same lock.
No subprocess runs. Domain refusals become :class:`BoardRequestError` so the
transport answers with a status and a message instead of a traceback.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Any, cast

from .board import BoardRequestError, Routes
from .checks import ChecksError, build_report
from .checks import dismiss as dismiss_check
from .checks import restore as restore_check
from .decisions import answer, open_decisions
from .evidence import GateRunLog
from .guards import GuardsError, did_not_hold, guard_measures, read_registry
from .inspection import InspectionError, incidents
from .inspection import snooze as snooze_inspection
from .queue_store import QueueError, QueueStore
from .run_store import utc_now
from .since import render_text as render_since_text
from .since import since_report
from .workspace import WorkspaceError

__all__ = ["board_routes"]

_DEFAULT_REGISTRY = ".pitwall/guards.json"
_DEFAULT_WINDOW_DAYS = 30
_DEFAULT_SNOOZE_DAYS = 14
_MAX_SNOOZE_DAYS = 365
_REPEATED_STATES = frozenset({"proposed", "pending", "held"})
_COST_WORDS = ("cost", "spend", "price")


def _strip_cost(value: Any) -> Any:
    """Drop every cost-shaped field, at any depth, from a response."""

    if isinstance(value, Mapping):
        return {
            str(key): _strip_cost(item)
            for key, item in value.items()
            if not any(word in str(key).lower() for word in _COST_WORDS)
        }
    if isinstance(value, (list, tuple)):
        return [_strip_cost(item) for item in value]
    return value


def _serve(build: Any) -> dict[str, Any]:
    try:
        result = build()
    except BoardRequestError:
        raise
    except (QueueError, ChecksError, GuardsError, WorkspaceError, InspectionError) as exc:
        raise BoardRequestError(409, str(exc)) from exc
    except ValueError as exc:
        raise BoardRequestError(400, str(exc)) from exc
    stripped = _strip_cost(result)
    if not isinstance(stripped, dict):
        raise BoardRequestError(500, "endpoint produced no document")
    return stripped


def _text_field(body: Mapping[str, Any], name: str) -> str:
    value = body.get(name)
    if not isinstance(value, str) or not value:
        raise BoardRequestError(400, f"{name} must be a non-empty string")
    return value


def _snooze_days(body: Mapping[str, Any]) -> int:
    value = body.get("days", _DEFAULT_SNOOZE_DAYS)
    if isinstance(value, bool) or not isinstance(value, int):
        raise BoardRequestError(400, "days must be an integer from 1 to 365")
    if not 1 <= value <= _MAX_SNOOZE_DAYS:
        raise BoardRequestError(400, "days must be an integer from 1 to 365")
    return value


def _write(action: Callable[[], None]) -> dict[str, Any]:
    action()
    return {"ok": True}


def _queue_document(env: Mapping[str, str], repo_root: Path) -> dict[str, Any]:
    return QueueStore(env, Path(repo_root)).read()


def _tasks(document: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    return [task for task in document.get("tasks") or [] if isinstance(task, Mapping)]


def _decision_summary(root: Path, dispatch_id: str) -> dict[str, Any] | None:
    from .dispatch import read_decision
    from .profiles_resolve import read_group_decision

    doc, _reason = read_decision(root / "runs" / dispatch_id)
    if doc is None:
        return None
    trace = doc.get("trace")
    if not isinstance(trace, Mapping):
        return None
    group_id = doc.get("groupId")
    group_doc = (
        read_group_decision(root, group_id) if isinstance(group_id, str) and group_id else None
    )
    skipped: list[dict[str, Any]] = []
    seen_routes: set[str] = set()
    if isinstance(group_doc, Mapping):
        for member in group_doc.get("members") or ():
            if not isinstance(member, Mapping):
                continue
            reasons = [str(r) for r in (member.get("skipReasons") or ()) if r]
            if not reasons:
                continue
            route_name = str(member.get("route") or "")
            seen_routes.add(route_name)
            skipped.append(
                {
                    "route": member.get("route"),
                    "skipReasons": reasons,
                    "rest": member.get("rest"),
                    "policyRefusal": member.get("policyRefusal"),
                }
            )
    for cand in trace.get("candidates") or ():
        if not isinstance(cand, Mapping):
            continue
        reasons = [str(r) for r in (cand.get("skipReasons") or ()) if r]
        if not reasons:
            continue
        route_name = str(cand.get("route") or "")
        if route_name in seen_routes:
            continue
        seen_routes.add(route_name)
        skipped.append(
            {
                "route": cand.get("route"),
                "skipReasons": reasons,
                "rest": cand.get("rest"),
            }
        )
    pol = trace.get("policy")
    pol_summary: dict[str, Any] | None = None
    if isinstance(pol, Mapping):
        rem = {
            str(k): v
            for k, v in (pol.get("remaining") or {}).items()
            if not any(word in str(k).lower() for word in _COST_WORDS)
        }
        pol_summary = {"digest": pol.get("digest"), "remaining": rem}
    return {
        "dispatchId": doc.get("dispatchId"),
        "workflowId": doc.get("workflowId"),
        "taskId": doc.get("taskId"),
        "queueTaskId": doc.get("queueTaskId"),
        "groupId": group_id,
        "attempt": doc.get("attempt"),
        "parentDispatchId": doc.get("parentDispatchId"),
        "snapshotDigest": doc.get("snapshotDigest"),
        "requested": trace.get("requested"),
        "kind": trace.get("kind"),
        "chosen": trace.get("chosen"),
        "abstained": trace.get("abstained"),
        "skipped": skipped,
        "policy": pol_summary,
    }


def _queue(env: Mapping[str, str], repo_root: Path) -> dict[str, Any]:
    document = _queue_document(env, repo_root)
    tasks: list[dict[str, Any]] = []
    for task in _tasks(document):
        item: dict[str, Any] = {
            "id": task.get("id"),
            "title": task.get("title"),
            "state": task.get("state"),
            "dependsOn": list(task.get("dependsOn") or []),
        }
        for field in ("route", "round", "source"):
            if field in task:
                item[field] = task[field]
        reason = task.get("reason", task.get("parkReason"))
        if reason is not None:
            item["reason"] = reason
        if task.get("attempts"):
            from .result import inspect_decision
            from .run_store import state_root

            dispatch_id = task["attempts"][-1].get("dispatchId")
            if (
                isinstance(dispatch_id, str)
                and Path(dispatch_id).name == dispatch_id
                and dispatch_id not in {"", ".", ".."}
            ):
                root = state_root(env)
                item["decision"] = inspect_decision(root / "runs" / dispatch_id, task=task)
                summary = _decision_summary(root, dispatch_id)
                if summary is not None:
                    item["routingDecision"] = summary
        tasks.append(item)
    return {"tasks": tasks, "queueId": document.get("queueId"), "base": document.get("base")}


def _decisions(env: Mapping[str, str], repo_root: Path) -> dict[str, Any]:
    document = _queue_document(env, repo_root)
    by_id = {str(task.get("id")): task for task in _tasks(document)}
    decisions: list[dict[str, Any]] = []
    for decision in open_decisions(document, now=utc_now(), env=env):
        item: dict[str, Any] = {
            "taskId": decision.task_id,
            "reason": decision.reason,
            "evidence": decision.evidence,
            "recommendation": decision.recommendation,
            "unblocks": decision.unblocks,
        }
        task = by_id.get(decision.task_id, {})
        title = task.get("title")
        if isinstance(title, str):
            item["title"] = title
        if decision.options:
            item["options"] = list(decision.options)
        decisions.append(item)
    return {"decisions": decisions}


def _window_days(config: Mapping[str, Any]) -> int:
    value = config.get("windowDays", _DEFAULT_WINDOW_DAYS)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return _DEFAULT_WINDOW_DAYS
    return value


def _registry_path(config: Mapping[str, Any]) -> str:
    value = config.get("registryPath", _DEFAULT_REGISTRY)
    return value if isinstance(value, str) and value else _DEFAULT_REGISTRY


def _checks(env: Mapping[str, str], repo_root: Path) -> dict[str, Any]:
    root = Path(repo_root)
    store = QueueStore(env, root)
    report = build_report(env, root)
    config = store.config().get("inspection")
    inspection_config = config if isinstance(config, Mapping) else {}
    registry = read_registry(root, _registry_path(inspection_config))
    rows = list(GateRunLog(store.directory).rows())
    guards: list[dict[str, Any]] = []
    for entry in registry["guards"]:
        guards.append(
            {
                "id": entry["id"],
                "title": entry["title"],
                "explanation": entry["explanation"],
                "kind": entry["kind"],
                "state": entry["state"],
                "measures": guard_measures(entry, rows),
            }
        )
    document = _queue_document(env, root)
    repeated = [
        {
            "taskId": task.get("id"),
            "title": task.get("title"),
            "state": task.get("state"),
            "source": task.get("source"),
        }
        for task in _tasks(document)
        if task.get("source") == "inspection" and task.get("state") in _REPEATED_STATES
    ]
    found = incidents(rows, now=utc_now(), window_days=_window_days(inspection_config))
    return {
        "report": report,
        "guards": guards,
        "repeated": repeated,
        "didNotHold": did_not_hold(registry["guards"], cast(Iterable[Any], found)),
    }


def _since(env: Mapping[str, str], repo_root: Path) -> dict[str, Any]:
    report = since_report(env, Path(repo_root), window="last-seen", mark=False)
    lines = [
        line
        for line in render_since_text(report).splitlines()
        if not line.lower().startswith("cost")
    ]
    return {"text": "\n".join(lines), "report": report}


def board_routes(env: Mapping[str, str], repo_root: Path) -> Routes:
    """The GET read routes and POST write routes the board page calls."""

    root = Path(repo_root)

    def queue_endpoint(_body: dict[str, Any]) -> dict[str, Any]:
        return _serve(lambda: _queue(env, root))

    def decisions_endpoint(_body: dict[str, Any]) -> dict[str, Any]:
        return _serve(lambda: _decisions(env, root))

    def checks_endpoint(_body: dict[str, Any]) -> dict[str, Any]:
        return _serve(lambda: _checks(env, root))

    def since_endpoint(_body: dict[str, Any]) -> dict[str, Any]:
        return _serve(lambda: _since(env, root))

    def answer_endpoint(body: dict[str, Any]) -> dict[str, Any]:
        task_id = _text_field(body, "taskId")
        choice = _text_field(body, "choice")
        return _serve(lambda: _write(lambda: answer(env, root, task_id, choice)))

    def approve_endpoint(body: dict[str, Any]) -> dict[str, Any]:
        task_id = _text_field(body, "taskId")
        return _serve(lambda: _write(lambda: QueueStore(env, root).approve(task_id)))

    def cancel_endpoint(body: dict[str, Any]) -> dict[str, Any]:
        task_id = _text_field(body, "taskId")
        return _serve(lambda: _write(lambda: QueueStore(env, root).cancel(task_id)))

    def dismiss_endpoint(body: dict[str, Any]) -> dict[str, Any]:
        key = _text_field(body, "key")
        return _serve(lambda: _write(lambda: dismiss_check(env, root, key)))

    def restore_endpoint(body: dict[str, Any]) -> dict[str, Any]:
        key = _text_field(body, "key")
        return _serve(lambda: _write(lambda: restore_check(env, root, key)))

    def snooze_endpoint(body: dict[str, Any]) -> dict[str, Any]:
        task_id = _text_field(body, "taskId")
        days = _snooze_days(body)
        return _serve(lambda: _write(lambda: snooze_inspection(env, root, task_id, days)))

    return {
        ("GET", "/api/queue"): queue_endpoint,
        ("GET", "/api/decisions"): decisions_endpoint,
        ("GET", "/api/checks"): checks_endpoint,
        ("GET", "/api/since"): since_endpoint,
        ("POST", "/api/answer"): answer_endpoint,
        ("POST", "/api/approve"): approve_endpoint,
        ("POST", "/api/cancel"): cancel_endpoint,
        ("POST", "/api/checks/dismiss"): dismiss_endpoint,
        ("POST", "/api/checks/restore"): restore_endpoint,
        ("POST", "/api/inspection/snooze"): snooze_endpoint,
    }
