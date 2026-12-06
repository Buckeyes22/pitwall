"""``pitwall agents queue``: the persistent project queue's command surface.

The commands are thin: they read the file the maintainer names, call
:class:`~pitwall.agents.queue_store.QueueStore` or
:func:`~pitwall.agents.queue_runner.run_queue`, and print a line. Domain
refusals exit 1; argparse owns usage errors (exit 2). ``doctor`` reports and
never deletes.
"""

from __future__ import annotations

import fcntl
import json
import os
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from .decisions import answer, open_decisions
from .landing import BaseHealth
from .push_check import register_push_check, run_push_check
from .queue_runner import run_queue, wait_for_attention
from .queue_store import QueueError, QueueStore
from .run_store import TERMINAL_STATES, state_root, utc_now
from .scheduler import WorkflowRunError
from .since import render_text as render_since_text
from .since import since_report
from .workspace import WorkspaceError

__all__ = ["add_queue_commands", "add_tasks", "handle_queue", "show_payload"]

_CONFIG_SECTIONS = ("gates", "push", "inspection", "concurrency")
_SETTABLE = (
    "priority",
    "title",
    "dependsOn",
    "mode",
    "route",
    "gates",
    "merge",
    "maxFixRounds",
    "brief",
    "prompt",
    "timeoutSeconds",
)
_DEFAULT_MAX_CONCURRENCY = 5


def add_queue_commands(subparsers: Any) -> None:
    """Register ``pitwall agents queue`` and its subcommands."""

    queue = subparsers.add_parser(
        "queue",
        help="Manage the repository's persistent project queue.",
    )
    commands = queue.add_subparsers(dest="queue_command", required=True)

    add = commands.add_parser("add", help="Add tasks from a JSON file.")
    add.add_argument("--file", required=True, type=Path)

    show = commands.add_parser("show", help="Show the queue and its configuration.")
    show.add_argument("--json", action="store_true", dest="json_output")

    set_parser = commands.add_parser(
        "set", help="Change a task field, or replace a configuration section from a JSON file."
    )
    set_parser.add_argument("target", metavar="id|section")
    set_parser.add_argument("values", nargs="*", metavar="key=value|json-file")

    approve = commands.add_parser("approve", help="Move a proposed task to pending.")
    approve.add_argument("task_id")
    cancel = commands.add_parser("cancel", help="Cancel a task that has not merged.")
    cancel.add_argument("task_id")

    run = commands.add_parser("run", help="Run ready tasks in the foreground.")
    run.add_argument("--max-concurrency", type=int, dest="max_concurrency")

    wait = commands.add_parser("wait", help="Block until the queue needs a decision or is idle.")
    wait.add_argument("--timeout", type=float)

    explain = commands.add_parser("explain", help="Show the one rule holding a task.")
    explain.add_argument("task_id")

    decide = commands.add_parser("decide", help="List the open decisions that need you.")
    decide.add_argument("--json", action="store_true", dest="json_output")

    answer_parser = commands.add_parser("answer", help="Answer a parked task's decision.")
    answer_parser.add_argument("task_id")
    answer_parser.add_argument("choice")

    since_parser = commands.add_parser(
        "since", help="Report what finished, what is stuck and what cost while you were away."
    )
    since_parser.add_argument(
        "--window",
        choices=("last-seen", "24h", "7d"),
        default="last-seen",
        help="How far back to look (default: since the last mark).",
    )
    since_parser.add_argument("--json", action="store_true", dest="json_output")
    since_parser.add_argument(
        "--mark", action="store_true", help="Remember this moment as the next last-seen point."
    )

    register_push_check(commands)

    commands.add_parser("doctor", help="Report queue state problems without changing anything.")


def add_tasks(env: Mapping[str, str], repo_root: Path, tasks: Any) -> list[str]:
    """Validate and add tasks exactly as the CLI does; shared with the MCP tool."""

    if isinstance(tasks, Mapping):
        if "tasks" not in tasks:
            raise QueueError("tasks must be a list or an object with a tasks list")
        tasks = tasks["tasks"]
    if isinstance(tasks, str | bytes) or not isinstance(tasks, Sequence) or not tasks:
        raise QueueError("tasks must be a non-empty sequence of objects")
    return QueueStore(env, Path(repo_root)).add(tasks)


def show_payload(env: Mapping[str, str], repo_root: Path) -> dict[str, Any]:
    """The stored queue document plus the effective configuration."""

    store = QueueStore(env, Path(repo_root))
    document = store.read()
    return {**document, "config": store.config()}


def _load_json_file(path: Path) -> Any:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise QueueError(f"cannot read {path}: {exc}") from exc
    try:
        return json.loads(text)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise QueueError(f"{path} is not valid JSON: {exc}") from exc


def _parse_value(raw: str) -> Any:
    try:
        return json.loads(raw)
    except json.JSONDecodeError, UnicodeDecodeError:
        return raw


def _render_table(document: Mapping[str, Any]) -> None:
    print("ID\tSTATE\tPRIORITY\tMODE\tDEPS\tTITLE")
    for record in document.get("tasks") or []:
        deps = ",".join(record.get("dependsOn") or []) or "-"
        print(
            f"{record['id']}\t{record.get('state')}\t{record.get('priority', 0)}"
            f"\t{record.get('mode', '-')}\t{deps}\t{record.get('title') or ''}"
        )


def _handle_add(args: Any, env: Mapping[str, str], repo_root: Path) -> int:
    for task_id in add_tasks(env, repo_root, _load_json_file(Path(args.file))):
        print(task_id)
    return 0


def _handle_show(args: Any, env: Mapping[str, str], repo_root: Path) -> int:
    payload = show_payload(env, repo_root)
    if args.json_output:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        _render_table(payload)
    return 0


def _handle_set(args: Any, env: Mapping[str, str], repo_root: Path) -> int:
    target = str(args.target)
    values = [str(value) for value in args.values]
    store = QueueStore(env, Path(repo_root))
    if target in _CONFIG_SECTIONS:
        if len(values) != 1:
            print(
                "pitwall agents: queue set <section> needs exactly one JSON file",
                file=sys.stderr,
            )
            return 2
        value = _load_json_file(Path(values[0]))
        if not isinstance(value, Mapping):
            raise QueueError(f"configuration section {target} must be an object")
        store.set_config(target, value)
        return 0
    if not values:
        print("pitwall agents: queue set <id> needs at least one key=value", file=sys.stderr)
        return 2
    fields: dict[str, Any] = {}
    for item in values:
        key, separator, raw = item.partition("=")
        if not separator or not key:
            print(f"pitwall agents: queue set expects key=value, got {item!r}", file=sys.stderr)
            return 2
        if key not in _SETTABLE:
            print(f"pitwall agents: {key} is not a settable queue field", file=sys.stderr)
            return 1
        fields[key] = _parse_value(raw)
    store.set(target, **fields)
    return 0


def _handle_approve(args: Any, env: Mapping[str, str], repo_root: Path) -> int:
    QueueStore(env, Path(repo_root)).approve(str(args.task_id))
    print(f"approved {args.task_id}")
    return 0


def _handle_cancel(args: Any, env: Mapping[str, str], repo_root: Path) -> int:
    QueueStore(env, Path(repo_root)).cancel(str(args.task_id))
    print(f"cancelled {args.task_id}")
    return 0


def _human_age(seconds: float) -> str:
    total = int(max(0.0, seconds))
    if total < 60:
        return f"{total}s"
    minutes = total // 60
    if minutes < 60:
        return f"{minutes}m"
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return f"{hours}h {minutes}m" if minutes else f"{hours}h"
    days, hours = divmod(hours, 24)
    return f"{days}d {hours}h" if hours else f"{days}d"


def _handle_decide(args: Any, env: Mapping[str, str], repo_root: Path) -> int:
    decisions = open_decisions(QueueStore(env, Path(repo_root)).read(), now=utc_now(), env=env)
    if args.json_output:
        payload = [
            {
                "task_id": decision.task_id,
                "reason": decision.reason,
                "unblocks": decision.unblocks,
                "age_seconds": decision.age_seconds,
                "question": decision.question,
                "evidence": decision.evidence,
                "recommendation": decision.recommendation,
            }
            for decision in decisions
        ]
        print(json.dumps(payload, indent=2, sort_keys=True))
        return 0
    if not decisions:
        print("no open decisions")
        return 0
    for index, decision in enumerate(decisions, start=1):
        print(
            f"{index}. {decision.task_id}  {decision.reason}"
            f"  unblocks {decision.unblocks}  waiting {_human_age(decision.age_seconds)}"
        )
        print(f"   question: {decision.question}")
        print(f"   evidence: {decision.evidence}")
        print(f"   recommended: {decision.recommendation}")
    return 0


def _handle_answer(args: Any, env: Mapping[str, str], repo_root: Path) -> int:
    answer(env, Path(repo_root), str(args.task_id), str(args.choice))
    print(f"answered {args.task_id}")
    return 0


def _handle_since(args: Any, env: Mapping[str, str], repo_root: Path) -> int:
    report = since_report(
        env,
        Path(repo_root),
        window=str(args.window),
        mark=bool(args.mark),
    )
    if args.json_output:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(render_since_text(report))
    return 0


def _handle_run(args: Any, env: Mapping[str, str], repo_root: Path) -> int:
    snapshot = run_queue(env, Path(repo_root), max_concurrency=args.max_concurrency)
    tasks = snapshot.get("tasks") or {}
    counts = {"failed": 0, "parked": 0, "held": 0}
    for record in tasks.values():
        if isinstance(record, Mapping) and record.get("state") in counts:
            counts[str(record.get("state"))] += 1
    print(
        f"{len(tasks)} task(s); {counts['failed']} failed;"
        f" {counts['parked']} parked; {counts['held']} held"
    )
    if counts["parked"]:
        print("run 'pitwall agents queue decide' to see open decisions")
    return 1 if counts["failed"] else 0


def _handle_wait(args: Any, env: Mapping[str, str], repo_root: Path) -> int:
    attention = wait_for_attention(env, Path(repo_root), timeout_seconds=args.timeout)
    print(attention)
    return 1 if attention == "timeout" else 0


def _route_provider(record: Mapping[str, Any]) -> str | None:
    route = record.get("route")
    if isinstance(route, Mapping):
        provider = route.get("provider")
        if isinstance(provider, str) and provider:
            return provider
    return None


def _blocking_ancestors(
    records: Mapping[str, Mapping[str, Any]], task_id: str
) -> list[tuple[str, str]]:
    """The parked or failed tasks *task_id* depends on, directly or transitively."""

    found: list[tuple[str, str]] = []
    seen: set[str] = set()
    stack = [str(dependency) for dependency in records.get(task_id, {}).get("dependsOn") or []]
    while stack:
        current = stack.pop()
        if current in seen:
            continue
        seen.add(current)
        record = records.get(current)
        if record is None:
            continue
        state = record.get("state")
        if state in {"parked", "failed"}:
            found.append((current, str(state)))
        stack.extend(str(dependency) for dependency in record.get("dependsOn") or [])
    return sorted(found)


def _handle_explain(args: Any, env: Mapping[str, str], repo_root: Path) -> int:
    task_id = str(args.task_id)
    store = QueueStore(env, Path(repo_root))
    records = {str(record["id"]): record for record in store.read()["tasks"]}
    record = records.get(task_id)
    if record is None:
        print(f"pitwall agents: no task {task_id} in the queue", file=sys.stderr)
        return 1

    state = record.get("state")
    if state == "parked":
        print(f"parked: {record.get('parkReason')}; answer with queue answer")
        return 0
    if state == "held":
        blockers = _blocking_ancestors(records, task_id)
        if blockers:
            named = ", ".join(
                f"{ancestor} ({blocker_state})" for ancestor, blocker_state in blockers
            )
            print(f"held by {named}")
        else:
            print("task is held")
        return 0
    if state not in {"pending", "ready"}:
        print(f"task is {state}")
        return 0
    for dependency in record.get("dependsOn") or []:
        dependency_record = records.get(str(dependency))
        if dependency_record is None:
            print(f"depends on unknown task {dependency}")
            return 0
        if dependency_record.get("state") not in {"merged", "succeeded"}:
            print(f"waits on {dependency} ({dependency_record.get('state')})")
            return 0

    if BaseHealth(store.directory).is_red():
        print("base is red; fix and land first")
        return 0

    section = store.config().get("concurrency") or {}
    maximum = section.get("maxConcurrency", _DEFAULT_MAX_CONCURRENCY)
    provider_limits = section.get("providerConcurrency") or {}
    running = [item for item in records.values() if item.get("state") == "running"]
    if len(running) >= maximum:
        print(f"concurrency limit {maximum} reached")
        return 0
    provider = _route_provider(record)
    if provider is not None and provider in provider_limits:
        provider_running = [item for item in running if _route_provider(item) == provider]
        if len(provider_running) >= provider_limits[provider]:
            print(f"provider {provider} concurrency limit {provider_limits[provider]} reached")
            return 0

    print("ready")
    return 0


def _stale_lock(lock_path: Path) -> int | None:
    """The dead holder pid recorded in *lock_path*, or ``None`` if not stale.

    An flock cannot be stale: the kernel releases it when its holder dies, and
    a normal exit leaves the empty file behind. Only a non-empty file that no
    process holds and whose recorded pid is gone is a crashed runner.
    """

    try:
        descriptor = os.open(lock_path, os.O_RDWR)
    except OSError:
        return None
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return None
        try:
            recorded = os.read(descriptor, 64).decode("ascii", errors="replace").strip()
        finally:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
    finally:
        os.close(descriptor)

    try:
        pid = int(recorded)
    except ValueError:
        return None
    if pid <= 0:
        return None
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return pid
    except OSError:
        return None
    return None


def _referenced_dispatches(document: Mapping[str, Any] | None) -> set[str]:
    referenced: set[str] = set()
    for record in (document or {}).get("tasks") or []:
        if not isinstance(record, Mapping):
            continue
        for attempt in record.get("attempts") or []:
            if isinstance(attempt, Mapping) and isinstance(attempt.get("dispatchId"), str):
                referenced.add(attempt["dispatchId"])
    return referenced


def _orphaned_worktrees(env: Mapping[str, str], referenced: set[str]) -> list[Path]:
    root = state_root(env)
    worktrees = root / "worktrees"
    if not worktrees.is_dir():
        return []
    orphaned: list[Path] = []
    for entry in sorted(worktrees.iterdir()):
        if not entry.is_dir() or entry.name in referenced:
            continue
        try:
            document = json.loads((root / "runs" / entry.name / "run.json").read_text())
        except OSError, ValueError:
            orphaned.append(entry)
            continue
        state = document.get("state") if isinstance(document, Mapping) else None
        if state in TERMINAL_STATES:
            orphaned.append(entry)
    return orphaned


def _handle_doctor(env: Mapping[str, str], repo_root: Path) -> int:
    store = QueueStore(env, Path(repo_root))
    problems: list[str] = []
    document: Mapping[str, Any] | None = None
    try:
        document = store.read()
    except QueueError as exc:
        problems.append(f"queue.json: {exc}")
    try:
        store.config()
    except (QueueError, ValueError) as exc:
        problems.append(f"config.json: {exc}")

    run_path = store.directory / "run.json"
    if run_path.is_file():
        try:
            run_document = json.loads(run_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            problems.append(f"run.json: {exc}")
        else:
            if not isinstance(run_document, Mapping):
                problems.append("run.json: the document is not an object")

    lock_path = store.directory / "runner.lock"
    dead_pid = _stale_lock(lock_path) if lock_path.is_file() else None
    if dead_pid is not None:
        problems.append(f"stale runner lock (pid {dead_pid} is gone): {lock_path}")

    if store.directory.is_dir():
        for path in sorted(store.directory.rglob("*.tmp")):
            problems.append(f"stale temporary file: {path}")

    for path in _orphaned_worktrees(env, _referenced_dispatches(document)):
        problems.append(f"orphaned worktree: {path}")

    for problem in problems:
        print(problem)
    print("note: a queue directory shared across machines is unsupported")
    return 1 if problems else 0


def handle_queue(args: Any, env: Mapping[str, str]) -> int:
    """Run one queue command; the repository is the current working directory."""

    repo_root = Path.cwd()
    command = args.queue_command
    try:
        if command == "add":
            return _handle_add(args, env, repo_root)
        if command == "show":
            return _handle_show(args, env, repo_root)
        if command == "set":
            return _handle_set(args, env, repo_root)
        if command == "approve":
            return _handle_approve(args, env, repo_root)
        if command == "cancel":
            return _handle_cancel(args, env, repo_root)
        if command == "run":
            return _handle_run(args, env, repo_root)
        if command == "wait":
            return _handle_wait(args, env, repo_root)
        if command == "explain":
            return _handle_explain(args, env, repo_root)
        if command == "decide":
            return _handle_decide(args, env, repo_root)
        if command == "answer":
            return _handle_answer(args, env, repo_root)
        if command == "since":
            return _handle_since(args, env, repo_root)
        if command == "push-check":
            return run_push_check(args, env, repo_root)
        if command == "doctor":
            return _handle_doctor(env, repo_root)
        raise QueueError(f"unknown queue command {command!r}")
    except (QueueError, WorkflowRunError, OSError, ValueError, WorkspaceError) as exc:
        print(f"pitwall agents: {exc}", file=sys.stderr)
        return 1
