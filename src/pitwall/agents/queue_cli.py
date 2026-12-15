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
from .queue_runner import _attempt_failure, _failure_rest_until, run_queue, wait_for_attention
from .queue_store import QueueError, QueueStore
from .queue_user_defaults import load as load_user_queue_defaults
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
    "taskClass",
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

    config_parser = commands.add_parser(
        "config",
        help="Compare or apply the committed configuration in .pitwall/queue.json.",
    )
    config_commands = config_parser.add_subparsers(dest="config_command", required=True)
    config_status = config_commands.add_parser(
        "status", help="Report whether the committed configuration differs from this queue."
    )
    config_status.add_argument("--json", action="store_true", dest="json_output")
    config_sync = config_commands.add_parser(
        "sync", help="Apply the committed configuration to this queue."
    )
    config_sync.add_argument(
        "--trust", action="store_true", help="Apply a committed gate command change too."
    )
    config_sync.add_argument("--json", action="store_true", dest="json_output")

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

    checks = commands.add_parser("checks", help="Read the repository's checks suggestions.")
    checks.add_argument("--json", action="store_true", dest="json_output")
    checks_commands = checks.add_subparsers(dest="checks_command")
    checks_show = checks_commands.add_parser("show", help="Describe one suggestion.")
    checks_show.add_argument("key")
    checks_plan = checks_commands.add_parser(
        "plan", help="Add one investigation task for a suggestion."
    )
    checks_plan.add_argument("key")
    checks_dismiss = checks_commands.add_parser("dismiss", help="Set a suggestion aside.")
    checks_dismiss.add_argument("key")
    checks_restore = checks_commands.add_parser(
        "restore", help="Bring a dismissed suggestion back."
    )
    checks_restore.add_argument("key")
    checks_commands.add_parser("off", help="Hide checks and their marker.")
    checks_commands.add_parser("on", help="Show checks and their marker again.")
    checks_gates = checks_commands.add_parser(
        "gates", help="Propose or add gate commands for the checks the project has."
    )
    checks_gates.add_argument(
        "--apply", action="store_true", help="Write the proposed gates into the queue config."
    )
    checks_gates.add_argument(
        "--yes", action="store_true", help="Apply without asking (for non-interactive use)."
    )

    inspection = commands.add_parser(
        "inspection", help="Scan for repeated failures and snooze their tasks."
    )
    inspection_commands = inspection.add_subparsers(dest="inspection_command")
    inspection_snooze = inspection_commands.add_parser(
        "snooze", help="Hold an inspection task for a while."
    )
    inspection_snooze.add_argument("task_id")
    inspection_snooze.add_argument("--days", type=int, default=14)

    guards = commands.add_parser("guards", help="Read the guard registry and retire guards.")
    guards.add_argument("--json", action="store_true", dest="json_output")
    guards_commands = guards.add_subparsers(dest="guards_command")
    guards_retire = guards_commands.add_parser("retire", help="Mark one guard retired.")
    guards_retire.add_argument("guard_id")

    board_parser = commands.add_parser(
        "board", help="Serve the queue board on the loopback interface."
    )
    board_parser.add_argument(
        "--port", type=int, default=0, help="Port to bind (default: any free port)."
    )
    board_parser.add_argument(
        "--no-browser", action="store_true", dest="no_browser", help="Do not open a browser."
    )
    board_parser.add_argument(
        "--print-key",
        action="store_true",
        dest="print_key",
        help="Print the board key, needed to call the API by hand.",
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
    """The stored queue document plus the effective configuration and its layers."""

    store = QueueStore(env, Path(repo_root))
    document = store.read()
    config = store.config()
    user = load_user_queue_defaults(env)
    stored, raw = store._load_config()
    # A missing config.json is synthetic defaults, not a private layer.
    private_push = stored.get("push", {}) if raw is not None else {}
    private_concurrency = stored.get("concurrency", {}) if raw is not None else {}
    push_sources = {
        key: "private" if key in private_push else "user" if key in user["push"] else "default"
        for key in config["push"]
    }
    concurrency_sources = {
        key: "private" if key in private_concurrency else "user" for key in config["concurrency"]
    }
    return {
        **document,
        "config": config,
        "configSources": {"push": push_sources, "concurrency": concurrency_sources},
    }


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


def _important_open(env: Mapping[str, str], repo_root: Path) -> int:
    """Count important, undismissed suggestions without running anything."""

    from .checks import build_report

    report = build_report(env, Path(repo_root))
    if report.get("hidden"):
        return 0
    return sum(
        1
        for item in report.get("suggestions") or []
        if item.get("priority") == "important" and not item.get("dismissed")
    )


def _short_sha(value: object) -> str:
    return value[:7] if isinstance(value, str) and value else "-"


def _overview_line(summary: Mapping[str, Any]) -> str | None:
    """The one-line integration header, or ``None`` when the queue has no base."""

    base = summary.get("baseBranch")
    if not isinstance(base, str) or not base:
        return None
    merged = summary.get("mergedUnlanded")
    count = merged if isinstance(merged, int) and not isinstance(merged, bool) else 0
    segments = [
        f"base {base} @ {_short_sha(summary.get('baseSha'))}",
        f"integration {_short_sha(summary.get('integrationTip'))}",
        f"{count} merged, not landed",
    ]
    upstream = summary.get("upstream")
    if isinstance(upstream, Mapping):
        segments.append(
            f"upstream {upstream.get('ref')} +{upstream.get('ahead')}/-{upstream.get('behind')}"
        )
    health = summary.get("baseHealth")
    if isinstance(health, str) and health:
        segments.append(f"health {health}")
    return " | ".join(segments)


def _handle_show(args: Any, env: Mapping[str, str], repo_root: Path) -> int:
    from .queue_overview import overview
    from .queue_shared_config import status as shared_status

    payload = show_payload(env, repo_root)
    summary = overview(env, Path(repo_root))
    payload["overview"] = summary
    if args.json_output:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        line = _overview_line(summary)
        if line is not None:
            print(line)
        try:
            shared = shared_status(QueueStore(env, Path(repo_root)), Path(repo_root))
        except QueueError:
            shared = {"present": False, "drift": []}
        if shared["present"] and shared["drift"]:
            print(
                "committed configuration differs from this queue"
                " (run: pitwall agents queue config status)"
            )
        _render_table(payload)
        important = _important_open(env, repo_root)
        if important:
            print(f"checks: {important} important suggestion(s) open", file=sys.stderr)
    return 0


def _handle_config(args: Any, env: Mapping[str, str], repo_root: Path) -> int:
    from .queue_shared_config import status as shared_status
    from .queue_shared_config import sync as shared_sync

    store = QueueStore(env, Path(repo_root))
    command = getattr(args, "config_command", None)
    if command == "status":
        report = shared_status(store, Path(repo_root))
        if getattr(args, "json_output", False):
            print(json.dumps(report, indent=2, sort_keys=True))
        elif not report["present"]:
            print("no committed queue configuration at .pitwall/queue.json")
        elif not report["drift"] and not report["untrusted"]:
            print("in sync")
        else:
            if report["drift"]:
                print(f"drift: {', '.join(report['drift'])}")
            if report["untrusted"]:
                print(
                    "gate commands differ"
                    f" (setup {str(report['currentSetupHash'])[:12]}"
                    f" -> {str(report['committedSetupHash'])[:12]});"
                    " apply with: pitwall agents queue config sync --trust"
                )
        return 1 if report["drift"] or report["untrusted"] else 0
    if command == "sync":
        result = shared_sync(
            store,
            Path(repo_root),
            trust=bool(getattr(args, "trust", False)),
        )
        if getattr(args, "json_output", False):
            print(json.dumps(result, indent=2, sort_keys=True))
        else:
            if result["applied"]:
                print(f"applied: {', '.join(result['applied'])}")
            for item in result["skipped"]:
                print(f"skipped: {item['section']}: {item['reason']}")
            if not result["applied"] and not result["skipped"]:
                print("nothing to apply")
        return 1 if result["skipped"] else 0
    raise QueueError(f"unknown config command {command!r}")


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
    if state == "failed":
        line = "task is failed"
        failure = _attempt_failure(record)
        kind = failure.get("kind") if failure is not None else None
        if isinstance(kind, str) and kind:
            line += f": {kind}"
            until = _failure_rest_until(failure) if failure is not None else None
            if until:
                line += f"; rests until {until}"
        print(line)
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


def _render_checks(report: Mapping[str, Any]) -> None:
    if report.get("hidden"):
        print("checks are off; run 'pitwall agents queue checks on' to turn them on")
        return
    existing = list(report.get("existing") or [])
    if existing:
        print("existing checks:")
        by_kind: dict[str, list[Mapping[str, Any]]] = {}
        for entry in existing:
            by_kind.setdefault(str(entry.get("kind")), []).append(entry)
        for kind in sorted(by_kind):
            for entry in by_kind[kind]:
                print(
                    f"  {kind}: the files say {entry.get('tool')} is set up ({entry.get('source')})"
                )
    else:
        print("existing checks: none")
    open_items = [item for item in report.get("suggestions") or [] if not item.get("dismissed")]
    if open_items:
        print("open suggestions:")
        for item in open_items:
            print(f"  [{item.get('priority')}] {item.get('title')} - next: {item.get('next')}")
    else:
        print("no open suggestions")


def _render_gates_proposal(proposal: Mapping[str, Any]) -> None:
    for phase in ("quick", "full"):
        commands = proposal.get(phase) or []
        print(f"{phase}:")
        if not commands:
            print("  (none)")
        for argv in commands:
            print(f"  {' '.join(str(part) for part in argv)}")
    added = proposal.get("added") or []
    if not added:
        print("nothing to add")
        return
    print("to add:")
    for item in added:
        print(f"  {item.get('phase')}: {' '.join(str(part) for part in item.get('argv') or [])}")
        print(f"    why: {item.get('why')}")


def _handle_checks_gates(args: Any, env: Mapping[str, str], store: QueueStore) -> int:
    from .checks import apply_gates, build_report, propose_gates

    if not store.path.is_file():
        raise QueueError(
            "a queue must be created first: run 'pitwall agents queue add --file <tasks.json>'"
        )
    report = build_report(env, store.repo_root)
    proposal = propose_gates(report, store.config().get("gates") or {})
    _render_gates_proposal(proposal)
    if not args.apply:
        return 0
    if not proposal.get("added"):
        return 0
    if not args.yes:
        if not sys.stdin.isatty():
            print(
                "pitwall agents: refusing to apply gates without confirmation; pass --yes",
                file=sys.stderr,
            )
            return 1
        sys.stdout.write("Apply these gate commands? [y/N] ")
        sys.stdout.flush()
        response = sys.stdin.readline().strip().lower()
        if response not in {"y", "yes"}:
            print("pitwall agents: gates not applied", file=sys.stderr)
            return 1
    apply_gates(env, store.repo_root, proposal)
    print("gates updated")
    return 0


def _handle_checks(args: Any, env: Mapping[str, str], repo_root: Path) -> int:
    from .checks import (
        ChecksError,
        build_report,
        dismiss,
        restore,
        set_hidden,
        suggestion_detail,
        write_report,
    )

    store = QueueStore(env, Path(repo_root))
    command = getattr(args, "checks_command", None)
    if command is None:
        report = build_report(env, repo_root)
        write_report(env, repo_root, report)
        if getattr(args, "json_output", False):
            print(json.dumps(report, indent=2, sort_keys=True))
        else:
            _render_checks(report)
        return 0
    if command == "show":
        item = suggestion_detail(env, Path(repo_root), str(args.key))
        print(f"[{item['priority']}] {item['title']}")
        print(f"why: {item['why']}")
        print(f"next: {item['next']}")
        print(
            "planning this adds one task you must approve:"
            f" run 'pitwall agents queue checks plan {item['key']}' and then"
            " 'pitwall agents queue approve <id>'."
        )
        return 0
    if command == "plan":
        item = suggestion_detail(env, Path(repo_root), str(args.key))
        store = QueueStore(env, Path(repo_root))
        if not store.path.is_file():
            raise ChecksError(
                "a queue must be created first: run 'pitwall agents queue add --file <tasks.json>'"
            )
        prompt = (
            f"Write an investigation of the checks suggestion {item['key']!r}"
            f" ({item['title']}) and a plan document as your output. "
            f"{item['why']} {item['next']} "
            "Explain what you found, the change you recommend, the steps, and how "
            "it would be verified. Do not change code."
        )
        new_ids = store.add(
            [
                {
                    "title": f"Investigate checks suggestion: {item['title']}",
                    "brief": f"Investigate and plan the fix for {item['key']}.",
                    "prompt": prompt,
                    "state": "proposed",
                    "mode": "read",
                    "source": "checks",
                }
            ]
        )
        task_id = new_ids[0]
        print(task_id)
        print(f"it starts only after 'pitwall agents queue approve {task_id}'")
        return 0
    if command == "dismiss":
        dismiss(env, Path(repo_root), str(args.key))
        print(f"dismissed {args.key}")
        return 0
    if command == "restore":
        restore(env, Path(repo_root), str(args.key))
        print(f"restored {args.key}")
        return 0
    if command == "off":
        set_hidden(env, Path(repo_root), True)
        print("checks are off")
        return 0
    if command == "on":
        set_hidden(env, Path(repo_root), False)
        print("checks are on")
        return 0
    if command == "gates":
        return _handle_checks_gates(args, env, store)
    raise QueueError(f"unknown checks command {command!r}")


def _require_queue(store: QueueStore) -> None:
    if not store.path.is_file():
        raise QueueError(
            "a queue must be created first: run 'pitwall agents queue add --file <tasks.json>'"
        )


def _inspection_section(store: QueueStore) -> Mapping[str, Any]:
    raw: Any = store.config().get("inspection")
    return raw if isinstance(raw, Mapping) else {}


def _handle_inspection(args: Any, env: Mapping[str, str], repo_root: Path) -> int:
    from .inspection import scan, snooze

    store = QueueStore(env, Path(repo_root))
    _require_queue(store)
    command = getattr(args, "inspection_command", None)
    if command == "snooze":
        days = int(args.days)
        snooze(env, Path(repo_root), str(args.task_id), days)
        print(f"snoozed {args.task_id} for {days} days")
        return 0
    if command is not None:
        raise QueueError(f"unknown inspection command {command!r}")

    section = _inspection_section(store)
    mode_off = section.get("mode") == "off"
    proposed = scan(env, Path(repo_root), force=True)
    if mode_off:
        print(
            "inspection is off; turn it on with 'pitwall agents queue set inspection <json-file>'"
            ' where the file contains {"mode": "on"}'
        )
        return 0

    open_tasks = [
        task
        for task in store.read()["tasks"]
        if task.get("source") == "inspection"
        and task.get("state") in {"proposed", "pending", "held"}
    ]
    if open_tasks:
        print("open repeated failures:")
        for task in open_tasks:
            print(f"  {task.get('id')}  {task.get('state')}  {task.get('title') or ''}")
    else:
        print("no open repeated failures")
    if proposed:
        print("new proposals:")
        for task_id in proposed:
            print(f"  {task_id}")
    else:
        print("no new proposals")
    return 0


def _registry_relative(section: Mapping[str, Any]) -> str:
    value = section.get("registryPath")
    return value if isinstance(value, str) and value else ".pitwall/guards.json"


def _handle_guards(args: Any, env: Mapping[str, str], repo_root: Path) -> int:
    from .evidence import GateRunLog
    from .guards import guard_measures, read_registry, retire_guard

    root = Path(repo_root)
    store = QueueStore(env, root)
    _require_queue(store)
    command = getattr(args, "guards_command", None)
    if command == "retire":
        retire_guard(env, root, str(args.guard_id))
        print(f"retired {args.guard_id}")
        return 0
    if command is not None:
        raise QueueError(f"unknown guards command {command!r}")

    registry = read_registry(root, _registry_relative(_inspection_section(store)))
    rows = list(GateRunLog(store.directory).rows())
    entries: list[dict[str, Any]] = []
    for entry in registry["guards"]:
        entries.append(
            {
                "id": entry["id"],
                "title": entry["title"],
                "explanation": entry["explanation"],
                "kind": entry["kind"],
                "state": entry["state"],
                "measures": guard_measures(entry, rows),
            }
        )
    if getattr(args, "json_output", False):
        print(json.dumps({"guards": entries}, indent=2, sort_keys=True))
        return 0
    if not entries:
        print("no guards recorded")
        return 0
    for entry in entries:
        print(f"{entry['id']}  {entry['state']}  {entry['kind']}  {entry['title']}")
        print(f"  {entry['explanation']}")
        if entry["kind"] == "gate":
            measures = entry["measures"]
            last_red = measures["lastRed"] or "never"
            print(
                f"  caught {measures['caughtSinceBuilt']} of {measures['runsSinceBuilt']} runs,"
                f" last red {last_red}"
            )
    return 0


def _handle_board(args: Any, env: Mapping[str, str], repo_root: Path) -> int:
    import webbrowser

    from . import board, board_api

    port = int(args.port)
    if not 0 <= port <= 65535:
        raise QueueError(f"invalid port {port}: use a port from 0 to 65535")
    # Refuse outside a Git repository before binding any socket.
    QueueStore(env, Path(repo_root))
    server = board.create_server(
        board_api.board_routes(env, Path(repo_root)),
        port=port,
    )
    try:
        print(f"board: {server.address}")
        if args.no_browser:
            print("board: browser not opened (--no-browser)")
        else:
            try:
                opened = bool(webbrowser.open(f"{server.address}#key={server.key}"))
            except Exception:  # reason: webbrowser.open may raise anything on a headless host; the board still serves and the address is printed instead
                opened = False
            if not opened:
                print("board: no browser could be opened; open the address above yourself")
        if args.print_key:
            print(f"board key: {server.key}")
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            server.server_close()
            print("board: stopped")
            return 0
        return 0
    finally:
        server.server_close()


def handle_queue(args: Any, env: Mapping[str, str]) -> int:
    """Run one queue command; the repository is the current working directory."""

    from .checks import ChecksError

    repo_root = Path.cwd()
    command = args.queue_command
    try:
        if command == "add":
            return _handle_add(args, env, repo_root)
        if command == "show":
            return _handle_show(args, env, repo_root)
        if command == "set":
            return _handle_set(args, env, repo_root)
        if command == "config":
            return _handle_config(args, env, repo_root)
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
        if command == "checks":
            return _handle_checks(args, env, repo_root)
        if command == "inspection":
            return _handle_inspection(args, env, repo_root)
        if command == "guards":
            return _handle_guards(args, env, repo_root)
        if command == "board":
            return _handle_board(args, env, repo_root)
        if command == "push-check":
            return run_push_check(args, env, repo_root)
        if command == "doctor":
            return _handle_doctor(env, repo_root)
        raise QueueError(f"unknown queue command {command!r}")
    except (QueueError, WorkflowRunError, OSError, ValueError, WorkspaceError, ChecksError) as exc:
        print(f"pitwall agents: {exc}", file=sys.stderr)
        return 1
