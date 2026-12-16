"""Parking, ranked decisions and answers for the project queue (spec 7.1 and 7.2).

A queue task that cannot go on is parked with a reason code and its transitive
dependents are held. :func:`open_decisions` turns every parked task into one
ranked :class:`Decision`; :func:`answer` either writes the chosen option through
the dispatch mailbox (for an unanswered ask) or prepares the task's next step so
the runner dispatches a fresh executor attempt.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .mailbox import Mailbox
from .queue_store import QueueError, QueueStore
from .run_store import state_root, utc_now

__all__ = ["REASONS", "Decision", "answer", "open_decisions", "park", "release"]

REASONS = (
    "fix_rounds_exhausted",
    "merge_conflict",
    "ask_unanswered",
    "base_red",
    "route_down",
    "gate_command_needed",
    "guard_report_invalid",
)

_PARK_FIELDS = ("parkReason", "parkDetail", "parkedAt")
_BLOCKING_ANCESTOR_STATES = frozenset({"parked", "failed"})
_HELD_FROM_STATES = frozenset({"pending", "ready"})


@dataclass(frozen=True)
class Decision:
    """One parked task waiting on the operator, with the evidence to judge it."""

    task_id: str
    reason: str
    unblocks: int
    age_seconds: float
    question: str
    evidence: str
    recommendation: str
    options: tuple[str, ...] = ()


def _records(state: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    records: dict[str, dict[str, Any]] = {}
    for record in state["tasks"]:
        if isinstance(record, dict) and isinstance(record.get("id"), str):
            records[str(record["id"])] = record
    return records


def _task(state: Mapping[str, Any], task_id: str) -> dict[str, Any]:
    records: list[dict[str, Any]] = state["tasks"]
    for record in records:
        if record.get("id") == task_id:
            return record
    raise QueueError(f"no task {task_id} in the queue")


def _children(records: Mapping[str, Mapping[str, Any]]) -> dict[str, list[str]]:
    children: dict[str, list[str]] = {task_id: [] for task_id in records}
    for task_id, record in records.items():
        for dependency in record.get("dependsOn") or []:
            if dependency in children:
                children[dependency].append(task_id)
    return children


def _descendants(state: Mapping[str, Any], task_id: str) -> list[str]:
    """Every task that depends on *task_id*, directly or transitively."""

    records = _records(state)
    children = _children(records)
    found: list[str] = []
    seen: set[str] = set()
    stack = list(children.get(task_id, []))
    while stack:
        current = stack.pop()
        if current in seen:
            continue
        seen.add(current)
        found.append(current)
        stack.extend(children.get(current, []))
    return found


def _ancestors(records: Mapping[str, Mapping[str, Any]], task_id: str) -> set[str]:
    """Every task *task_id* depends on, directly or transitively."""

    found: set[str] = set()
    stack = list(records.get(task_id, {}).get("dependsOn") or [])
    while stack:
        current = stack.pop()
        if current in found or current not in records:
            continue
        found.add(current)
        stack.extend(records[current].get("dependsOn") or [])
    return found


def park(state: dict[str, Any], task_id: str, reason: str, *, detail: str) -> None:
    """Park *task_id* for *reason* and hold its transitive dependents.

    Only pending or ready dependents are held; a dependent already merged,
    failed, cancelled or running keeps the state the runner gave it.
    """

    if reason not in REASONS:
        raise QueueError(f"unknown park reason {reason!r}; expected one of {', '.join(REASONS)}")
    task = _task(state, task_id)
    task["state"] = "parked"
    task["parkReason"] = reason
    task["parkDetail"] = detail
    task["parkedAt"] = utc_now()
    records = _records(state)
    for dependent_id in _descendants(state, task_id):
        dependent = records[dependent_id]
        if dependent.get("state") in _HELD_FROM_STATES:
            dependent["state"] = "held"


def release(state: dict[str, Any], task_id: str) -> None:
    """Return *task_id* to pending and resume held dependents with no blocker left."""

    task = _task(state, task_id)
    task["state"] = "pending"
    for field in _PARK_FIELDS:
        task.pop(field, None)
    records = _records(state)
    for dependent_id in _descendants(state, task_id):
        dependent = records[dependent_id]
        if dependent.get("state") != "held":
            continue
        blocked = any(
            records.get(ancestor, {}).get("state") in _BLOCKING_ANCESTOR_STATES
            for ancestor in _ancestors(records, dependent_id)
        )
        if not blocked:
            dependent["state"] = "pending"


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


def _age_seconds(parked_at: Any, now: Any) -> float:
    then = _parse_time(parked_at)
    moment = _parse_time(now)
    if then is None or moment is None:
        return 0.0
    return max(0.0, (moment - then).total_seconds())


def _detail_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    return json.dumps(value, sort_keys=True)


def _command_text(command: Any) -> str:
    if isinstance(command, list | tuple):
        return " ".join(str(part) for part in command)
    return str(command)


def _proposal_text(proposal: Mapping[str, Any]) -> str:
    """Render a gate proposal as ``quick: <cmd>; <cmd>`` instead of raw JSON."""

    sections = []
    for name, commands in proposal.items():
        if isinstance(commands, list | tuple):
            rendered = "; ".join(_command_text(command) for command in commands)
        else:
            rendered = _command_text(commands)
        sections.append(f"{name}: {rendered}")
    return "\n".join(sections)


def _evidence_text(value: Any) -> str:
    parsed = value
    if isinstance(value, str):
        stripped = value.strip()
        if stripped.startswith("{"):
            try:
                parsed = json.loads(stripped)
            except json.JSONDecodeError:
                parsed = value
    if isinstance(parsed, Mapping):
        return _proposal_text(parsed)[:2000]
    return _detail_text(value)[:2000]


def _with_failure(recommendation: str, detail: str) -> str:
    if not detail:
        return recommendation
    line = detail.splitlines()[0] if detail.splitlines() else ""
    return f"{recommendation} (last failure: {line[:160]})"


def _rest_timestamp(park_detail: str | None) -> str | None:
    """The timestamp after ``rests until`` in a park detail, up to ``;``, ``]`` or a space.

    ``_park_detail`` writes the rest as ``[quota; rests until <timestamp>]``, so
    the closing bracket can follow the timestamp directly.
    """

    if not isinstance(park_detail, str):
        return None
    marker = "rests until "
    index = park_detail.find(marker)
    if index == -1:
        return None
    rest = park_detail[index + len(marker) :]
    for position, character in enumerate(rest):
        if character == ";" or character == "]" or character.isspace():
            rest = rest[:position]
            break
    return rest or None


def _question(reason: str, title: str, task_id: str, park_detail: str | None = None) -> str:
    if reason == "fix_rounds_exhausted":
        return (
            f"Fix rounds are exhausted for {title} ({task_id}); retry, edit the brief, or cancel?"
        )
    if reason == "merge_conflict":
        return f"The merge has a conflict for {title} ({task_id}); retry, or cancel?"
    if reason == "ask_unanswered":
        return f"{title} ({task_id}) is waiting on an unanswered ask."
    if reason == "base_red":
        return f"The base is red for {title} ({task_id}); retry when it is green?"
    if reason == "route_down":
        rest = _rest_timestamp(park_detail)
        if rest is not None:
            return (
                f"The last attempt for {title} ({task_id}) reported resting until {rest}. "
                "Retry or cancel?"
            )
        return f"The route is down for {title} ({task_id}); retry?"
    if reason == "gate_command_needed":
        return f"Gate commands need approval for {title} ({task_id}); accept them?"
    if reason == "guard_report_invalid":
        return (
            f"The guard report for {title} ({task_id}) is missing or invalid; "
            "retry, or skip the guard?"
        )
    return f"{title} ({task_id}) needs a decision."


def _dispatch_id(task: Mapping[str, Any]) -> str | None:
    paused = task.get("pausedDispatchId")
    if isinstance(paused, str) and paused:
        return paused
    attempts = task.get("attempts")
    if isinstance(attempts, list):
        for attempt in reversed(attempts):
            if isinstance(attempt, Mapping):
                dispatch = attempt.get("dispatchId")
                if isinstance(dispatch, str) and dispatch:
                    return dispatch
    return None


def _open_ask(
    env: Mapping[str, str], task: Mapping[str, Any]
) -> tuple[Mailbox, dict[str, Any]] | None:
    dispatch = _dispatch_id(task)
    if dispatch is None:
        return None
    box = Mailbox(state_root(env) / "runs" / dispatch, dispatch)
    pending = box.pending_asks()
    if not pending:
        return None
    return box, pending[0]


def _ask_evidence(ask: Mapping[str, Any], fallback: str) -> str:
    options = ask.get("context", {}).get("options", [])
    rendered = [
        f"{option.get('id')}: {option.get('text')}"
        for option in options
        if isinstance(option, Mapping)
    ]
    return ", ".join(rendered) if rendered else fallback


def _ask_recommendation(ask: Mapping[str, Any]) -> str:
    default = ask.get("default")
    if isinstance(default, str) and default:
        return default
    for option in ask.get("context", {}).get("options", []):
        if isinstance(option, Mapping) and isinstance(option.get("id"), str):
            return str(option["id"])
    return "abort"


def _recommendation(task: Mapping[str, Any], reason: str, ask: Mapping[str, Any] | None) -> str:
    if ask is not None:
        return _ask_recommendation(ask)
    if reason == "fix_rounds_exhausted":
        if task.get("fixRoute") is not None:
            return "retry_stronger_route"
        return "edit_brief:describe what failed"
    if reason in {"merge_conflict", "base_red"}:
        return "retry"
    if reason == "route_down":
        return "retry_stronger_route" if task.get("fixRoute") is not None else "retry"
    if reason == "gate_command_needed":
        return "yes"
    return "answer_the_ask"


def _ask_options(ask: Mapping[str, Any]) -> tuple[str, ...]:
    offered: list[str] = []
    for option in ask.get("context", {}).get("options", []):
        if isinstance(option, Mapping):
            option_id = option.get("id")
            if isinstance(option_id, str):
                offered.append(option_id)
    return tuple(offered)


def _options(
    reason: str, task: Mapping[str, Any], ask: Mapping[str, Any] | None
) -> tuple[str, ...]:
    """The choices a board button can offer; `answer` must accept each one."""

    if ask is not None:
        return _ask_options(ask)
    if reason == "fix_rounds_exhausted":
        if task.get("fixRoute") is not None:
            return ("retry", "retry_stronger_route", "cancel")
        return ("retry", "cancel")
    if reason in {"merge_conflict", "base_red", "route_down"}:
        return ("retry", "cancel")
    if reason == "gate_command_needed":
        return ("yes", "no")
    if reason == "guard_report_invalid":
        return ("retry", "skip")
    return ()


def open_decisions(
    state: dict[str, Any], *, now: str, env: Mapping[str, str] | None = None
) -> list[Decision]:
    """One decision per parked task or live waiting task, ranked the same way."""

    decisions: list[Decision] = []
    for task in state["tasks"]:
        if not isinstance(task, Mapping):
            continue
        task_state = task.get("state")
        reason = str(task.get("parkReason") or "")
        ask: Mapping[str, Any] | None = None
        if task_state == "waiting_for_answer":
            if env is None:
                continue
            opened = _open_ask(env, task)
            if opened is None:
                continue
            ask = opened[1]
            reason = "ask_unanswered"
        elif task_state != "parked":
            continue
        task_id = str(task["id"])
        detail = _detail_text(task.get("parkDetail"))
        evidence_detail = _evidence_text(task.get("parkDetail"))
        title = (
            task.get("title")
            if isinstance(task.get("title"), str) and task.get("title")
            else task_id
        )
        if ask is None and reason == "ask_unanswered" and env is not None:
            opened = _open_ask(env, task)
            if opened is not None:
                ask = opened[1]
        if ask is not None:
            question = str(
                ask.get("question")
                or _question(reason, str(title), task_id, _detail_text(task.get("parkDetail")))
            )
            evidence = _ask_evidence(ask, evidence_detail)
        else:
            question = _question(reason, str(title), task_id, _detail_text(task.get("parkDetail")))
            evidence = evidence_detail
        decisions.append(
            Decision(
                task_id=task_id,
                reason=reason,
                unblocks=len(_descendants(state, task_id)),
                age_seconds=_age_seconds(task.get("parkedAt"), now),
                question=question,
                evidence=evidence,
                recommendation=_with_failure(_recommendation(task, reason, ask), detail),
                options=_options(reason, task, ask),
            )
        )
    decisions.sort(
        key=lambda decision: (-decision.unblocks, -decision.age_seconds, decision.task_id)
    )
    return decisions


def _clear_for_retry(task: dict[str, Any]) -> None:
    """Make the last attempt non-resumable so the runner dispatches a fresh one."""

    attempts = task.get("attempts")
    if isinstance(attempts, list) and attempts and isinstance(attempts[-1], dict):
        attempts[-1]["status"] = "superseded"
    for field in ("gateRounds", "mergeState", "deliverySha", "pausedDispatchId", "waitingOn"):
        task.pop(field, None)


def _retry(state: dict[str, Any], task_id: str) -> None:
    task = _task(state, task_id)
    _clear_for_retry(task)
    release(state, task_id)


def _cancel(state: dict[str, Any], task_id: str) -> None:
    task = _task(state, task_id)
    task["state"] = "cancelled"
    for field in (*_PARK_FIELDS, "waitingOn"):
        task.pop(field, None)


def _gate_detail(task: Mapping[str, Any]) -> dict[str, Any]:
    raw = task.get("parkDetail")
    if isinstance(raw, Mapping):
        return dict(raw)
    if not isinstance(raw, str) or not raw:
        raise QueueError("gate_command_needed has no proposed gates in parkDetail")
    try:
        proposed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise QueueError(f"gate_command_needed parkDetail is not JSON: {exc}") from exc
    if not isinstance(proposed, dict):
        raise QueueError("gate_command_needed parkDetail must be a JSON object of gates")
    return proposed


def _first_line(message: str) -> str:
    lines = message.splitlines()
    return lines[0] if lines else message


def _quick_commands(gates: Mapping[str, Any]) -> list[list[str]]:
    raw = gates.get("quick")
    commands: list[list[str]] = []
    if isinstance(raw, list):
        for command in raw:
            if isinstance(command, list) and all(isinstance(item, str) for item in command):
                commands.append(list(command))
    return commands


def record_inspection_guard(
    env: Mapping[str, str], repo_root: Path, task_id: str
) -> tuple[str | None, str]:
    """Validate the report, check the gate, and record the guard.

    Returns ``(None, "")`` on success, or ``(reason, detail)`` when the task
    must be parked.
    """

    from . import guards

    try:
        argv = guards.guard_gate_argv(env, repo_root, task_id)
    except guards.GuardsError as exc:
        return "guard_report_invalid", _first_line(str(exc))
    if argv is not None:
        gates = QueueStore(env, repo_root).config()["gates"]
        configured = _quick_commands(gates if isinstance(gates, Mapping) else {})
        if argv not in configured:
            quick = [*configured, argv]
            return "gate_command_needed", json.dumps({"quick": quick})
    try:
        guards.record_guard(env, repo_root, task_id)
    except guards.GuardsError as exc:
        return "guard_report_invalid", _first_line(str(exc))
    return None, ""


def _finish_guard(state: dict[str, Any], task_id: str) -> None:
    task = _task(state, task_id)
    task["state"] = "merged"
    for field in (*_PARK_FIELDS, "guardPending"):
        task.pop(field, None)


def _answer_guard_gate(
    store: QueueStore,
    env: Mapping[str, str],
    repo_root: Path,
    task_id: str,
    choice: str,
) -> None:
    if choice == "no":
        store.edit(lambda state: _finish_guard(state, task_id))
        return
    if choice != "yes":
        raise QueueError(f"task {task_id} takes yes or no, not {choice!r}")
    gates = store.config()["gates"]
    configured = _quick_commands(gates if isinstance(gates, Mapping) else {})
    from . import guards

    try:
        argv = guards.guard_gate_argv(env, repo_root, task_id)
    except guards.GuardsError as exc:
        raise QueueError(_first_line(str(exc))) from exc
    if argv is None:
        raise QueueError(f"task {task_id} has no gate to add")
    merged = dict(gates) if isinstance(gates, Mapping) else {}
    if argv not in configured:
        configured = [*configured, argv]
    merged["quick"] = configured
    store.set_config("gates", merged)
    try:
        guards.record_guard(env, repo_root, task_id)
    except guards.GuardsError as exc:
        raise QueueError(_first_line(str(exc))) from exc
    store.edit(lambda state: _finish_guard(state, task_id))


def _answer_guard_report(
    store: QueueStore,
    env: Mapping[str, str],
    repo_root: Path,
    task_id: str,
    choice: str,
) -> None:
    if choice not in {"retry", "skip"}:
        raise QueueError(f"task {task_id} takes retry or skip, not {choice!r}")
    if choice == "skip":
        store.edit(lambda state: _finish_guard(state, task_id))
        return
    reason, detail = record_inspection_guard(env, repo_root, task_id)
    if reason == "guard_report_invalid":
        raise QueueError(detail)
    if reason == "gate_command_needed":

        def apply(state: dict[str, Any]) -> None:
            record = _task(state, task_id)
            record["guardPending"] = True
            park(state, task_id, reason, detail=detail)

        store.edit(apply)
        return
    store.edit(lambda state: _finish_guard(state, task_id))


def _write_ask_answer(
    store: QueueStore,
    task: Mapping[str, Any],
    task_id: str,
    choice: str,
) -> tuple[Mailbox, str]:
    dispatch = _dispatch_id(task)
    if dispatch is None:
        raise QueueError(f"task {task_id} is waiting on an ask without a paused dispatch")
    box = Mailbox(state_root(store.env) / "runs" / dispatch, dispatch)
    pending = box.pending_asks()
    if not pending:
        raise QueueError(f"task {task_id} has no open ask to answer")
    ask = pending[0]
    offered: list[str] = []
    for option in ask.get("context", {}).get("options", []):
        if isinstance(option, Mapping):
            option_id = option.get("id")
            if isinstance(option_id, str):
                offered.append(option_id)
    if choice not in offered:
        raise QueueError(
            f"choice {choice!r} is not offered for ask {ask['ask_id']}; "
            f"choose one of: {', '.join(offered) or 'none'}"
        )
    box.write_answer(str(ask["ask_id"]), choice=choice, answered_by="operator")
    return box, dispatch


def _answer_ask(
    store: QueueStore,
    task: Mapping[str, Any],
    task_id: str,
    choice: str,
) -> None:
    _, dispatch = _write_ask_answer(store, task, task_id, choice)

    def apply(state: dict[str, Any]) -> None:
        record = _task(state, task_id)
        record["pausedDispatchId"] = dispatch
        release(state, task_id)

    store.edit(apply)


def _answer_live_ask(
    store: QueueStore,
    task: Mapping[str, Any],
    task_id: str,
    choice: str,
) -> None:
    """Answer a task whose worker thread is still waiting; do not release the record."""

    _write_ask_answer(store, task, task_id, choice)


def answer(env: Mapping[str, str], repo_root: Path, task_id: str, choice: str) -> None:
    """Resolve a parked task or an unanswered ask and requeue what can run again."""

    store = QueueStore(env, repo_root)
    document = store.read()
    task = _task(document, task_id)
    state = task.get("state")
    reason = task.get("parkReason")
    waiting = state == "waiting_for_answer"
    if reason == "ask_unanswered" and not (waiting or state == "parked"):
        raise QueueError(f"task {task_id} is {state}, not parked and not waiting on an ask")
    if waiting and state != "parked":
        _answer_live_ask(store, task, task_id, choice)
        return
    if reason == "ask_unanswered" or waiting:
        _answer_ask(store, task, task_id, choice)
        return
    if state != "parked":
        raise QueueError(f"task {task_id} is {state}, not parked and not waiting on an ask")

    if reason == "guard_report_invalid":
        _answer_guard_report(store, env, repo_root, task_id, choice)
        return

    if reason == "gate_command_needed":
        if task.get("guardPending") is True:
            _answer_guard_gate(store, env, repo_root, task_id, choice)
            return
        if choice == "no":
            store.edit(lambda state: _cancel(state, task_id))
            return
        if choice != "yes":
            raise QueueError(f"task {task_id} takes yes or no, not {choice!r}")
        proposed = _gate_detail(task)
        if not proposed:
            raise QueueError("no proposed gates; set them with queue set gates <file>")
        store.set_config("gates", proposed)
        store.edit(lambda state: _retry(state, task_id))
        return

    if choice == "cancel":
        store.edit(lambda state: _cancel(state, task_id))
        return

    def apply(state: dict[str, Any]) -> None:
        record = _task(state, task_id)
        if choice == "retry_stronger_route":
            stronger = record.get("fixRoute")
            if stronger is None:
                raise QueueError(
                    f"no stronger route configured; set one with queue set {task_id} route=..."
                )
            record["route"] = stronger
        elif choice.startswith("edit_brief:"):
            text = choice.partition(":")[2]
            if not text.strip():
                raise QueueError("edit_brief needs the replacement brief text after the colon")
            record["prompt"] = text
            record.pop("brief", None)
        elif choice != "retry":
            raise QueueError(
                f"unknown answer {choice!r} for {task_id}; use "
                "retry, retry_stronger_route, edit_brief:<text> or cancel"
            )
        if reason == "base_red" and choice == "retry":
            # The executor already delivered gated work; only the merge is retried.
            record.pop("mergeState", None)
            release(state, task_id)
            return
        _retry(state, task_id)

    store.edit(apply)
