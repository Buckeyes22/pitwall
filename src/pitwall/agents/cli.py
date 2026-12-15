"""Command-line interface for dispatch and run inspection."""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    from .timing import PhaseClock

from .errors import EX_CONFIG, ProfileConfigError, ProfileSyncError, UsageError
from .installation import python_requirement, supported_python
from .mailbox import STEER_KINDS, MailboxError
from .migrate_env import legacy_env_refusal
from .profiles import (
    ENV_NAME,
    SEATS,
    SECRET_KEY,
    TASK_MODES,
    WORKSPACES,
    ProfilesError,
    add_profile,
    load_profiles,
    parse_auto_serve,
    parse_limits,
    remove_profile,
    resolved_endpoint,
    save_profiles,
)
from .registry import RegistryError, load_registry
from .resources import ResourceError, read_resource_json
from .run_store import (
    TERMINAL_STATES,
    cleanup_runs_report,
    find_run,
    list_runs,
    plan_cleanup_runs,
    reconcile_run,
    terminate_harness,
)


def _run_summary(path: Path, *, merged: bool) -> dict[str, Any]:
    """One ``runs list`` row: the text fields plus what ``--json`` adds."""

    from .worktree_report import _workspace_for

    result_path = path / "result.json"
    run_path = path / "run.json"
    display_path = result_path if result_path.is_file() else run_path
    try:
        value: Any = json.loads(display_path.read_text(encoding="utf-8"))
    except OSError, ValueError:
        value = None
    corrupt = not isinstance(value, dict)
    provider = model = status = None
    if not corrupt:
        provider = value.get("provider", "-")
        model = value.get("model", "-")
        status = value.get("status", value.get("state", "-"))
    state: Any = None
    try:
        run_document: Any = json.loads(run_path.read_text(encoding="utf-8"))
    except OSError, ValueError:
        run_document = None
    if isinstance(run_document, dict):
        state = run_document.get("state")
    metadata = _workspace_for(os.environ, path.name)
    workspace = metadata.get("path") if metadata is not None else None
    branch = metadata.get("branch") if metadata is not None else None
    return {
        "id": path.name,
        "provider": provider,
        "model": model,
        "status": status,
        "state": state if isinstance(state, str) else None,
        "workspace": workspace if isinstance(workspace, str) else None,
        "branch": branch if isinstance(branch, str) else None,
        "merged": merged,
        "corrupt": corrupt,
    }


def _merged_runs() -> dict[str, bool]:
    """Which runs' recorded delivery commits the current HEAD already contains."""

    from .workspace import WorkspaceError
    from .worktree_report import WorktreeReportError, collect

    try:
        rows = collect(os.environ, Path.cwd())
    except OSError, WorkspaceError, WorktreeReportError:
        return {}
    return {row.id: row.merged for row in rows}


def _runs_list(json_output: bool = False) -> int:
    merged = _merged_runs() if json_output else {}
    rows = []
    for path in list_runs(os.environ):
        with contextlib.suppress(OSError, ValueError):
            reconcile_run(os.environ, path)
        rows.append(_run_summary(path, merged=merged.get(path.name, False)))
    if json_output:
        print(json.dumps(rows))
        return 0
    for row in rows:
        if row["corrupt"]:
            print(f"{row['id']}\t-\t-\tcorrupt")
        else:
            print(f"{row['id']}\t{row['provider']}\t{row['model']}\t{row['status']}")
    return 0


def _runs_usage(args: argparse.Namespace) -> int:
    from .caller import resolve_caller
    from .session_usage import _public_totals, iter_finished, render_text, summarize

    selected_session = args.session
    if args.current:
        selected_session = resolve_caller(os.environ, start_pid=os.getppid()).session
    totals = summarize(
        iter_finished(os.environ, session=selected_session, since=args.since),
        session=selected_session,
        since=args.since,
    )
    if args.json_output:
        print(json.dumps({"sessions": [_public_totals(item) for item in totals]}))
        return 0
    rendered = render_text(totals)
    if rendered:
        print(rendered)
    return 0


def _format_timing_ms(value: int | None) -> str:
    return f"{value}ms" if value is not None else "-"


def _run_timing_state(run_dir: Path) -> str:
    for filename, key in (("result.json", "status"), ("run.json", "state")):
        path = run_dir / filename
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except OSError, ValueError:
            continue
        if isinstance(doc, dict):
            value = doc.get(key)
            if isinstance(value, str) and value:
                return value
    return "unknown"


def _format_single_timing(record: Mapping[str, Any], phases: tuple[str, ...]) -> str:
    lines = [
        f"dispatch: {record['dispatchId']}",
        f"wall: {record['wallStartedAt']} -> {record['wallFinishedAt']}",
        "phases:",
    ]
    phases_ms = record["phasesMs"]
    for phase in phases:
        lines.append(f"  {phase}: {_format_timing_ms(phases_ms[phase])}")
    lines.append(f"endToEndMs: {_format_timing_ms(record['endToEndMs'])}")
    lines.append(f"otherMs: {_format_timing_ms(record['otherMs'])}")
    lines.append(f"acceptedAt: {record['acceptedAt'] or '-'}")
    resources = record["resources"]
    lines.append("resources:")
    for key in (
        "cpuUserMs",
        "cpuSystemMs",
        "childCpuUserMs",
        "childCpuSystemMs",
        "peakRssKiB",
        "childPeakRssKiB",
        "runDirBytes",
    ):
        value = resources.get(key)
        lines.append(f"  {key}: {value if value is not None else '-'}")
    artifacts = resources.get("artifactBytes") or {}
    if artifacts:
        rendered_artifacts = ", ".join(f"{name}={size}" for name, size in sorted(artifacts.items()))
        lines.append(f"  artifactBytes: {rendered_artifacts}")
    else:
        lines.append("  artifactBytes: -")
    return "\n".join(lines)


def _format_aggregate_timing(
    selector_label: str, summary: Mapping[str, Any], phases: tuple[str, ...]
) -> str:
    unfinished = summary["unfinished"]
    counts = summary["counts"]
    counts_text = (
        " ".join(f"{state}={count}" for state, count in sorted(counts.items())) if counts else "-"
    )
    unfinished_text = ", ".join(unfinished) if unfinished else "-"
    lines = [
        f"selector: {selector_label}",
        (
            f"attempts: {summary['attempts']} "
            f"(measured: {summary['measured']}, unfinished: {len(unfinished)})"
        ),
        f"counts: {counts_text}",
        f"retried: {summary['retried']}",
        f"unfinished: {unfinished_text}",
        f"elapsedMs: {_format_timing_ms(summary['elapsedMs'])}",
        f"workerMs: {_format_timing_ms(summary['workerMs'])}",
        f"timeToAcceptanceMs: {_format_timing_ms(summary['timeToAcceptanceMs'])}",
        "phases:",
    ]
    phases_ms = summary["phasesMs"]
    phases_unmeasured = summary["phasesUnmeasured"]
    for phase in phases:
        lines.append(
            f"  {phase}: {_format_timing_ms(phases_ms[phase])} "
            f"(unmeasured: {phases_unmeasured[phase]})"
        )
    return "\n".join(lines)


def _runs_timing(args: argparse.Namespace) -> int:
    from . import timing
    from .paths import state_root

    selectors = [
        ("dispatch_id", args.dispatch_id),
        ("--workflow", args.workflow_id),
        ("--group", args.group),
        ("--queue-task", args.queue_task_id),
    ]
    selected = [(name, value) for name, value in selectors if value is not None]
    if len(selected) != 1:
        print(
            "pitwall agents: runs timing requires exactly one of <dispatch-id>, "
            "--workflow, --group, or --queue-task",
            file=sys.stderr,
        )
        return 2

    if args.dispatch_id is not None:
        try:
            path = find_run(os.environ, args.dispatch_id)
        except FileNotFoundError as exc:
            print(f"pitwall agents: {exc}", file=sys.stderr)
            return 1
        record, reason = timing.read_timing(path)
        if record is None:
            if args.json_output:
                print(
                    json.dumps(
                        {
                            "dispatchId": path.name,
                            "timing": None,
                            "reason": reason,
                            "message": "no timing record (older build or interrupted)",
                        },
                        sort_keys=True,
                    )
                )
            elif reason == "missing":
                print(f"run {path.name}: no timing record (older build or interrupted)")
            else:
                print(f"run {path.name}: no timing record ({reason}; older build or interrupted)")
            return 0
        if args.json_output:
            print(json.dumps(record, sort_keys=True))
            return 0
        print(_format_single_timing(record, timing.PHASES))
        return 0

    root = state_root(os.environ)
    records: list[dict[str, Any]] = []
    unfinished: list[str] = []
    states: dict[str, str] = {}
    for dispatch_id, record, _reason in timing.scan_timing(
        root,
        workflow_id=args.workflow_id,
        group=args.group,
        queue_task_id=args.queue_task_id,
    ):
        if record is None:
            unfinished.append(dispatch_id)
        else:
            records.append(record)
            states[dispatch_id] = _run_timing_state(root / "runs" / dispatch_id)

    summary = timing.aggregate(records, unfinished=unfinished, states=states)
    if args.json_output:
        print(json.dumps(summary, sort_keys=True))
        return 0
    if args.workflow_id is not None:
        selector_label = f"workflow={args.workflow_id}"
    elif args.group is not None:
        selector_label = f"group={args.group}"
    else:
        selector_label = f"queue-task={args.queue_task_id}"
    print(_format_aggregate_timing(selector_label, summary, timing.PHASES))
    return 0


# The choices of the `outcomes` commands, spelled out so that building the parser imports
# nothing from the outcome store. tests/agents/test_outcomes_cli.py pins them to the constants
# in outcome_labels, which validates every value again before anything is written.
_OUTCOME_VERDICTS = ("accepted", "rejected", "unresolved")
_OUTCOME_SOURCES = ("machine-check", "blinded-review", "human", "self-report")
_OUTCOME_CLASSES = (
    "code-repair",
    "review-planted-defect",
    "extraction",
    "constrained-edit",
    "tool-use",
    "ambiguous",
    "multi-step",
    "impossible",
    "other",
)
_OUTCOME_DIFFICULTY = ("low", "medium", "high", "unknown")
_OUTCOME_REVERSAL_REASONS = ("rollback", "regression", "reopened")
# Report columns in text order, each with the key it reads from a report bucket.
_OUTCOME_COLUMNS = (
    ("eligible", "eligible"),
    ("audited", "audited"),
    ("unaudited", "unaudited"),
    ("coverage", "coverage"),
    ("verified", "verified"),
    ("accepted-unaudited", "acceptedUnaudited"),
    ("rejected", "rejected"),
    ("unresolved", "unresolved"),
    ("reversed", "reversed"),
    ("invalid", "invalid"),
)
_OUTCOME_CHANGES = (
    "--verdict",
    "--source",
    "--class",
    "--difficulty",
    "--reason",
    "--evidence",
    "--fix-rounds",
    "--minutes",
)


def _minutes_value(value: str) -> int | float:
    """A whole number of minutes stays an integer; any other number is a float."""

    try:
        return int(value)
    except ValueError:
        try:
            return float(value)
        except ValueError:
            raise argparse.ArgumentTypeError("minutes must be a number") from None


def _outcome_fields(args: argparse.Namespace) -> dict[str, Any]:
    """Every label field given on the command line, by the keyword the outcome store takes."""

    given = {
        "verdict": args.verdict,
        "source": args.source,
        "task_class": args.task_class,
        "difficulty": args.difficulty,
        "reason": args.reason,
        "evidence_ref": args.evidence_ref,
        "fix_rounds": args.fix_rounds,
        "minutes": args.minutes,
    }
    return {name: value for name, value in given.items() if value is not None}


def _format_outcome_report(counts: Mapping[str, Any]) -> str:
    """The totals line, then one aligned row per (class, harness, model) group."""

    def cell(bucket: Mapping[str, Any], key: str) -> str:
        value = bucket[key]
        if key != "coverage":
            return str(value)
        return "n/a" if value is None else f"{100 * value:.1f}%"

    keys = [key for _, key in _OUTCOME_COLUMNS]
    rows: list[tuple[str, ...]] = [
        ("class", "harness", "model", *(name for name, _ in _OUTCOME_COLUMNS))
    ]
    rows += [
        (group["taskClass"], group["harness"], group["model"], *(cell(group, key) for key in keys))
        for group in counts["groups"]
    ]
    widths = [max(len(row[index]) for row in rows) for index in range(len(rows[0]))]
    table = "\n".join(
        " ".join(value.ljust(width) for value, width in zip(row, widths, strict=True)).rstrip()
        for row in rows
    )
    totals = " ".join(
        [
            *(f"{name}={cell(counts, key)}" for name, key in _OUTCOME_COLUMNS),
            f"invalidLines={counts['invalidLines']}",
        ]
    )
    return f"{totals}\n{table}"


def _outcomes(args: argparse.Namespace) -> int:
    """Record or audit outcome labels; the outcome store is imported once a command runs."""

    from . import outcome_labels

    command = args.outcomes_command
    try:
        if command == "report":
            counts = outcome_labels.report(os.environ, since=args.since)
            if args.json_output:
                print(json.dumps(counts, indent=2, sort_keys=True))
            else:
                print(_format_outcome_report(counts))
            return 0
        if command == "reverse":
            record = outcome_labels.record_reversal(
                os.environ, args.dispatch_id, reason=args.reason
            )
        else:
            fields = _outcome_fields(args)
            if command == "correct":
                if not fields and not args.retract:
                    print(
                        f"pitwall agents: outcomes correct requires --retract or at least one of "
                        f"{', '.join(_OUTCOME_CHANGES)}",
                        file=sys.stderr,
                    )
                    return 2
                record = outcome_labels.record_correction(
                    os.environ, args.label_id, retract=args.retract, **fields
                )
            else:
                record = outcome_labels.record_label(os.environ, args.dispatch_id, **fields)
    except (outcome_labels.OutcomeError, OSError) as exc:
        print(f"pitwall agents: {exc}", file=sys.stderr)
        return 1
    if args.json_output:
        print(json.dumps(record, indent=2, sort_keys=True))
    elif command == "reverse":
        print(f"{record['labelId']} reversed: {record['reason']}")
    elif command == "correct":
        print(f"{record['labelId']} {'retracted' if record['retract'] else 'corrected'}")
    else:
        print(record["labelId"])
    return 0


# sysexits.h: an input file was missing, unreadable or malformed. The adaptive gate returns it for
# a report or an audit document it cannot read; never EX_CONFIG, which names a route problem.
_EX_DATAERR = 65


def _explain_adaptive_record(
    spec: str,
    config: Mapping[str, Any],
    trace: Mapping[str, Any],
    task_class: str | None,
) -> dict[str, Any] | None:
    """The adaptive decision for a group that opted in, or none for every other spec.

    A group without an ``adaptive`` table, a single route and an unknown spec return
    none, so explain output stays byte-identical. The call writes no file.
    """

    groups = config.get("groups")
    if not isinstance(groups, Mapping):
        return None
    from .profiles_resolve import explain_adaptive, parse_spec

    try:
        name, _override = parse_spec(spec)
    except UsageError:
        return None
    block = groups.get(name)
    if not isinstance(block, Mapping) or not isinstance(block.get("adaptive"), Mapping):
        return None
    return explain_adaptive(
        spec,
        env=os.environ,
        config=config,
        trace=trace,
        task_class_argument=task_class,
    )


def _print_adaptive_status(document: Mapping[str, Any]) -> None:
    """Text form of :func:`adaptive.status_document`."""

    line = f"switch: {document['switch']}"
    if document.get("override") is True:
        line += " (overridden off by PITWALL_AGENTS_ADAPTIVE)"
    print(line)
    groups = document.get("groups")
    if isinstance(groups, list) and groups:
        for group in groups:
            classes = group.get("classes") if isinstance(group, Mapping) else None
            names = ",".join(str(item) for item in classes) if isinstance(classes, list) else ""
            cohort = group.get("cohortPercent") if isinstance(group, Mapping) else None
            shown = cohort if isinstance(cohort, int) and not isinstance(cohort, bool) else "-"
            group_name = group.get("group") if isinstance(group, Mapping) else None
            print(f"group {group_name}: classes {names} cohort {shown}%")
    else:
        print("no opted-in groups")
    verdicts = document.get("verdicts")
    if isinstance(verdicts, Mapping) and verdicts:
        for name, verdict in verdicts.items():
            if not isinstance(verdict, Mapping):
                continue
            revision = verdict.get("policyRevision")
            short = revision[:12] if isinstance(revision, str) and revision else "-"
            decision_id = verdict.get("decisionId") or "-"
            print(f"class {name}: {verdict.get('verdict')} {decision_id} {short}")
    else:
        error = document.get("decisionsError")
        if isinstance(error, str) and error:
            print(f"decisions: unreadable ({error})")
        else:
            print("no decisions")


def _adaptive_switch(args: argparse.Namespace) -> int:
    """``status``, ``enable`` and ``disable``. ``adaptive`` is imported here, not at startup.

    ``disable`` writes the switch and reads neither the profiles file nor the decision
    store. ``enable`` reads only the decision store, for the promotion note. ``status``
    still needs the profiles file, so it can list opted-in groups.
    """

    from . import adaptive

    if args.adaptive_command == "disable":
        try:
            adaptive.set_switch(os.environ, "off")
        except (OSError, ValueError) as exc:
            print(f"pitwall agents: {exc}", file=sys.stderr)
            return 1
        print("adaptive switch: off")
        return 0
    if args.adaptive_command == "enable":
        try:
            adaptive.set_switch(os.environ, "on")
        except (OSError, ValueError) as exc:
            print(f"pitwall agents: {exc}", file=sys.stderr)
            return 1
        print("adaptive switch: on")
        if not adaptive.store_has_promotion(os.environ):
            print("note: no class is promoted; every group keeps configured order")
        return 0
    try:
        _registry, config, _home = _routes_context()
    except (ProfilesError, RegistryError) as exc:
        print(f"pitwall agents: {exc}", file=sys.stderr)
        return EX_CONFIG
    document = adaptive.status_document(os.environ, config)
    if args.json_output:
        print(json.dumps(document, indent=2, sort_keys=True))
    else:
        _print_adaptive_status(document)
    return 0


def _adaptive(args: argparse.Namespace) -> int:
    """Judge an evaluation report, read the store, or set the switch.

    ``adaptive`` and ``adaptive_gate`` are imported inside the branch that needs them.
    """

    if args.adaptive_command in {"status", "enable", "disable"}:
        return _adaptive_switch(args)
    from . import adaptive_gate
    from .run_store import utc_now

    if args.adaptive_command == "decisions":
        try:
            records = adaptive_gate.load_decisions(os.environ)
        except adaptive_gate.AdaptiveStoreError as exc:
            print(f"pitwall agents: {exc}", file=sys.stderr)
            return 1
        current = adaptive_gate.current_verdicts(os.environ, records)
        if args.json_output:
            print(
                json.dumps(
                    {
                        "current": [decision.to_record() for decision in current.values()],
                        "records": len(records),
                    },
                    indent=2,
                    sort_keys=True,
                )
            )
        else:
            for decision in current.values():
                print(adaptive_gate.format_decision(decision))
            print(f"records={len(records)}")
        return 0
    try:
        report, report_digest = adaptive_gate.read_document(args.report)
        audit, audit_digest = (
            (None, None) if args.audit is None else adaptive_gate.read_document(args.audit)
        )
        decisions = adaptive_gate.evaluate_report(
            report,
            audit,
            report_digest=report_digest,
            audit_digest=audit_digest,
            now=utc_now(),
        )
    except adaptive_gate.AdaptiveStoreError as exc:
        print(f"pitwall agents: {exc}", file=sys.stderr)
        return _EX_DATAERR
    if args.json_output:
        print(
            json.dumps([decision.to_record() for decision in decisions], indent=2, sort_keys=True)
        )
    else:
        for decision in decisions:
            print(adaptive_gate.format_decision(decision))
    if args.record:
        try:
            adaptive_gate.record_decisions(os.environ, decisions)
        except (adaptive_gate.AdaptiveStoreError, OSError) as exc:
            print(f"pitwall agents: {exc}", file=sys.stderr)
            return 1
    return 0


def _infer_dispatch_id(dispatch_id: str | None, command: str) -> str | None:
    """Resolve an omitted id from the current checkout's ``pitwall-agents/`` branch.

    Returns the given id unchanged when one is provided. When it is omitted, a
    ``pitwall-agents/<id>`` branch names the dispatch and is echoed to stderr;
    any other branch (or a detached HEAD) prints the command's usage line and
    returns ``None`` so the caller can exit 2.
    """

    if dispatch_id is not None:
        return dispatch_id
    from .workspace import WorkspaceError, _run_git

    branch = ""
    result: subprocess.CompletedProcess[bytes] | None
    try:
        result = _run_git(["symbolic-ref", "--short", "HEAD"], cwd=Path.cwd(), check=False)
    except WorkspaceError:
        result = None
    if result is not None and result.returncode == 0:
        branch = result.stdout.decode("utf-8", errors="replace").strip()
    prefix = "pitwall-agents/"
    if branch.startswith(prefix) and branch != prefix:
        dispatch_id = branch[len(prefix) :]
        print(f"using dispatch {dispatch_id} (from branch {branch})", file=sys.stderr)
        return dispatch_id
    extras = {"apply": " [--target TARGET] [--commits]", "discard": " [--yes]"}
    print(
        f"usage: {_program_name()} runs {command} [-h]{extras.get(command, '')} [dispatch_id]",
        file=sys.stderr,
    )
    print(
        "pitwall agents: no dispatch id given and the current branch is not a "
        "pitwall-agents/ branch",
        file=sys.stderr,
    )
    return None


def _format_routing_decision(doc: Mapping[str, Any], group_doc: Mapping[str, Any] | None) -> str:
    trace = doc.get("trace") or {}
    lines = ["Routing decision:"]
    id_parts = [
        f"dispatch={doc.get('dispatchId') or '-'}",
        f"workflow={doc.get('workflowId') or '-'}",
        f"task={doc.get('taskId') or '-'}",
        f"queueTask={doc.get('queueTaskId') or '-'}",
        f"group={doc.get('groupId') or '-'}",
        f"attempt={doc.get('attempt') if doc.get('attempt') is not None else '-'}",
    ]
    if doc.get("parentDispatchId"):
        id_parts.append(f"parentDispatch={doc['parentDispatchId']}")
    lines.append("  ids: " + " ".join(id_parts))

    chosen = trace.get("chosen")
    abstained = trace.get("abstained")
    if isinstance(chosen, Mapping):
        lines.append(
            f"  chosen: {chosen.get('route') or '-'} -> "
            f"{chosen.get('harness') or '-'} {chosen.get('model') or '-'}"
        )
    elif isinstance(abstained, Mapping):
        lines.append(
            f"  abstained: {abstained.get('code') or '-'} ({abstained.get('reason') or '-'})"
        )
    else:
        lines.append("  chosen: none")

    skipped_items: list[str] = []
    seen_skipped: set[str] = set()
    if isinstance(group_doc, Mapping):
        for member in group_doc.get("members") or ():
            if not isinstance(member, Mapping):
                continue
            reasons = [str(r) for r in (member.get("skipReasons") or ()) if r]
            if not reasons:
                continue
            route_label = str(member.get("route") or "-")
            seen_skipped.add(route_label)
            detail = ",".join(reasons)
            rest_info = member.get("rest")
            pol_ref = member.get("policyRefusal")
            if isinstance(rest_info, Mapping) and rest_info.get("until"):
                detail += f" until {rest_info['until']}"
            elif isinstance(pol_ref, Mapping) and pol_ref.get("reason"):
                detail += f" ({pol_ref['reason']})"
            skipped_items.append(f"{route_label} [{detail}]")
    for cand in trace.get("candidates") or ():
        if not isinstance(cand, Mapping):
            continue
        reasons = [str(r) for r in (cand.get("skipReasons") or ()) if r]
        if not reasons:
            continue
        route_label = str(cand.get("route") or "-")
        if route_label in seen_skipped:
            continue
        seen_skipped.add(route_label)
        detail = ",".join(reasons)
        rest_info = cand.get("rest")
        if isinstance(rest_info, Mapping) and rest_info.get("until"):
            detail += f" until {rest_info['until']}"
        skipped_items.append(f"{route_label} [{detail}]")
    lines.append("  skipped: " + ("; ".join(skipped_items) if skipped_items else "none"))

    pol = trace.get("policy")
    if isinstance(pol, Mapping):
        rem = pol.get("remaining") or {}
        rem_parts = [f"{k}={v}" for k, v in rem.items() if v is not None]
        lines.append(
            f"  policy: {str(pol.get('digest') or '')[:12]}"
            + (f" remaining: {', '.join(rem_parts)}" if rem_parts else " remaining: unlimited")
        )
    else:
        lines.append("  policy: none")
    lines.append(f"  snapshot: {str(doc.get('snapshotDigest') or '')[:12]}")
    return "\n".join(lines)


def _print_routing_decision_note(run_dir: Path) -> None:
    try:
        from .dispatch import read_decision
        from .profiles_resolve import read_group_decision

        doc, reason = read_decision(run_dir)
        if doc is None:
            note = "missing decision.json" if reason == "missing" else "unreadable decision.json"
            print(f"\nRouting decision: unavailable ({note})", file=sys.stderr)
            return
        group_id = doc.get("groupId")
        group_doc = (
            read_group_decision(run_dir.parent.parent, group_id)
            if isinstance(group_id, str) and group_id
            else None
        )
        print("\n" + _format_routing_decision(doc, group_doc), file=sys.stderr)
    except Exception:  # reason: routing decision display must never fail runs show
        print("\nRouting decision: unavailable (unreadable decision.json)", file=sys.stderr)


def _runs_show(dispatch_id: str | None, *, decision: bool = False) -> int:
    dispatch_id = _infer_dispatch_id(dispatch_id, "show")
    if dispatch_id is None:
        return 2
    try:
        path = find_run(os.environ, dispatch_id)
    except FileNotFoundError as exc:
        print(f"pitwall agents: {exc}", file=sys.stderr)
        return 1
    with contextlib.suppress(OSError, ValueError):
        reconcile_run(os.environ, path)
    if decision:
        from .result import inspect_decision

        print(json.dumps({"dispatchId": path.name, "decision": inspect_decision(path)}))
        return 0
    target = path / "result.json"
    if not target.is_file():
        target = path / "run.json"
    try:
        sys.stdout.write(target.read_text(encoding="utf-8"))
    except OSError as exc:
        print(f"pitwall agents: cannot read run: {exc}", file=sys.stderr)
        return 1
    _print_routing_decision_note(path)
    return 0


def _runs_logs(dispatch_id: str, channel: str) -> int:
    try:
        path = find_run(os.environ, dispatch_id)
    except FileNotFoundError as exc:
        print(f"pitwall agents: {exc}", file=sys.stderr)
        return 1
    names = ["stdout.log", "stderr.log"] if channel == "both" else [f"{channel}.log"]
    for name in names:
        target = path / name
        try:
            sys.stdout.buffer.write(target.read_bytes())
        except OSError as exc:
            print(f"pitwall agents: cannot read {name}: {exc}", file=sys.stderr)
            return 1
    return 0


def _parse_age(value: str) -> float:
    raw = value.strip().lower()
    if raw.endswith("d"):
        raw = raw[:-1]
    days = float(raw)
    if days < 0:
        raise argparse.ArgumentTypeError("age must be non-negative")
    return days


def _positive_float(value: str) -> float:
    parsed = float(value)
    if parsed <= 0:
        raise argparse.ArgumentTypeError("value must be greater than zero")
    return parsed


def _print_cleanup_dry_run_text(report: Mapping[str, Any]) -> None:
    mode = report.get("retentionClass") or "whole-run"
    remove = report["remove"]
    retained = report["retained"]
    by_class = remove["bytesByClass"]
    print(f"dry-run ({mode}): no files modified or removed")
    print(
        f"would remove: {len(remove['runIds'])} run(s), {remove['totalBytes']} bytes "
        f"(recovery={by_class['recovery']}, accepted={by_class['accepted']}, "
        f"raw-diagnostic={by_class['raw-diagnostic']})"
    )
    for item in remove["runs"]:
        item_classes = item["bytesByClass"]
        reason = f" ({item['reason']})" if item.get("reason") else ""
        print(
            f"  remove {item['dispatchId']}: {item['bytes']} bytes "
            f"(recovery={item_classes['recovery']}, accepted={item_classes['accepted']}, "
            f"raw-diagnostic={item_classes['raw-diagnostic']}){reason}"
        )
    print(f"retained: {len(retained['runIds'])} run(s)")
    for item in retained["runs"]:
        print(f"  keep {item['dispatchId']}: {item['retentionClass']} ({item['reason']})")


def _runs_cleanup(
    days: float | None,
    remove_all: bool,
    *,
    dry_run: bool = False,
    json_output: bool = False,
    retention_class: str | None = None,
) -> int:
    if not remove_all and days is None:
        print(
            "pitwall agents: runs cleanup requires --older-than DAYS or --all",
            file=sys.stderr,
        )
        return 2
    older_than_seconds = None if days is None else days * 86400
    if dry_run:
        report = plan_cleanup_runs(
            os.environ,
            older_than_seconds=older_than_seconds,
            remove_all=remove_all,
            retention_class=retention_class,
        )
        if json_output:
            print(json.dumps(report, indent=2, sort_keys=True))
        else:
            _print_cleanup_dry_run_text(report)
        return 0
    try:
        removed, report = cleanup_runs_report(
            os.environ,
            older_than_seconds=older_than_seconds,
            remove_all=remove_all,
            retention_class=retention_class,
        )
    except OSError as exc:
        print(f"pitwall agents: runs cleanup failed: {exc}", file=sys.stderr)
        return 1
    if json_output:
        print(json.dumps(report, indent=2, sort_keys=True))
        return 0
    for path in removed:
        print(path.name)
    return 0


def _runs_diff(dispatch_id: str | None) -> int:
    dispatch_id = _infer_dispatch_id(dispatch_id, "diff")
    if dispatch_id is None:
        return 2
    try:
        path = find_run(os.environ, dispatch_id)
    except FileNotFoundError as exc:
        print(f"pitwall agents: {exc}", file=sys.stderr)
        return 1
    workspace_record = path / "workspace.json"
    if not workspace_record.is_file():
        print(
            f"pitwall agents: run {path.name} uses the shared workspace; "
            "inspect the files named by its asks in place",
            file=sys.stderr,
        )
        return 1
    try:
        run_state = str(json.loads((path / "run.json").read_text(encoding="utf-8")).get("state"))
    except OSError, json.JSONDecodeError:
        run_state = ""
    if run_state in ("running", "paused"):
        from .workspace import WorkspaceError, capture_changes

        try:
            capture_changes(os.environ, path.name)
        except WorkspaceError as exc:
            print(f"pitwall agents: keeping the last snapshot: {exc}", file=sys.stderr)
    target = path / "changes.patch"
    if not target.is_file():
        print(f"pitwall agents: run {path.name!r} has no captured changes", file=sys.stderr)
        return 1
    sys.stdout.buffer.write(target.read_bytes())
    return 0


def _runs_apply(dispatch_id: str | None, target: Path, commits: bool) -> int:
    from .workspace import WorkspaceError, apply_run

    dispatch_id = _infer_dispatch_id(dispatch_id, "apply")
    if dispatch_id is None:
        return 2
    try:
        outcome = apply_run(os.environ, dispatch_id, target, apply_commits=commits)
    except WorkspaceError as exc:
        print(f"pitwall agents: {exc}", file=sys.stderr)
        return 1
    print(
        json.dumps(
            outcome.__dict__
            if hasattr(outcome, "__dict__")
            else {
                "status": outcome.status,
                "appliedAt": outcome.appliedAt,
                "target": outcome.target,
                "appliedCommits": outcome.appliedCommits,
                "conflictedFiles": outcome.conflictedFiles,
                "method": outcome.method,
                "identity": outcome.identity,
                "message": outcome.message,
            },
            indent=2,
            sort_keys=True,
        )
    )
    return 1 if outcome.status == "conflicted" else 0


def _runs_discard(dispatch_id: str | None, yes: bool) -> int:
    from .workspace import WorkspaceError, discard_run, inspect_run, load_worktree_metadata

    dispatch_id = _infer_dispatch_id(dispatch_id, "discard")
    if dispatch_id is None:
        return 2
    try:
        metadata = load_worktree_metadata(os.environ, dispatch_id)
        if not yes:
            print(f"branch: {metadata.branch}")
            print(f"worktree: {metadata.path}")
            try:
                details = inspect_run(os.environ, dispatch_id).get("changeset") or {}
                print(f"changed files: {details.get('changedFileCount', 'unknown')}")
            except WorkspaceError:
                pass
            if not sys.stdin.isatty() or input(
                "Discard this owned worktree and branch? [y/N] "
            ).strip().lower() not in {"y", "yes"}:
                print("pitwall agents: discard cancelled", file=sys.stderr)
                return 2
        discard_run(os.environ, dispatch_id, yes=True)
        return 0
    except WorkspaceError as exc:
        print(f"pitwall agents: {exc}", file=sys.stderr)
        return 1


def _runs_queue_directory(repo_root: Path) -> Path:
    from .queue_store import queue_directory

    return queue_directory(os.environ, repo_root)


def _runs_gate_config(repo_root: Path) -> Any:
    from .gate_config import parse_gate_config
    from .queue_store import QueueStore

    stored = QueueStore(os.environ, repo_root).config().get("gates")
    return parse_gate_config(stored)


def _runs_integration_queue_ids(repo_root: Path) -> list[str]:
    from .workspace import _run_git

    result = _run_git(
        ["for-each-ref", "--format=%(refname:short)", "refs/heads/pitwall-queue"],
        cwd=repo_root,
        check=False,
    )
    if result.returncode != 0:
        return []
    text = result.stdout.decode("utf-8", errors="replace")
    prefix = "pitwall-queue/"
    return [
        line.strip().removeprefix(prefix)
        for line in text.splitlines()
        if line.strip().startswith(prefix)
    ]


def _runs_queue_id(queue_id: str | None, repo_root: Path) -> str | None:
    if queue_id:
        return queue_id
    candidates = _runs_integration_queue_ids(repo_root)
    if len(candidates) == 1:
        return candidates[0]
    if not candidates:
        print(
            "pitwall agents: no integration branch pitwall-queue/*; pass --queue-id",
            file=sys.stderr,
        )
    else:
        print(
            "pitwall agents: several integration branches; pass --queue-id: "
            + ", ".join(sorted(candidates)),
            file=sys.stderr,
        )
    return None


def _runs_no_gates() -> int:
    print("no gates configured; set them with the queue config", file=sys.stderr)
    return 1


def _runs_deliver(dispatch_id: str) -> int:
    from .delivery import deliver
    from .evidence import EvidenceStore, GateRunLog
    from .gates import NoGatesConfigured, run_gates
    from .workspace import WorkspaceError, load_worktree_metadata

    repo_root = Path.cwd()
    try:
        config = _runs_gate_config(repo_root)
    except (OSError, ValueError, WorkspaceError) as exc:
        print(f"pitwall agents: {exc}", file=sys.stderr)
        return 1
    if not config.quick:
        return _runs_no_gates()
    try:
        delivery = deliver(os.environ, dispatch_id)
        if delivery.sha is None:
            print("sha=none nothing delivered")
            return 0
        metadata = load_worktree_metadata(os.environ, dispatch_id)
        directory = _runs_queue_directory(repo_root)
        result = run_gates(
            os.environ,
            worktree=Path(metadata.path),
            config=config,
            kind="quick",
            store=EvidenceStore(directory),
            log=GateRunLog(directory),
            task_id=dispatch_id,
            dispatch_id=dispatch_id,
            round=0,
            changed_paths=delivery.changed_paths,
            slot_dir=directory / "gate-slots",
        )
    except (NoGatesConfigured, OSError, ValueError, WorkspaceError) as exc:
        print(f"pitwall agents: {exc}", file=sys.stderr)
        return 1
    print(f"sha={delivery.sha} gates={'green' if result.green else 'red'}")
    return 0 if result.green else 1


def _runs_outcome(
    status: str,
    label: str,
    key: str,
    sha: str | None,
    detail: str,
    *,
    json_output: bool,
    ok: bool,
    hint: str | None = None,
) -> None:
    """Print a merge/land outcome: the unchanged status line, then its detail."""

    if json_output:
        document: dict[str, object] = {"status": status, key: sha, "detail": detail}
        if hint is not None:
            document["hint"] = hint
        print(json.dumps(document))
        return
    stream = sys.stdout if ok else sys.stderr
    print(f"status={status} {label}={sha or 'none'}")
    if detail:
        print(detail, file=stream)
    if hint:
        print("To resolve:", file=stream)
        print(f"  {hint}", file=stream)


def _runs_merge_abort(
    dispatch_id: str, queue_id: str | None, repo_root: Path, json_output: bool
) -> int:
    from .merge import MergeStateError, abort_merge

    selected = _runs_queue_id(queue_id, repo_root)
    if selected is None:
        return 2
    try:
        outcome = abort_merge(os.environ, repo_root, queue_id=selected, task_id=dispatch_id)
    except (MergeStateError, OSError, ValueError) as exc:
        print(f"pitwall agents: {exc}", file=sys.stderr)
        return 1
    if json_output:
        print(json.dumps({"status": outcome.status, "detail": outcome.detail}))
    else:
        print(f"status={outcome.status}")
        if outcome.detail:
            print(outcome.detail, file=sys.stdout if outcome.status != "refused" else sys.stderr)
    return 0 if outcome.status in ("removed", "none") else 1


def _runs_merge(
    dispatch_id: str,
    resume: bool,
    queue_id: str | None,
    json_output: bool = False,
    abort: bool = False,
    verbose: bool = False,
) -> int:
    from .evidence import EvidenceStore, GateRunLog
    from .merge import MergeStateError, merge_task
    from .workspace import WorkspaceError, _run_git, load_worktree_metadata

    echo_previous = os.environ.get("PITWALL_AGENTS_GIT_ECHO")
    if verbose:
        os.environ["PITWALL_AGENTS_GIT_ECHO"] = "1"
    try:
        repo_root = Path.cwd()
        if abort:
            return _runs_merge_abort(dispatch_id, queue_id, repo_root, json_output)
        try:
            config = _runs_gate_config(repo_root)
        except (OSError, ValueError, WorkspaceError) as exc:
            print(f"pitwall agents: {exc}", file=sys.stderr)
            return 1
        if not config.quick:
            return _runs_no_gates()
        selected = _runs_queue_id(queue_id, repo_root)
        if selected is None:
            return 2
        try:
            metadata = load_worktree_metadata(os.environ, dispatch_id)
            head = _run_git(["rev-parse", "HEAD"], cwd=Path(metadata.path))
            delivery_sha = head.stdout.decode("utf-8", errors="replace").strip()
            if not delivery_sha:
                raise WorkspaceError(f"cannot read HEAD in {metadata.path}")
            directory = _runs_queue_directory(repo_root)
            outcome = merge_task(
                os.environ,
                repo_root,
                queue_id=selected,
                task_id=dispatch_id,
                branch=metadata.branch,
                delivery_sha=delivery_sha,
                config=config,
                store=EvidenceStore(directory),
                log=GateRunLog(directory),
                dispatch_id=dispatch_id,
                resume=resume,
            )
        except (MergeStateError, OSError, ValueError, WorkspaceError) as exc:
            print(f"pitwall agents: {exc}", file=sys.stderr)
            return 1
        _runs_outcome(
            outcome.status,
            "tip",
            "tipSha",
            outcome.tip_sha,
            outcome.detail,
            json_output=json_output,
            ok=outcome.status == "merged",
            hint=outcome.hint,
        )
        return 0 if outcome.status == "merged" else 1
    finally:
        if verbose:
            if echo_previous is None:
                os.environ.pop("PITWALL_AGENTS_GIT_ECHO", None)
            else:
                os.environ["PITWALL_AGENTS_GIT_ECHO"] = echo_previous


def _runs_land(queue_id: str | None, json_output: bool = False, verbose: bool = False) -> int:
    from .base_pin import pinned_base_branch
    from .evidence import EvidenceStore, GateRunLog
    from .landing import BaseHealthError, land
    from .workspace import WorkspaceError, _run_git

    echo_previous = os.environ.get("PITWALL_AGENTS_GIT_ECHO")
    if verbose:
        os.environ["PITWALL_AGENTS_GIT_ECHO"] = "1"
    try:
        repo_root = Path.cwd()
        try:
            config = _runs_gate_config(repo_root)
        except (OSError, ValueError, WorkspaceError) as exc:
            print(f"pitwall agents: {exc}", file=sys.stderr)
            return 1
        if not config.quick:
            return _runs_no_gates()
        selected = _runs_queue_id(queue_id, repo_root)
        if selected is None:
            return 2
        try:
            directory = _runs_queue_directory(repo_root)
            pinned = pinned_base_branch(directory)
        except (OSError, ValueError) as exc:
            print(f"pitwall agents: {exc}", file=sys.stderr)
            return 1
        if pinned is not None:
            base_branch = pinned
        else:
            head = _run_git(["symbolic-ref", "--short", "HEAD"], cwd=repo_root, check=False)
            base_branch = head.stdout.decode("utf-8", errors="replace").strip()
            if head.returncode != 0 or not base_branch:
                print(
                    "pitwall agents: the checkout is on a detached HEAD; land needs a base branch",
                    file=sys.stderr,
                )
                return 2
        try:
            outcome = land(
                os.environ,
                repo_root,
                queue_id=selected,
                base_branch=base_branch,
                config=config,
                store=EvidenceStore(directory),
                log=GateRunLog(directory),
            )
        except (BaseHealthError, OSError, ValueError, WorkspaceError) as exc:
            print(f"pitwall agents: {exc}", file=sys.stderr)
            return 1
        ok = outcome.status in {"landed", "up_to_date"}
        data: dict[str, Any] = {
            "status": outcome.status,
            "baseSha": outcome.base_sha,
            "detail": outcome.detail[:300],
            "baseBranch": base_branch,
        }
        if outcome.hint is not None:
            data["hint"] = outcome.hint
        try:
            from .queue_events import emit_queue_event

            emit_queue_event(
                os.environ,
                repo_root,
                "land.completed" if ok else "land.refused",
                data=data,
            )
        except Exception:  # reason: a land event must never change the land result
            pass
        _runs_outcome(
            outcome.status,
            "base",
            "baseSha",
            outcome.base_sha,
            outcome.detail,
            json_output=json_output,
            ok=ok,
            hint=outcome.hint,
        )
        return 0 if ok else 1
    finally:
        if verbose:
            if echo_previous is None:
                os.environ.pop("PITWALL_AGENTS_GIT_ECHO", None)
            else:
                os.environ["PITWALL_AGENTS_GIT_ECHO"] = echo_previous


def _runs_evidence(sha: str) -> int:
    from .evidence import EvidenceEntry, EvidenceStore
    from .workspace import WorkspaceError

    repo_root = Path.cwd()
    try:
        store = EvidenceStore(_runs_queue_directory(repo_root))
        snapshot = store.snapshot()
        if not snapshot.valid:
            print(f"pitwall agents: corrupt evidence store {store.path}", file=sys.stderr)
            return 1
        entries = [
            EvidenceEntry.from_dict(raw) for raw in snapshot.entries if raw.get("sha") == sha
        ]
    except (OSError, ValueError, WorkspaceError) as exc:
        print(f"pitwall agents: {exc}", file=sys.stderr)
        return 1
    if not entries:
        print(f"no evidence for {sha}")
        return 1
    for entry in entries:
        print(
            f"sha={entry.sha} kind={entry.kind} "
            f"green={'true' if entry.green else 'false'} "
            f"tampered={'true' if entry.tampered else 'false'} "
            f"setup={entry.setup_hash} round={entry.round} at={entry.at}"
        )
        if not entry.green:
            for command in entry.commands:
                if command.get("exitCode") != 0:
                    argv = json.dumps(list(command.get("argv", ())))
                    print(f"  command={argv} exit={command.get('exitCode')}")
                    break
    return 0


def _format_remaining(seconds: int) -> str:
    """Render a D1 deadline countdown for the inbox table."""
    if seconds < 0:
        return "expired"
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m"
    return f"{seconds // 3600}h"


def _inbox(json_output: bool, watch: bool = False, all_sessions: bool = False) -> int:
    """List unresolved asks and unacked steers across all runs.

    Same view the broker's ``GET /inbox`` serves; one schema, one builder.
    """
    from .broker import read_channel_inbox
    from .channel import ORCHESTRATOR_SESSION_ENV

    if watch:
        from .ask_watch import watch as watch_asks
        from .paths import state_root

        stop = threading.Event()

        def request_stop(_signum: int, _frame: Any) -> None:
            stop.set()

        previous_int = signal.signal(signal.SIGINT, request_stop)
        previous_term = signal.signal(signal.SIGTERM, request_stop)
        try:
            session_id = None if all_sessions else os.environ.get(ORCHESTRATOR_SESSION_ENV)
            return watch_asks(
                state_root(os.environ) / "events.jsonl",
                os.environ,
                session_id,
                out=sys.stdout,
                stop=stop,
            )
        finally:
            signal.signal(signal.SIGINT, previous_int)
            signal.signal(signal.SIGTERM, previous_term)
    inbox = read_channel_inbox(os.environ, None)
    asks = inbox["asks"]
    steers = inbox["steers"]
    if json_output:
        print(json.dumps(inbox, indent=2, sort_keys=True))
        return 0
    for gap in inbox.get("sequenceGaps", []):
        print(
            f"warning: {gap['dispatchId']} {gap['box']} sequence gap: {', '.join(gap['missing'])}",
            file=sys.stderr,
        )
    if not asks and not steers:
        print("inbox empty: nothing waits")
        return 0
    print("DISPATCH\tKIND\tID\tREMAINING\tSEVERITY\tTEXT")
    for ask in asks:
        remaining = (
            "expired"
            if ask.get("expired")
            else _format_remaining(cast(int, ask["deadlineRemainingS"]))
        )
        text = str(ask["question"]).replace("\n", " ")
        print(
            f"{ask['dispatchId']}\tASK\t{ask['askId']}\t{remaining}"
            f"\t{ask['severity']}/{ask['blockedOn']}\t{text[:80]}"
        )
    for steer in steers:
        text = str(steer["message"]).replace("\n", " ")
        remaining = "ignored" if steer.get("ignored") else "-"
        print(
            f"{steer['dispatchId']}\tSTEER\t{steer['steerId']}\t{remaining}\t{steer['kind']}\t{text[:80]}"
        )
    for dispatch_id in sorted({str(ask["dispatchId"]) for ask in asks}):
        print(f"context: pitwall agents runs diff {dispatch_id}")
    return 0


def _answer(
    dispatch_id: str,
    ask_id: str,
    choice: str,
    note: str | None,
    answered_by: str,
    json_output: bool,
) -> int:
    from .channel import answer_ask

    try:
        answer = answer_ask(
            os.environ,
            dispatch_id,
            ask_id,
            choice=choice,
            answered_by=answered_by,
            note=note,
            harness="operator",
        )
    except (FileNotFoundError, MailboxError) as exc:
        print(f"pitwall agents: {exc}", file=sys.stderr)
        return 1
    if json_output:
        print(json.dumps(answer, indent=2, sort_keys=True))
    else:
        run_id = find_run(os.environ, dispatch_id).name
        print(f"answered {run_id}/{ask_id}: {answer['choice']} (by {answer['answered_by']})")
    return 0


def _steer_gate() -> int:
    from .steer_gate import run_stdin

    return run_stdin(sys.stdin.buffer.read(1024 * 1024), os.environ, sys.stdout, sys.stderr)


def _install(harnesses: list[str] | None, plugin_hosts: list[str] | None) -> int:
    from . import installation

    try:
        result = installation.install(
            os.environ,
            installation.default_home(os.environ),
            harnesses=harnesses,
            plugin_hosts=plugin_hosts,
        )
    except (installation.InstallationError, OSError) as exc:
        print(f"pitwall agents: {exc}", file=sys.stderr)
        return 2
    print(f"installed {len(result.files)} files")
    if result.mcp_harnesses:
        print("registered the channel server with: " + ", ".join(result.mcp_harnesses))
    if result.skipped:
        print("skipped (CLI not found): " + "; ".join(result.skipped))
        print("install those CLIs, then run `pitwall agents install` again to register them")
    for warning in result.warnings:
        print(f"warning: {warning}", file=sys.stderr)
    return 0


def _uninstall() -> int:
    from . import installation

    try:
        result = installation.uninstall(os.environ, installation.default_home(os.environ))
    except (installation.InstallationError, OSError) as exc:
        print(f"pitwall agents: {exc}", file=sys.stderr)
        return 2
    print(f"removed {len(result.removed)} files")
    for warning in result.warnings:
        print(f"warning: {warning}", file=sys.stderr)
    return 0


def _steer(args: Any) -> int:
    from .channel import send_steer

    try:
        steer = send_steer(
            os.environ,
            args.dispatch_id,
            kind=args.kind,
            message=args.message,
            requires_ack=not args.no_ack,
            deadline_s=args.deadline,
            harness="operator",
        )
    except (FileNotFoundError, MailboxError) as exc:
        print(f"pitwall agents: {exc}", file=sys.stderr)
        return 1
    if args.json_output:
        print(json.dumps(steer, indent=2, sort_keys=True))
    else:
        print(
            f"steer {steer['steer_id']} sent to {args.dispatch_id}: [{steer['kind']}] {steer['message']}"
        )
    return 0


def _runs_stop(dispatch_id: str, message: str | None, grace: int) -> int:
    from .channel import load_channel_config, send_steer

    try:
        run_path = find_run(os.environ, dispatch_id)
        state = str(json.loads((run_path / "run.json").read_text(encoding="utf-8")).get("state"))
    except (FileNotFoundError, OSError, json.JSONDecodeError) as exc:
        print(f"pitwall agents: {exc}", file=sys.stderr)
        return 1
    try:
        reason = reconcile_run(os.environ, run_path)
    except (OSError, ValueError) as exc:
        print(f"pitwall agents: cannot reconcile run {run_path.name}: {exc}", file=sys.stderr)
        return 1
    if reason is not None:
        print(
            f"pitwall agents: run {run_path.name} was abandoned ({reason}); recorded as failed",
            file=sys.stderr,
        )
        return 1
    if state == "paused":
        print(
            f"pitwall agents: run {run_path.name} is paused; nothing is running (resume it or discard it)",
            file=sys.stderr,
        )
        return 1
    if state in TERMINAL_STATES:
        # A terminal record can still front a running harness (its supervisor was killed and
        # the reader that recorded the failure could not end it, e.g. it ran inside that
        # group): end it when the record names its process group. Records written before
        # process groups were recorded name none, so those harnesses are not reachable here.
        try:
            document = json.loads((run_path / "run.json").read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            print(f"pitwall agents: {exc}", file=sys.stderr)
            return 1
        pgid = terminate_harness(document, float(grace)) if isinstance(document, dict) else None
        if pgid is not None:
            print(
                f"run {run_path.name} is {state}, but its harness (process group {pgid}) "
                "was still running; it has been stopped"
            )
            return 0
    text = message if message else "stop: wrap up the current work and report"
    try:
        steer = send_steer(
            os.environ,
            dispatch_id,
            kind="stop",
            message=text,
            requires_ack=True,
            deadline_s=grace,
            harness="operator",
        )
    except (FileNotFoundError, MailboxError) as exc:
        print(f"pitwall agents: {exc}", file=sys.stderr)
        return 1
    if load_channel_config(run_path) is None:
        print(
            f"stop requested: steer {steer['steer_id']}; the run has no orchestrator channel, "
            f"so it is aborted in {grace}s"
        )
    else:
        print(
            f"stop requested: steer {steer['steer_id']}; the run is aborted if it has not "
            f"wrapped up within {grace}s"
        )
    return 0


def _doctor(
    harness: str | None,
    installation_only: bool,
    live_auth: bool,
    discover_models: bool,
    probe_routes: bool,
    json_output: bool,
) -> int:
    from .doctor import run_doctor

    try:
        report = run_doctor(
            None,
            os.environ,
            harness=harness,
            installation_only=installation_only,
            live_auth=live_auth,
            discover_models=discover_models,
            probe_routes=probe_routes,
        )
    except ValueError as exc:
        print(f"pitwall agents: {exc}", file=sys.stderr)
        return 2
    if json_output:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        for check in report["checks"]:
            scope = f"/{check['provider']}" if check.get("provider") else ""
            print(
                f"[{check['status']}] {check['category']}{scope} {check['id']}: {check['summary']}"
            )
            if check.get("remediation") and check["status"] != "PASS":
                print(f"  remediation: {check['remediation']}")
        print(f"doctor: {report['status']} ({report['summary']})")
    registry_failure = any(
        check["status"] == "FAIL" and check["id"].startswith("runtime.registry")
        for check in report["checks"]
    )
    if registry_failure:
        return 2
    return 1 if report["summary"]["fail"] else 0


def _setup_harnesses(dry_run: bool, no_color: bool) -> int:
    from .setup import HarnessSetupError, run_harness_setup

    try:
        return run_harness_setup(
            os.environ,
            dry_run=dry_run,
            no_color=no_color,
        )
    except HarnessSetupError as exc:
        print(f"pitwall agents: {exc}", file=sys.stderr)
        return 2


def _setup_pi(dry_run: bool) -> int:
    from .setup import HarnessSetupError, run_pi_setup

    try:
        return run_pi_setup(os.environ, dry_run=dry_run)
    except HarnessSetupError as exc:
        print(f"pitwall agents: {exc}", file=sys.stderr)
        return 2


def _setup_inventory(json_output: bool) -> int:
    from .capability_inventory import write_inventory

    try:
        inventory, json_path, markdown_path = write_inventory(_workflow_registry(), os.environ)
    except (OSError, RegistryError, ValueError) as exc:
        print(f"pitwall agents: cannot inventory harness capabilities: {exc}", file=sys.stderr)
        return 2
    if json_output:
        print(json.dumps(inventory, indent=2, sort_keys=True))
    else:
        capability_count = sum(
            len(names)
            for harness in inventory["harnesses"]
            for names in harness["capabilities"].values()
        )
        print(
            f"Inventoried {len(inventory['harnesses'])} detected harnesses and "
            f"{capability_count} capabilities."
        )
        print(f"  JSON: {json_path}")
        print(f"  Model context: {markdown_path}")
        if inventory["errors"]:
            print(f"  Warnings: {len(inventory['errors'])} config files could not be parsed.")
    return 0


def _workflow_registry() -> dict[str, object]:
    return load_registry()


def _harnesses(json_output: bool, check_updates: bool) -> int:
    from .harnesses.inventory import inspect_harnesses, render_table

    try:
        registry = _workflow_registry()
        installers = read_resource_json("config/harness-installers.json")
    except (RegistryError, ResourceError) as exc:
        print(f"pitwall agents: {exc}", file=sys.stderr)
        return 2
    home = _home_dir()
    try:
        config: dict[str, Any] | None = load_profiles(os.environ, registry=registry)
    except ProfilesError as exc:
        print(
            f"pitwall agents: agent profiles (pitwall.toml [agents.profiles]) not counted: {exc}",
            file=sys.stderr,
        )
        config = None
    rows = inspect_harnesses(
        registry, installers, config, os.environ, home, check_updates=check_updates
    )
    if json_output:
        print(
            json.dumps(
                [row.to_dict(include_updates=check_updates) for row in rows],
                indent=2,
                sort_keys=True,
            )
        )
    else:
        sys.stdout.write(render_table(rows, check_updates=check_updates))
    return 0


def _home_dir() -> Path:
    """The invoking user's home directory: ``$HOME``, else the account's home."""

    environment: Mapping[str, str] = os.environ
    return Path(environment.get("HOME", "~")).expanduser()


def _routes_context() -> tuple[dict[str, Any], dict[str, Any], Path]:
    registry = _workflow_registry()
    return (
        registry,
        load_profiles(os.environ, registry=registry),
        _home_dir(),
    )


def _routes_list(json_output: bool) -> int:
    from .profiles_resolve import describe_profile

    try:
        registry, config, home = _routes_context()
    except (ProfilesError, RegistryError) as exc:
        print(f"pitwall agents: {exc}", file=sys.stderr)
        return 2
    rows = [
        describe_profile(name, registry=registry, routes=config, env=os.environ, home=home)
        for name in config["models"]
    ]
    if json_output:
        print(json.dumps(rows, indent=2, sort_keys=True))
        return 0
    for row in rows:
        expires_in = row["expiresIn"]
        if expires_in is None:
            expiry = "-"
        elif expires_in < 0:
            expiry = f"expired {abs(expires_in) // 60}m ago"
        else:
            expiry = f"expires in {expires_in // 60}m"
        print(
            f"{row['name']}\t{row['model']}\t{row['harness'] or '-'}\t{row['seat'] or '-'}\t{row['endpointHost'] or '-'}\t{row['syncStatus']}\t{row['status']}\t{expiry}\t{row['effort'] or '-'}"
        )
    return 0


def _routes_show(name: str) -> int:
    from .profiles_resolve import describe_profile, resolve_profile

    try:
        registry, config, home = _routes_context()
    except (ProfilesError, RegistryError) as exc:
        print(f"pitwall agents: {exc}", file=sys.stderr)
        return 2
    if name not in config["models"]:
        print(f"pitwall agents: no route named {name!r}", file=sys.stderr)
        return 1
    entry = config["models"][name]
    payload: dict[str, object] = {
        "entry": entry,
        "summary": describe_profile(
            name, registry=registry, routes=config, env=os.environ, home=home
        ),
    }
    if isinstance(entry.get("endpoint"), str):
        payload["resolvedEndpoint"] = resolved_endpoint(entry)
    try:
        resolved = resolve_profile(
            name,
            registry=registry,
            routes=config,
            env=os.environ,
            home=home,
            prompt_source="<prompt>",
            caller_args=(),
        )
        payload["resolved"] = {
            **resolved.to_public_dict(),
            "argv": list(resolved.argv),
            "envKeys": list(resolved.env_keys),
            "nativeTo": list(resolved.native_to),
            "syncStatus": resolved.sync_status,
            "notices": list(resolved.notices),
            "effort": resolved.effort,
            "effortSource": resolved.effort_source,
        }
    except (ProfileConfigError, UsageError) as exc:
        payload["resolved"] = {"error": str(exc)}
    print(json.dumps(payload, indent=2, sort_keys=True))
    return 0


def _routes_probe(name: str, json_output: bool, timeout: float) -> int:
    from .profiles_probe import probe_profile

    try:
        registry, config, _home = _routes_context()
    except (ProfilesError, RegistryError) as exc:
        print(f"pitwall agents: {exc}", file=sys.stderr)
        return 2
    if name not in config["models"]:
        print(f"pitwall agents: no route named {name!r}", file=sys.stderr)
        return 1
    result = probe_profile(name, config["models"][name], env=os.environ, timeout=timeout)
    if json_output:
        print(json.dumps(result.to_dict(), indent=2, sort_keys=True))
    else:
        print(
            f"{name}: {result.status} — {result.detail}"
            + (f"\nlease: {result.lease_id}" if result.lease_id else "")
            + (f"\nremedy: {result.remedy}" if result.remedy else "")
        )
    return 0 if result.status in {"reachable", "warming", "not-applicable"} else 1


def _routes_discover(args: argparse.Namespace) -> int:
    from .broker import resolve_pitwall_api_token
    from .endpoints import DiscoveryError, discover_models

    name = args.name
    if name is not None and args.api_key_env is not None:
        print("pitwall agents: --api-key-env can only be used with --base-url", file=sys.stderr)
        return 2
    if name is not None:
        try:
            _registry, config, _home = _routes_context()
        except (ProfilesError, RegistryError) as exc:
            print(f"pitwall agents: {exc}", file=sys.stderr)
            return 2
        if name not in config["models"]:
            print(f"pitwall agents: no route named {name!r}", file=sys.stderr)
            return 1
        endpoint = config["models"][name].get("endpoint")
        if not endpoint:
            print(
                f"pitwall agents: route {name!r} has no endpoint; add one with --base-url",
                file=sys.stderr,
            )
            return 1
        base_url = str(endpoint["baseUrl"])
        key_env = endpoint.get("apiKeyEnv")
    else:
        base_url = str(args.base_url)
        key_env = args.api_key_env

    api_key = None
    if key_env:
        api_key, _resolved_key_env = resolve_pitwall_api_token(os.environ, str(key_env))
        if not api_key:
            if name is not None:
                message = (
                    f"route-shim: route {name!r} needs its configured API-key environment variable"
                )
            else:
                message = (
                    "profiles discover needs the --api-key-env variable set in the environment"
                )
            print(f"pitwall agents: {message}", file=sys.stderr)
            return 1
    try:
        result = discover_models(base_url, api_key=api_key, timeout=args.timeout)
    except DiscoveryError as exc:
        print(f"pitwall agents: {exc}", file=sys.stderr)
        return 1
    if args.json_output:
        print(json.dumps(result.to_dict(), indent=2, sort_keys=True))
    else:
        for model in result.models:
            print(f"{model.id}\t{model.state}")
    return 0


def _routes_refresh(args: argparse.Namespace) -> int:
    from .broker import (
        PITWALL_TOKEN_ENV,
        PitwallError,
        fetch_capability,
        record_sync,
        refreshed_entry,
        resolve_pitwall_api_token,
    )
    from .profiles_resolve import describe_profile

    try:
        registry, config, home = _routes_context()
    except (ProfilesError, RegistryError) as exc:
        print(f"pitwall agents: {exc}", file=sys.stderr)
        return 2
    if args.all_pitwall:
        names = [
            name
            for name, entry in config["models"].items()
            if (entry.get("origin") or {}).get("kind") == "pitwall"
        ]
    else:
        if args.name not in config["models"]:
            print(f"pitwall agents: no route named {args.name!r}", file=sys.stderr)
            return 1
        origin = config["models"][args.name].get("origin") or {}
        if origin.get("kind") != "pitwall":
            print(
                f"pitwall agents: route {args.name!r} has no Pitwall origin; recreate it with `pitwall agents profiles add`",
                file=sys.stderr,
            )
            return 2
        names = [args.name]

    failed = False
    for name in names:
        entry = config["models"][name]
        origin = entry.get("origin") or {}
        pitwall_url = (args.pitwall_url or str(origin["url"])).rstrip("/")
        key_env = str((entry.get("endpoint") or {}).get("apiKeyEnv") or PITWALL_TOKEN_ENV)
        token, token_env = resolve_pitwall_api_token(os.environ, key_env)
        if not token:
            print(
                "pitwall agents: the route's configured Pitwall token environment variable "
                "must be set (it is used for the capability lookup and never stored)",
                file=sys.stderr,
            )
            if args.all_pitwall:
                failed = True
                continue
            return 2
        try:
            info = fetch_capability(
                pitwall_url,
                str(origin["capability"]),
                token,
                token_env=token_env,
            )
            updated = {
                **config,
                "models": {
                    **config["models"],
                    name: refreshed_entry(entry, info, pitwall_url),
                },
            }
            save_profiles(os.environ, updated, registry=registry)
            config = load_profiles(os.environ, registry=registry)
            record_sync(os.environ, name, "refresh")
        except PitwallError as exc:
            print(f"pitwall agents: {exc}", file=sys.stderr)
            if args.all_pitwall:
                failed = True
                continue
            return 1
        except (OSError, ProfilesError, RegistryError) as exc:
            print(f"pitwall agents: {exc}", file=sys.stderr)
            if args.all_pitwall:
                failed = True
                continue
            return 2
        row = describe_profile(name, registry=registry, routes=config, env=os.environ, home=home)
        if args.json_output:
            print(json.dumps(row, indent=2, sort_keys=True))
        else:
            print(
                f"refreshed {name!r}: model {row['model']}; expiresAt {row.get('expiresAt') or 'none'}"
            )
    return 1 if failed else 0


def _routes_resolve(
    spec: str,
    json_output: bool,
    env_values: bool = False,
    *,
    explain_output: bool = False,
    policy_file: str | None = None,
    snapshot_file: str | None = None,
    observe: bool = False,
    task_class: str | None = None,
) -> int:
    if (policy_file is not None or snapshot_file is not None) and not explain_output:
        print(
            "pitwall agents profiles resolve: --policy and --snapshot require --explain",
            file=sys.stderr,
        )
        return 64
    if observe and not explain_output:
        print("pitwall agents profiles resolve: --observe requires --explain", file=sys.stderr)
        return 64
    if task_class is not None and not explain_output:
        print("pitwall agents profiles resolve: --task-class requires --explain", file=sys.stderr)
        return 64
    if explain_output:
        from . import policy as _policy
        from . import route_explain

        try:
            registry, config, home = _routes_context()
            policy_doc = _policy.load_policy(policy_file) if policy_file is not None else None
            snapshot = (
                route_explain.load_snapshot(snapshot_file)
                if snapshot_file is not None
                else route_explain.availability_snapshot(
                    os.environ, config, registry=registry, home=home
                )
            )
            trace = route_explain.explain(
                spec,
                env=os.environ,
                config=config,
                now=snapshot.now,
                policy=policy_doc,
                availability=snapshot,
                registry=registry,
                home=home,
            )
        except (_policy.PolicyError, ProfilesError, RegistryError, OSError, ValueError) as exc:
            print(f"pitwall agents: {exc}", file=sys.stderr)
            return EX_CONFIG
        observation: dict[str, Any] = {}
        observation_error: str | None = None
        if observe:
            from .profiles_resolve import explain_observation

            try:
                observation = explain_observation(
                    spec,
                    env=os.environ,
                    config=config,
                    trace=trace,
                    task_class_argument=task_class,
                )
            except Exception as exc:  # reason: observation must not change explain output or status
                # An unreadable store leaves the trace and the exit status as they are without
                # observation mode, and says so in one line. An exception raised without a message
                # is named by its class, so the line never comes out empty.
                observation_error = str(exc) or type(exc).__name__
        adaptive_record = _explain_adaptive_record(spec, config, trace, task_class)
        if json_output:
            document: dict[str, Any] = dict(trace)
            if observe:
                document["observation"] = (
                    {"unavailable": observation_error}
                    if observation_error is not None
                    else observation
                )
            if adaptive_record is not None:
                document["adaptive"] = adaptive_record
            print(json.dumps(document, indent=2, sort_keys=True))
        else:
            sys.stdout.write(route_explain.render_explain_text(trace))
            if observation_error is not None:
                sys.stdout.write(f"observation: unavailable ({observation_error})\n")
            elif observe:
                from .profiles_resolve import render_observation_text

                sys.stdout.write(render_observation_text(observation))
            if adaptive_record is not None:
                from .profiles_resolve import render_adaptive_text

                sys.stdout.write(render_adaptive_text(adaptive_record))
        return 0
    from .profiles_resolve import resolve_profile

    try:
        registry, config, home = _routes_context()
        resolved = resolve_profile(
            spec,
            registry=registry,
            routes=config,
            env=os.environ,
            home=home,
            prompt_source="<prompt>",
            caller_args=(),
        )
    except UsageError as exc:
        print(str(exc), file=sys.stderr)
        return 64
    except (ProfileConfigError, ProfilesError, RegistryError) as exc:
        print(str(exc), file=sys.stderr)
        return EX_CONFIG
    payload = {
        **resolved.to_public_dict(),
        "argv": list(resolved.argv),
        "envKeys": list(resolved.env_keys),
        "nativeTo": list(resolved.native_to),
        "syncStatus": resolved.sync_status,
        "notices": list(resolved.notices),
        "effort": resolved.effort,
        "effortSource": resolved.effort_source,
    }
    if env_values:
        # Asked for by name, for a host that launches the harness itself. May hold credentials.
        payload["env"] = dict(resolved.env_updates)
    if json_output:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(f"{resolved.spec} -> {resolved.harness} {resolved.model}")
        print(f"effort={resolved.effort or '-'}")
        print("argv: " + " ".join(resolved.argv))
        print("env: " + (", ".join(resolved.env_keys) or "-"))
        print(f"native to: {', '.join(resolved.native_to) or '-'}; sync: {resolved.sync_status}")
        for notice in resolved.notices:
            print(notice)
    return 0


def _routes_add(args: argparse.Namespace) -> int:
    from pitwall.providers.model_studio import catalog as model_studio

    from .broker import (
        PITWALL_TOKEN_ENV,
        PITWALL_URL_ENV,
        PitwallError,
        fetch_capability,
        proxy_base_url,
        resolve_pitwall_api_token,
    )

    if args.api_key is not None:
        print(
            "pitwall agents: agent profiles (pitwall.toml [agents.profiles]) never store keys; pass --api-key-env VAR and export VAR instead (apiKeyEnv)",
            file=sys.stderr,
        )
        return 2
    if args.auto_serve is not None and not args.from_pitwall:
        print("pitwall agents: --auto-serve requires --from-pitwall", file=sys.stderr)
        return 2
    try:
        auto_serve = parse_auto_serve(args.auto_serve) if args.auto_serve is not None else None
        limits = parse_limits(args.limits) if args.limits is not None else None
    except ProfilesError as exc:
        print(f"pitwall agents: {exc}", file=sys.stderr)
        return 2
    try:
        registry, config, _home = _routes_context()
    except (ProfilesError, RegistryError) as exc:
        print(f"pitwall agents: {exc}", file=sys.stderr)
        return 2
    existing = config["models"].get(args.name)
    if args.from_pitwall and existing is not None:
        existing_origin = existing.get("origin") or {}
        if (
            existing_origin.get("kind") == "pitwall"
            and existing_origin.get("capability") == args.from_pitwall
        ):
            print(
                f"pitwall agents: route {args.name!r} is already registered from Pitwall; "
                f"run `pitwall agents profiles refresh {args.name}`",
                file=sys.stderr,
            )
            return 4
        print(f"pitwall agents: route {args.name!r} already exists", file=sys.stderr)
        return 2
    extra_env: dict[str, str] = {}
    for item in args.env or []:
        key, separator, value = item.partition("=")
        if not separator or not key:
            print(f"pitwall agents: --env expects KEY=VALUE, got {item!r}", file=sys.stderr)
            return 2
        if ENV_NAME.fullmatch(key) is None:
            print(
                f"pitwall agents: --env name must be an UPPER_CASE environment variable, got {key!r}",
                file=sys.stderr,
            )
            return 2
        if SECRET_KEY.search(key):
            print(
                f"pitwall agents: --env {key} looks like an inline secret; agent profiles (pitwall.toml [agents.profiles]) only store apiKeyEnv names",
                file=sys.stderr,
            )
            return 2
        extra_env[key] = value
    expires_at = origin = None
    endpoint = args.endpoint
    base_url = args.base_url
    api_key_env = args.api_key_env
    model = args.model
    if endpoint is not None and (base_url is not None or api_key_env is not None):
        print(
            "pitwall agents: --endpoint is mutually exclusive with --base-url and --api-key-env",
            file=sys.stderr,
        )
        return 2
    if args.from_pitwall:
        if base_url or endpoint:
            print(
                "pitwall agents: --from-pitwall, --endpoint, and --base-url are mutually exclusive",
                file=sys.stderr,
            )
            return 2
        pitwall_url = (args.pitwall_url or os.environ.get(PITWALL_URL_ENV) or "").rstrip("/")
        if not pitwall_url:
            print(
                f"pitwall agents: set {PITWALL_URL_ENV} or pass --pitwall-url",
                file=sys.stderr,
            )
            return 2
        requested_api_key_env = api_key_env or PITWALL_TOKEN_ENV
        token, token_env = resolve_pitwall_api_token(os.environ, requested_api_key_env)
        if not token:
            print(
                "pitwall agents: the configured Pitwall token environment variable must be set "
                "(it is used for the capability lookup and never stored)",
                file=sys.stderr,
            )
            return 2
        api_key_env = requested_api_key_env
        base_url = proxy_base_url(pitwall_url, args.from_pitwall)
        lease_id = None
        if not model:
            try:
                info = fetch_capability(
                    pitwall_url,
                    args.from_pitwall,
                    token,
                    token_env=token_env,
                )
            except PitwallError as exc:
                print(f"pitwall agents: {exc}", file=sys.stderr)
                return 1
            if info.served_model_id is None:
                print(
                    "pitwall agents: Pitwall reports no served model for that capability; pass --model",
                    file=sys.stderr,
                )
                return 2
            model, expires_at, lease_id = (
                info.served_model_id,
                info.expires_at,
                info.lease_id,
            )
        origin = {
            "kind": "pitwall",
            "capability": args.from_pitwall,
            "leaseId": lease_id,
            "url": pitwall_url,
        }
    if not model:
        print("pitwall agents: profiles add requires --model or --from-pitwall", file=sys.stderr)
        return 2
    harness = args.harness
    if endpoint is not None:
        shared = config.get("endpoints", {}).get(endpoint)
        if isinstance(shared, Mapping) and shared.get("kind") == model_studio.KIND:
            if limits is None:
                try:
                    limits = model_studio.route_limits(model)
                except model_studio.ModelStudioConfigError as exc:
                    print(f"pitwall agents: {exc}", file=sys.stderr)
                    return 2
                if limits is None:
                    print(
                        f"pitwall agents: the catalog publishes no limits for {model!r}; pass --limits",
                        file=sys.stderr,
                    )
                    return 2
            harness = harness or str(config["defaults"]["endpointHarness"])
    try:
        updated = add_profile(
            config,
            args.name,
            model=model,
            harness=harness,
            endpoint=endpoint,
            base_url=base_url,
            api_key_env=api_key_env,
            args=tuple(args.arg or []),
            env=extra_env,
            limits=limits,
            seat=args.seat,
            effort=args.effort,
            workspace=args.workspace,
            task_mode=args.task_mode,
            expires_at=expires_at,
            origin=origin,
            auto_serve=auto_serve,
            account=args.account,
        )
        path = save_profiles(os.environ, updated, registry=registry)
    except (ProfilesError, RegistryError) as exc:
        print(f"pitwall agents: {exc}", file=sys.stderr)
        return 2
    print(f"saved {args.name} to {path}")
    return 0


def _routes_add_model_studio_endpoint(args: argparse.Namespace) -> int:
    from pitwall.providers.model_studio import catalog as model_studio

    env = os.environ
    plan = args.plan or env.get("MODEL_STUDIO_PLAN")
    raw: dict[str, Any] = {
        "kind": model_studio.KIND,
        "apiKeyEnv": args.api_key_env or "MODEL_STUDIO_API_KEY",
    }
    for key, value in (
        ("plan", plan),
        ("tier", args.tier or env.get("MODEL_STUDIO_TIER")),
        ("region", args.region or env.get("MODEL_STUDIO_REGION")),
        ("workspace", args.model_studio_workspace or env.get("MODEL_STUDIO_WORKSPACE_ID")),
        ("protocol", args.protocol),
        ("renewsOn", args.renews_on or env.get("MODEL_STUDIO_RENEWS_ON")),
    ):
        if value:
            raw[key] = value
    if args.concurrency is not None:
        raw["concurrency"] = args.concurrency
    token_plan = (
        model_studio.load_catalog()["plans"].get(plan or "", {}).get("family") == "token-plan"
    )
    if token_plan and (
        args.accept_token_plan_automation
        or env.get(model_studio.AUTOMATION_ENV) == model_studio.AUTOMATION_ACCEPT
    ):
        raw["tokenPlanAutomation"] = model_studio.AUTOMATION_ACCEPT
    try:
        registry, config, _home = _routes_context()
        updated: dict[str, Any] = json.loads(json.dumps(config))
        updated.setdefault("endpoints", {})[args.name] = raw
        path = save_profiles(os.environ, updated, registry=registry)
    except (ProfilesError, RegistryError) as exc:
        print(f"pitwall agents: {exc}", file=sys.stderr)
        return 2
    print(f"saved endpoint {args.name} to {path}")
    if token_plan and "tokenPlanAutomation" not in raw:
        print(
            "note: headless dispatch through this Token Plan endpoint is refused until you accept the "
            "automation risk (--accept-token-plan-automation); the Token Plan terms allow interactive use only",
        )
    return 0


def _routes_remove(name: str) -> int:
    try:
        registry, config, _home = _routes_context()
        save_profiles(os.environ, remove_profile(config, name), registry=registry)
    except ProfilesError as exc:
        print(f"pitwall agents: {exc}", file=sys.stderr)
        return 1
    except RegistryError as exc:
        print(f"pitwall agents: {exc}", file=sys.stderr)
        return 2
    print(f"removed {name}")
    return 0


def _routes_sync(harness: str | None, dry_run: bool, yes: bool) -> int:
    from .profiles_sync import apply_plan, plan_sync, render_diff

    try:
        registry, config, home = _routes_context()
        plans = plan_sync(config, registry=registry, env=os.environ, home=home, harness=harness)
    except (ProfilesError, RegistryError, ProfileSyncError) as exc:
        print(f"pitwall agents: {exc}", file=sys.stderr)
        return 2 if isinstance(exc, (ProfilesError, RegistryError)) else 1
    if not plans:
        print("no config-sync harness selected; nothing to do")
        return 0
    for plan in plans:
        print(f"== {plan.harness}: {plan.path} ({', '.join(plan.routes) or 'no endpoint routes'})")
        if not plan.changed:
            print("already synced")
            continue
        print(render_diff(plan), end="")
        if dry_run:
            continue
        if plan.harness == "cline":
            print(
                "WARNING: cline auth stores the key value in ~/.cline/data/settings/providers.json"
            )
        if not yes:
            if not sys.stdin.isatty():
                print(
                    "pitwall agents: refusing to write without confirmation; rerun with --yes",
                    file=sys.stderr,
                )
                return 2
            if input("Apply this change? [y/N] ").strip().lower() not in {"y", "yes"}:
                print("skipped")
                continue
        backup = apply_plan(plan)
        print(f"wrote {plan.path}" + (f" (backup {backup})" if backup else ""))
    return 0


def _render_channel_preview(plan: Any, harness: str, command: str, remove: bool) -> str:
    """The path and the managed channel entry only, never the rest of the harness config.

    A unified diff would echo unchanged context lines, and harness configs can hold other
    servers' literal credentials.
    """
    from .capability_inventory import CHANNEL_SERVER_NAME
    from .mcp_registration import render_entry

    lines: list[str] = []
    if plan.before != plan.after:
        if remove:
            lines.append(f"removes the {CHANNEL_SERVER_NAME!r} server from {plan.path}")
        else:
            entry = render_entry(harness, command)
            text = entry.rstrip("\n") if isinstance(entry, str) else json.dumps(entry, indent=2)
            lines.append(f"adds this {CHANNEL_SERVER_NAME!r} server to {plan.path}:")
            lines.append(text)
    if plan.commands:
        lines.append("commands:")
        lines.extend(f"  {shlex.join(one)}" for one in plan.commands)
    return "".join(f"{line}\n" for line in lines)


def setup_mcp(
    harnesses: list[str] | None,
    command: str | None,
    remove: bool,
    dry_run: bool,
    yes: bool,
    *,
    scope: str = "user",
    project_root: Path | None = None,
) -> int:
    from .capability_inventory import CHANNEL_HARNESSES
    from .mcp_registration import (
        PROJECT_CHANNEL_FILES,
        RegistrationError,
        channel_server_command,
        plan_project_registration,
        plan_registration,
    )
    from .profiles_sync import apply_plan
    from .setup import resolve_harness_binary

    if scope == "project":
        unsupported = [name for name in harnesses or [] if name not in PROJECT_CHANNEL_FILES]
        if project_root is None or not harnesses or unsupported:
            print(
                "pitwall agents: project-scope channel registration supports only "
                f"{', '.join(sorted(PROJECT_CHANNEL_FILES))}"
                + (f"; {', '.join(unsupported)} register at user scope" if unsupported else ""),
                file=sys.stderr,
            )
            return 2

    if command is None:
        try:
            command = channel_server_command(os.environ)
        except RegistrationError as exc:
            print(f"pitwall agents: {exc}", file=sys.stderr)
            return 2
    home = _home_dir()
    detection_env = dict(os.environ)
    detection_env.setdefault("PATH", "/usr/bin:/bin")
    if harnesses:
        selected = list(harnesses)
    elif remove:
        selected = list(CHANNEL_HARNESSES)
    else:
        selected = [
            harness
            for harness in CHANNEL_HARNESSES
            if (
                resolve_harness_binary(harness, detection_env, home)
                if harness != "copilot"
                else shutil.which("copilot", path=detection_env.get("PATH"))
            )
            is not None
        ]
    exit_code = 0
    for harness in selected:
        try:
            if scope == "project":
                assert project_root is not None
                plan = plan_project_registration(harness, project_root, command, remove=remove)
            else:
                plan = plan_registration(harness, os.environ, home, command=command, remove=remove)
        except (RegistrationError, KeyError) as exc:
            if remove:
                print(f"skipped {harness}: {exc}")
                continue
            print(f"pitwall agents: {exc}", file=sys.stderr)
            return 2
        print(f"== {harness}: {plan.path}")
        if not plan.changed:
            print("not registered" if remove else "already registered")
            continue
        print(_render_channel_preview(plan, harness, command, remove), end="")
        if dry_run:
            continue
        if not yes:
            if not sys.stdin.isatty():
                print(
                    "pitwall agents: refusing to write without confirmation; rerun with --yes",
                    file=sys.stderr,
                )
                return 2
            if input("Apply this change? [y/N] ").strip().lower() not in {"y", "yes"}:
                print("skipped")
                continue
        backup = apply_plan(plan)
        print(f"wrote {plan.path}" + (f" (backup {backup})" if backup else ""))
    return exit_code


def _workflow_run(path: Path, host: str) -> int:
    from .execution import ExecutionError
    from .scheduler import WorkflowRunError, run_workflow
    from .workflow import WorkflowError

    try:
        state = run_workflow(
            path,
            host=host,
            repo_root=Path.cwd(),
            env=os.environ,
            registry=_workflow_registry(),
        )
    except (
        ExecutionError,
        WorkflowError,
        WorkflowRunError,
        RegistryError,
        OSError,
        json.JSONDecodeError,
    ) as exc:
        print(f"pitwall agents: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(state, indent=2, sort_keys=True))
    return 0 if state["status"] == "succeeded" else 1


def _workflow_resume(workflow_id: str, host: str | None) -> int:
    from .execution import ExecutionError
    from .scheduler import WorkflowRunError, resume_workflow
    from .workflow import WorkflowError

    try:
        state = resume_workflow(
            workflow_id,
            repo_root=Path.cwd(),
            env=os.environ,
            registry=_workflow_registry(),
            declared_host=host,
        )
    except (
        ExecutionError,
        WorkflowError,
        WorkflowRunError,
        RegistryError,
        OSError,
        json.JSONDecodeError,
    ) as exc:
        print(f"pitwall agents: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(state, indent=2, sort_keys=True))
    return 0 if state["status"] == "succeeded" else 1


def _workflow_list(json_output: bool) -> int:
    from .scheduler import list_workflows

    states = list_workflows(os.environ)
    if json_output:
        print(json.dumps(states, indent=2, sort_keys=True))
    else:
        for state in states:
            print(
                f"{state.get('workflowId', '-')}\t{state.get('status', '-')}\t{state.get('name', '-')}"
            )
    return 0


def _workflow_show(workflow_id: str) -> int:
    from .scheduler import WorkflowRunError, show_workflow

    try:
        state = show_workflow(os.environ, workflow_id)
    except WorkflowRunError as exc:
        print(f"pitwall agents: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(state, indent=2, sort_keys=True))
    return 0


def _workflow_cancel(workflow_id: str) -> int:
    from .scheduler import WorkflowRunError, cancel_workflow

    try:
        state = cancel_workflow(os.environ, workflow_id)
    except WorkflowRunError as exc:
        print(f"pitwall agents: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(state, indent=2, sort_keys=True))
    return 0


def _pitwall_install(host: str, port: int, enable: bool) -> int:
    from .execution import ExecutionError, child_execution

    try:
        descriptor = child_execution(os.environ)
    except ExecutionError as exc:
        print(f"pitwall agents: cannot generate receiver service: {exc}", file=sys.stderr)
        return 2
    command = shlex.join(
        [*descriptor.argv, "broker", "receiver", "--host", host, "--port", str(port)]
    )
    if sys.platform == "darwin":
        try:
            path = _write_protected_handoff(
                prefix="pitwall-agents-launchagent-",
                suffix=".command",
                contents=f"{command}\n",
            )
        except OSError:
            print(
                "pitwall agents: could not create the protected LaunchAgent command file",
                file=sys.stderr,
            )
            return 1
        print(
            f"Install a LaunchAgent using the protected command file {path} (mode 0600); "
            "delete the file after configuring ProgramArguments.\n"
            "Set the documented receiver credential in the launchd environment; "
            "credentials must not be placed in the plist."
        )
        return 0
    home = _home_dir()
    unit = home / ".config" / "systemd" / "user" / "pitwall-agents-broker.service"
    unit.parent.mkdir(parents=True, exist_ok=True)
    unit.write_text(
        "[Unit]\n"
        "Description=Pitwall agents broker webhook receiver\n\n"
        "[Service]\n"
        f"ExecStart={command}\n"
        "Restart=on-failure\n\n"
        "[Install]\n"
        "WantedBy=default.target\n",
        encoding="utf-8",
    )
    print(f"wrote {unit}")
    if enable:
        result = subprocess.run(
            ["systemctl", "--user", "enable", "--now", unit.name],
            check=False,
        )
        return result.returncode
    print(f"run `systemctl --user enable --now {unit.name}` to enable it")
    return 0


def _pitwall_receiver(args: argparse.Namespace) -> int:
    from .broker import PitwallSyncError, run_receiver

    if args.host not in {"127.0.0.1", "::1"}:
        print(
            "pitwall agents: receiver host must be loopback (127.0.0.1 or ::1)",
            file=sys.stderr,
        )
        return 2
    if args.enable and not args.install:
        print("pitwall agents: --enable requires --install", file=sys.stderr)
        return 2
    if args.install:
        return _pitwall_install(args.host, args.port, args.enable)
    try:
        run_receiver(args.host, args.port, os.environ, _workflow_registry())
    except (PitwallSyncError, OSError, RegistryError) as exc:
        print(f"pitwall agents: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 0
    return 0


def _write_protected_handoff(*, prefix: str, suffix: str, contents: str) -> Path:
    """Write sensitive local handoff text to a fresh mode-0600 file."""

    descriptor, raw_path = tempfile.mkstemp(
        prefix=prefix,
        suffix=suffix,
        text=True,
    )
    path = Path(raw_path)
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(contents)
    except BaseException:
        with contextlib.suppress(OSError):
            os.close(descriptor)
        path.unlink(missing_ok=True)
        raise
    return path


def _pitwall_subscribe(receiver_url: str) -> int:
    from .broker import (
        PITWALL_SUBSCRIPTION_TOKEN_ENV,
        PITWALL_URL_ENV,
        PitwallSyncError,
        create_subscription,
        resolve_subscription_token,
        webhook_secret_export_env,
    )

    pitwall_url = os.environ.get(PITWALL_URL_ENV, "").rstrip("/")
    token, _token_env = resolve_subscription_token(os.environ)
    if not pitwall_url or not token:
        print(
            f"pitwall agents: set {PITWALL_URL_ENV} and {PITWALL_SUBSCRIPTION_TOKEN_ENV}; "
            f"the token needs the webhook:admin scope",
            file=sys.stderr,
        )
        return 2
    secret_env = webhook_secret_export_env(os.environ)
    if ENV_NAME.fullmatch(secret_env) is None:
        print(
            "pitwall agents: the configured receiver credential environment name is invalid",
            file=sys.stderr,
        )
        return 2
    try:
        subscription = create_subscription(pitwall_url, token, receiver_url)
    except PitwallSyncError as exc:
        print(f"pitwall agents: {exc}", file=sys.stderr)
        return 1
    secret = subscription.get("signing_secret") or subscription.get("secret")
    if isinstance(secret, str) and secret:
        try:
            path = _write_protected_handoff(
                prefix="pitwall-agents-subscription-",
                suffix=".env",
                contents=f"export {secret_env}={shlex.quote(secret)}\n",
            )
        except OSError:
            print(
                "pitwall agents: could not create the protected subscription credential file",
                file=sys.stderr,
            )
            return 1
        print(
            f"subscription created; wrote one-time credential file {path} (mode 0600); "
            "source it, then delete it"
        )
    else:
        print("subscription created, but the API response did not include its signing credential")
    return 0


def _pitwall_watch(interval: float) -> int:
    stopping = threading.Event()

    def stop(_signum: int, _frame: object) -> None:
        stopping.set()

    previous_int = signal.signal(signal.SIGINT, stop)
    previous_term = signal.signal(signal.SIGTERM, stop)
    failed = False
    try:
        while not stopping.is_set():
            result = _routes_refresh(
                argparse.Namespace(
                    all_pitwall=True,
                    name=None,
                    pitwall_url=None,
                    json_output=False,
                )
            )
            failed = failed or result != 0
            stopping.wait(interval)
    finally:
        signal.signal(signal.SIGINT, previous_int)
        signal.signal(signal.SIGTERM, previous_term)
    return 1 if failed else 0


def _interval_argument(value: str) -> float:
    from .broker import parse_interval

    try:
        return parse_interval(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


class _VersionAction(argparse.Action):
    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: object,
        option_string: str | None = None,
    ) -> None:
        from .execution import ExecutionError, distribution_version

        del namespace, values, option_string
        try:
            version = distribution_version(os.environ)
        except ExecutionError as exc:
            parser.exit(2, f"{parser.prog}: {exc}\n")
        print(f"pitwall agents {version}")
        parser.exit(0)


def _program_name() -> str:
    return "pitwall agents"


def _add_dispatch_commands(subparsers: Any) -> None:
    dispatch = subparsers.add_parser(
        "dispatch",
        help="Run one prompt through a harness or a named profile (what the shims call).",
    )
    dispatch.add_argument(
        "harness",
        choices=(
            "agy",
            "cline",
            "codex",
            "claude",
            "dsh",
            "goose",
            "grok",
            "hermes",
            "kimi",
            "mcode",
            "muse",
            "opencode",
            "pi",
            "qwen",
            "zcode",
            "route",
        ),
    )
    dispatch.add_argument("harness_args", nargs=argparse.REMAINDER)
    internal = subparsers.add_parser(
        "_shim", add_help=False, help="Internal: entry point of the installed shims."
    )
    internal.add_argument(
        "harness",
        choices=(
            "agy",
            "cline",
            "codex",
            "claude",
            "dsh",
            "goose",
            "grok",
            "hermes",
            "kimi",
            "mcode",
            "muse",
            "opencode",
            "pi",
            "qwen",
            "zcode",
            "route",
        ),
    )
    internal.add_argument("harness_args", nargs=argparse.REMAINDER)
    subparsers.add_parser(
        "_steer-gate", add_help=False, help="Internal: the steering gate the plugin hooks call."
    )
    install = subparsers.add_parser(
        "install",
        help="Write the shims, install the plugins, and register the channel MCP server.",
    )
    upgrade = install.add_mutually_exclusive_group()
    upgrade.add_argument(
        "--preview", action="store_true", help="Preview offline upgrade from this staged wheel."
    )
    upgrade.add_argument(
        "--upgrade", metavar="SHA256", help="Apply the pinned preview without provider commands."
    )
    upgrade.add_argument(
        "--rollback", metavar="SHA256", help="Restore a previous upgrade snapshot."
    )
    install.add_argument(
        "--harness",
        action="append",
        dest="harnesses",
        help="Register the channel server with this harness (repeatable; default: detected).",
    )
    install.add_argument(
        "--plugin-host",
        action="append",
        dest="plugin_hosts",
        help="Register the plugins with this host CLI (repeatable; default: found on PATH).",
    )
    subparsers.add_parser("uninstall", help="Remove exactly what `install` wrote.")
    subparsers.add_parser(
        "migrate", help="Report and move state left by the standalone Agent Routing tool."
    )


def _worktrees_list(json_output: bool) -> int:
    from .worktree_report import WorktreeReportError, collect, render

    try:
        rows = collect(os.environ, Path.cwd())
    except WorktreeReportError as exc:
        print(f"pitwall agents: {exc}", file=sys.stderr)
        return 1
    if json_output:
        print(json.dumps({"worktrees": [row.to_dict() for row in rows]}))
    else:
        print(render(rows))
    return 0


_CD_FILE_VARIABLE = "PITWALL_AGENTS_CD_FILE"


def _cd_file_target() -> str | None:
    """Return the directory-change file the caller asked for, if any."""
    target = os.environ.get(_CD_FILE_VARIABLE, "")
    return target or None


def _write_cd_file(target: str, value: str) -> bool:
    """Write ``value`` and a newline to ``target``; warn instead of failing."""
    try:
        Path(target).write_text(f"{value}\n", encoding="utf-8")
    except OSError as exc:
        print(f"pitwall agents: warning: cannot write {target}: {exc}", file=sys.stderr)
        return False
    return True


def _runs_path(dispatch_id: str | None, cd: bool) -> int:
    from .worktree_report import _workspace_for

    dispatch_id = _infer_dispatch_id(dispatch_id, "path")
    if dispatch_id is None:
        return 2
    try:
        path = find_run(os.environ, dispatch_id)
    except FileNotFoundError as exc:
        print(f"pitwall agents: {exc}", file=sys.stderr)
        return 1
    workspace = _workspace_for(os.environ, path.name)
    worktree = workspace.get("path") if workspace is not None else None
    if not isinstance(worktree, str) or not worktree:
        print(
            f"pitwall agents: run {path.name} uses the shared workspace; "
            "inspect the files named by its asks in place",
            file=sys.stderr,
        )
        return 1
    if not cd:
        print(worktree)
        return 0
    target = _cd_file_target()
    if target is None:
        print(worktree)
        print(
            'tip: run  eval "$(pitwall agents shell-init bash)"  '
            "and use  pwcd <id>  to change directory",
            file=sys.stderr,
        )
        return 0
    if not _write_cd_file(target, worktree):
        print(worktree)
    return 0


def _worktrees_prune(dry_run: bool, force: bool) -> int:
    from .base_pin import pinned_base_branch
    from .queue_store import queue_directory
    from .workspace import WorkspaceError, _repository_common_dir, _run_git
    from .worktree_cleanup import apply_cleanup, plan_cleanup
    from .worktree_report import WorktreeReportError, _worktree_entries

    cwd = Path.cwd()
    try:
        cwd_real = cwd.resolve()
        common_dir, _ = _repository_common_dir(cwd)
        entries = _worktree_entries(common_dir)
    except (OSError, WorkspaceError) as exc:
        print(f"pitwall agents: {exc}", file=sys.stderr)
        return 1
    roots = [Path(entry["worktree"]) for entry in entries if entry.get("worktree")]
    if not roots:
        print(f"pitwall agents: no worktrees registered in {cwd}", file=sys.stderr)
        return 1
    repo_root = roots[0].resolve()

    try:
        directory = queue_directory(os.environ, repo_root)
        base_ref = "HEAD"
        if directory.is_dir():
            base_ref = pinned_base_branch(directory) or "HEAD"
    except (OSError, ValueError, WorkspaceError) as exc:
        print(f"pitwall agents: {exc}", file=sys.stderr)
        return 1

    if not dry_run:
        _run_git(["worktree", "prune"], cwd=repo_root, check=False)
    try:
        items = plan_cleanup(os.environ, repo_root, base_ref=base_ref, force=force)
    except (OSError, WorktreeReportError, WorkspaceError) as exc:
        print(f"pitwall agents: {exc}", file=sys.stderr)
        return 1

    if dry_run:
        for item in items:
            if item.action == "remove":
                print(f"would remove {item.path}")
            else:
                print(f"kept {item.path}: {item.reason}")
        return 0

    try:
        results = apply_cleanup(os.environ, repo_root, items)
    except Exception as exc:
        # reason: prune reports cleanup failures and still exits 0
        results = []
        print(f"pitwall agents: cleanup failed: {exc}", file=sys.stderr)
    by_id = {result.dispatch_id: result for result in results}
    reasons = {item.dispatch_id: item.reason for item in items}
    removed: list[Path] = []
    for item in items:
        result = by_id.get(item.dispatch_id)
        if item.action == "keep":
            print(f"kept {item.path}: {item.reason}")
        elif result is not None and result.removed:
            print(f"remove {result.path}")
            removed.append(Path(result.path))
        elif result is not None:
            print(f"kept {result.path}: {result.error or reasons.get(item.dispatch_id, 'failed')}")
        else:
            print(f"kept {item.path}: not attempted")
    if any(cwd_real == path or path in cwd_real.parents for path in removed):
        print(f"now in a removed worktree; cd {repo_root}")
        target = _cd_file_target()
        if target is not None:
            _write_cd_file(target, str(repo_root))
    return 0


def _add_worktree_commands(subparsers: Any) -> None:
    worktrees = subparsers.add_parser(
        "worktrees", help="List or prune the worktrees Pitwall created."
    )
    worktree_commands = worktrees.add_subparsers(dest="worktrees_command", required=True)
    listing = worktree_commands.add_parser(
        "list", help="List dispatch, integration and foreign worktrees."
    )
    listing.add_argument(
        "--json", action="store_true", dest="json_output", help="Print one JSON object."
    )
    pruning = worktree_commands.add_parser(
        "prune",
        help=(
            "Remove owned, terminal, merged, clean worktrees; foreign worktrees are never removed."
        ),
    )
    pruning.add_argument(
        "--dry-run",
        action="store_true",
        dest="dry_run",
        help="Print what would be removed without changing anything.",
    )
    pruning.add_argument(
        "--force",
        action="store_true",
        help="Also remove dirty owned worktrees; never foreign or in-progress ones.",
    )


def _add_shell_init_command(subparsers: Any) -> None:
    shell_init = subparsers.add_parser(
        "shell-init",
        help="Print a shell wrapper (pwcd) that changes into a run's worktree.",
    )
    shell_init.add_argument("shell", choices=("bash", "zsh", "fish"))
    shell_init.add_argument("--quiet", action="store_true", help="Omit the leading comment lines.")


def _add_completion_command(subparsers: Any) -> None:
    completion = subparsers.add_parser(
        "completion",
        help="Print a shell completion script for the pitwall command.",
    )
    completion.add_argument("shell", choices=("bash", "zsh", "fish"))


def _add_run_commands(subparsers: Any) -> None:
    runs = subparsers.add_parser(
        "runs", help="List, inspect, resume, stop, apply, and clean up dispatch runs."
    )
    run_commands = runs.add_subparsers(dest="runs_command", required=True)
    listing = run_commands.add_parser("list", help="List recorded runs.")
    listing.add_argument(
        "--json", action="store_true", dest="json_output", help="Print one JSON array."
    )
    usage = run_commands.add_parser(
        "usage", help="Report token usage grouped by launching session."
    )
    session = usage.add_mutually_exclusive_group()
    session.add_argument("--session", help="Show usage for this exact session key.")
    session.add_argument(
        "--current",
        action="store_true",
        help="Show usage for the session that launched this command.",
    )
    usage.add_argument(
        "--since", metavar="YYYY-MM-DD", help="Include dispatches on or after this date."
    )
    usage.add_argument(
        "--json", action="store_true", dest="json_output", help="Print the report as JSON."
    )
    timing_cmd = run_commands.add_parser(
        "timing",
        help="Show timing breakdown for one run or an aggregated workflow, group, or queue task.",
    )
    timing_cmd.add_argument("dispatch_id", nargs="?", default=None)
    timing_selector = timing_cmd.add_mutually_exclusive_group()
    timing_selector.add_argument(
        "--workflow", dest="workflow_id", help="Aggregate timing for this workflow id."
    )
    timing_selector.add_argument(
        "--group", dest="group", help="Aggregate timing for this route group."
    )
    timing_selector.add_argument(
        "--queue-task", dest="queue_task_id", help="Aggregate timing for this queue task id."
    )
    timing_cmd.add_argument(
        "--json", action="store_true", dest="json_output", help="Print the timing report as JSON."
    )
    repair = run_commands.add_parser(
        "repair-ledger", help="Reconcile deferred reporting rows without dispatch."
    )
    repair.add_argument("dispatch_id")
    show = run_commands.add_parser("show", help="Show one run record.")
    show.add_argument(
        "--decision", action="store_true", help="Check the current decision and artifact evidence."
    )
    show.add_argument("dispatch_id", nargs="?", default=None)
    logs = run_commands.add_parser("logs", help="Print a run's stdout and/or stderr.")
    logs.add_argument("dispatch_id")
    logs.add_argument("--channel", choices=("stdout", "stderr", "both"), default="stdout")
    path_command = run_commands.add_parser(
        "path", help="Print the isolated worktree path of one run."
    )
    path_command.add_argument("dispatch_id", nargs="?", default=None)
    path_command.add_argument(
        "--cd",
        action="store_true",
        help="Write the path to $PITWALL_AGENTS_CD_FILE instead of printing it.",
    )
    cleanup = run_commands.add_parser(
        "cleanup",
        help=(
            "Remove old finished runs; a run whose worktree still exists is kept "
            "(use `runs discard` for it)."
        ),
        description=(
            "Remove old finished runs; a run whose worktree still exists is kept "
            "(use `runs discard` for it)."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    cleanup.add_argument("--older-than", type=_parse_age, metavar="DAYS")
    cleanup.add_argument("--all", action="store_true")
    cleanup.add_argument(
        "--dry-run",
        action="store_true",
        help="Report what would be removed without modifying or deleting files.",
    )
    cleanup.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        help="Print the cleanup report as JSON.",
    )
    cleanup.add_argument(
        "--class",
        dest="retention_class",
        choices=("raw-diagnostics",),
        help="Prune only files in this retention class (for example, raw-diagnostics).",
    )
    diff = run_commands.add_parser("diff", help="Show the changes a worktree run made.")
    diff.add_argument("dispatch_id", nargs="?", default=None)
    deliver = run_commands.add_parser(
        "deliver", help="Commit a dispatch worktree and run its quick gates."
    )
    deliver.add_argument("dispatch_id")
    merge = run_commands.add_parser(
        "merge", help="Merge a delivered dispatch into the queue's integration branch."
    )
    merge.add_argument("dispatch_id")
    merge_mode = merge.add_mutually_exclusive_group()
    merge_mode.add_argument("--resume", action="store_true")
    merge_mode.add_argument(
        "--abort",
        action="store_true",
        help="Discard a stale merge state for this task instead of merging.",
    )
    merge.add_argument("--queue-id", dest="queue_id")
    merge.add_argument("--json", action="store_true", dest="json_output")
    merge.add_argument("--verbose", action="store_true")
    land = run_commands.add_parser(
        "land", help="Fast-forward the base branch to the queue's integration tip."
    )
    land.add_argument("--queue-id", dest="queue_id")
    land.add_argument("--json", action="store_true", dest="json_output")
    land.add_argument("--verbose", action="store_true")
    evidence = run_commands.add_parser(
        "evidence", help="Print the gate evidence recorded for one commit."
    )
    evidence.add_argument("sha")
    apply = run_commands.add_parser(
        "apply", help="Apply a worktree run's changes to a target checkout."
    )
    apply.add_argument("dispatch_id", nargs="?", default=None)
    apply.add_argument("--target", type=Path, default=Path.cwd())
    apply.add_argument(
        "--commits",
        action="store_true",
        help="cherry-pick captured commits before applying working changes",
    )
    discard = run_commands.add_parser(
        "discard", help="Discard a worktree run's branch and worktree."
    )
    discard.add_argument("dispatch_id", nargs="?", default=None)
    discard.add_argument("--yes", action="store_true")
    resume = run_commands.add_parser(
        "resume", help="Resume a run paused for answers to its questions."
    )
    resume.add_argument("dispatch_id")
    stop = run_commands.add_parser(
        "stop", help="Ask a running dispatch to stop, then terminate it after a grace period."
    )
    stop.add_argument("dispatch_id")
    stop.add_argument("--message")
    stop.add_argument("--grace", type=int, default=60)
    steer = subparsers.add_parser(
        "steer", help="Send a steer (priority, scope, stop, ...) to a running dispatch."
    )
    steer.add_argument("dispatch_id")
    steer.add_argument("--kind", choices=sorted(STEER_KINDS), required=True)
    steer.add_argument("--message", required=True)
    steer.add_argument("--no-ack", action="store_true", dest="no_ack")
    steer.add_argument("--deadline", type=int, default=300)
    steer.add_argument("--json", action="store_true", dest="json_output")


def _add_outcome_commands(subparsers: Any) -> None:
    outcomes = subparsers.add_parser(
        "outcomes", help="Record and audit outcome labels for finished runs."
    )
    outcome_commands = outcomes.add_subparsers(dest="outcomes_command", required=True)
    label = outcome_commands.add_parser("label", help="Bind a verdict to one recorded dispatch.")
    label.add_argument("dispatch_id")
    label.add_argument(
        "--verdict", choices=_OUTCOME_VERDICTS, required=True, help="The verdict on the work."
    )
    label.add_argument(
        "--source", choices=_OUTCOME_SOURCES, required=True, help="Who judged the work."
    )
    label.add_argument(
        "--class",
        dest="task_class",
        choices=_OUTCOME_CLASSES,
        required=True,
        help="The task class of the dispatch.",
    )
    label.add_argument(
        "--difficulty", choices=_OUTCOME_DIFFICULTY, help="The difficulty band; unknown if omitted."
    )
    label.add_argument("--reason", metavar="TEXT", help="Why; required for a rejected verdict.")
    label.add_argument(
        "--evidence", dest="evidence_ref", metavar="REF", help="A reference to the evidence."
    )
    label.add_argument(
        "--fix-rounds", dest="fix_rounds", type=int, metavar="N", help="Rework rounds before it."
    )
    label.add_argument("--minutes", type=_minutes_value, metavar="M", help="Minutes of work.")
    label.add_argument(
        "--json", action="store_true", dest="json_output", help="Print the record as JSON."
    )
    correct = outcome_commands.add_parser(
        "correct", help="Amend or retract an earlier label by its label id."
    )
    correct.add_argument("label_id")
    correct.add_argument("--verdict", choices=_OUTCOME_VERDICTS, help="The new verdict.")
    correct.add_argument("--source", choices=_OUTCOME_SOURCES, help="The new source.")
    correct.add_argument(
        "--class", dest="task_class", choices=_OUTCOME_CLASSES, help="The new task class."
    )
    correct.add_argument(
        "--difficulty", choices=_OUTCOME_DIFFICULTY, help="The new difficulty band."
    )
    correct.add_argument("--reason", metavar="TEXT", help="The new reason.")
    correct.add_argument(
        "--evidence", dest="evidence_ref", metavar="REF", help="The new evidence reference."
    )
    correct.add_argument(
        "--fix-rounds", dest="fix_rounds", type=int, metavar="N", help="The new rework rounds."
    )
    correct.add_argument("--minutes", type=_minutes_value, metavar="M", help="The new minutes.")
    correct.add_argument(
        "--retract",
        action="store_true",
        help="Take the label back instead of changing it; no other option may be given.",
    )
    correct.add_argument(
        "--json", action="store_true", dest="json_output", help="Print the record as JSON."
    )
    reverse = outcome_commands.add_parser(
        "reverse", help="Record a rollback, a regression or reopened work for a labelled dispatch."
    )
    reverse.add_argument("dispatch_id")
    reverse.add_argument(
        "--reason",
        choices=_OUTCOME_REVERSAL_REASONS,
        required=True,
        help="Why the work was undone.",
    )
    reverse.add_argument(
        "--json", action="store_true", dest="json_output", help="Print the record as JSON."
    )
    report = outcome_commands.add_parser(
        "report", help="Print audit coverage in total and per task class, harness and model."
    )
    report.add_argument(
        "--since", metavar="YYYY-MM-DD", help="Count runs that finished at or after this time."
    )
    report.add_argument(
        "--json", action="store_true", dest="json_output", help="Print the report as JSON."
    )


def _add_adaptive_commands(subparsers: Any) -> None:
    adaptive = subparsers.add_parser(
        "adaptive",
        help="Judge an evaluation report, read the verdicts, and turn adaptive order on or off.",
    )
    adaptive_commands = adaptive.add_subparsers(dest="adaptive_command", required=True)
    gate = adaptive_commands.add_parser(
        "gate", help="Judge each held-out class of an evaluation report; write nothing by default."
    )
    gate.add_argument(
        "--report",
        type=Path,
        required=True,
        metavar="PATH",
        help="The evaluation report (report.json, protocol v1).",
    )
    gate.add_argument(
        "--audit",
        type=Path,
        metavar="PATH",
        help="The audit document; without it every class is held as unaudited.",
    )
    gate.add_argument(
        "--record", action="store_true", help="Append each decision to the decision store."
    )
    gate.add_argument(
        "--json", action="store_true", dest="json_output", help="Print the decisions as JSON."
    )
    decisions = adaptive_commands.add_parser(
        "decisions", help="Print the current verdict of each class and count the records."
    )
    decisions.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        help="Print the current decision records and the record count as JSON.",
    )
    status = adaptive_commands.add_parser(
        "status",
        help="Show the switch, the opted-in groups and the current verdict of each class.",
    )
    status.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        help="Print the status document as JSON.",
    )
    adaptive_commands.add_parser(
        "enable",
        help="Turn the adaptive switch on. Writes only the switch file.",
    )
    adaptive_commands.add_parser(
        "disable",
        help="Turn the adaptive switch off. Writes only the switch file.",
    )


def _add_doctor_commands(subparsers: Any) -> None:
    doctor = subparsers.add_parser(
        "doctor", help="Check the installation, harness CLIs, profiles, and channel; read-only."
    )
    doctor.add_argument("--json", action="store_true", dest="json_output")
    doctor.add_argument(
        "--harness",
        choices=(
            "agy",
            "cline",
            "codex",
            "claude",
            "dsh",
            "goose",
            "grok",
            "hermes",
            "kimi",
            "mcode",
            "muse",
            "opencode",
            "pi",
            "qwen",
            "zcode",
        ),
    )
    doctor.add_argument("--installation-only", action="store_true")
    doctor.add_argument("--live-auth", action="store_true")
    doctor.add_argument("--discover-models", action="store_true")
    doctor.add_argument("--probe-routes", action="store_true")
    harnesses_parser = subparsers.add_parser(
        "harnesses", help="Show which harness CLIs are installed and usable."
    )
    harnesses_parser.add_argument("--json", action="store_true", dest="json_output")
    harnesses_parser.add_argument(
        "--check-updates",
        action="store_true",
        help=(
            "also look up the newest published version of each installed harness "
            "(network; read-only)"
        ),
    )
    inbox_parser = subparsers.add_parser(
        "inbox", help="List the questions running dispatches are waiting on."
    )
    inbox_parser.add_argument("--json", action="store_true", dest="json_output")
    inbox_parser.add_argument(
        "--watch", action="store_true", help="Stream questions for this session."
    )
    inbox_parser.add_argument(
        "--all-sessions", action="store_true", help="Watch questions from every session."
    )
    answer = subparsers.add_parser("answer", help="Answer a question a running dispatch asked.")
    answer.add_argument("dispatch_id")
    answer.add_argument("ask_id")
    answer.add_argument("choice")
    answer.add_argument("--note")
    answer.add_argument(
        "--by", choices=("operator", "orchestrator"), default="operator", dest="answered_by"
    )
    answer.add_argument("--json", action="store_true", dest="json_output")


def _add_setup_commands(subparsers: Any) -> None:
    setup = subparsers.add_parser(
        "setup",
        help="Install harness CLIs, Pi, the capability inventory, profiles, and MCP registration.",
    )
    setup_commands = setup.add_subparsers(dest="setup_command", required=True)
    setup_harnesses = setup_commands.add_parser(
        "harnesses",
        help="Interactively install missing harness CLIs (checksum-verified installers).",
    )
    setup_harnesses.add_argument("--dry-run", action="store_true")
    setup_harnesses.add_argument("--no-color", action="store_true")
    setup_pi = setup_commands.add_parser(
        "pi", help="Install the pinned Pi and pi-subagents that `pitwall workbench` requires."
    )
    setup_pi.add_argument("--dry-run", action="store_true")
    setup_inventory = setup_commands.add_parser(
        "inventory", help="Write the harness capability inventory."
    )
    setup_inventory.add_argument("--json", action="store_true", dest="json_output")
    setup_routes = setup_commands.add_parser(
        "profiles", help="Interactively create route profiles."
    )
    setup_mcp = setup_commands.add_parser(
        "mcp", help="Register or remove the channel MCP server in harness configs."
    )
    setup_mcp.add_argument("--harness", action="append", dest="harnesses")
    setup_mcp.add_argument("--command", dest="server_command")
    setup_mcp.add_argument("--remove", action="store_true")
    setup_mcp.add_argument("--dry-run", action="store_true")
    setup_mcp.add_argument("--yes", action="store_true")
    setup_routes.add_argument("--no-color", action="store_true")


def _add_routes_commands(subparsers: Any) -> None:
    routes_parser = subparsers.add_parser(
        "profiles", help="List, add, probe, and sync named route profiles from pitwall.toml."
    )
    routes_commands = routes_parser.add_subparsers(dest="routes_command", required=True)
    routes_list = routes_commands.add_parser("list", help="List profiles.")
    routes_list.add_argument("--json", action="store_true", dest="json_output")
    routes_show = routes_commands.add_parser("show", help="Show one profile.")
    routes_show.add_argument("name")
    routes_resolve = routes_commands.add_parser(
        "resolve", help="Resolve a profile spec to the harness, model, and endpoint it would use."
    )
    routes_resolve.add_argument("spec")
    routes_resolve.add_argument("--json", action="store_true", dest="json_output")
    routes_resolve.add_argument(
        "--env-values",
        action="store_true",
        help="Include environment values in --json output. These may include credentials.",
    )
    routes_resolve.add_argument(
        "--explain",
        action="store_true",
        help="Show an offline routing explanation trace without launching providers or writing state.",
    )
    routes_resolve.add_argument(
        "--policy",
        dest="policy_file",
        metavar="FILE",
        help="Evaluate a task policy JSON file with --explain.",
    )
    routes_resolve.add_argument(
        "--snapshot",
        dest="snapshot_file",
        metavar="FILE",
        help="Evaluate a frozen availability snapshot JSON file with --explain.",
    )
    routes_resolve.add_argument(
        "--observe",
        action="store_true",
        help="With --explain, also show what the observation recommender would choose; routing is unchanged.",
    )
    routes_resolve.add_argument(
        "--task-class",
        dest="task_class",
        choices=_OUTCOME_CLASSES,
        help=(
            "With --explain, the task class for the observation and the adaptive decision. "
            "Default PITWALL_AGENTS_TASK_CLASS, else other."
        ),
    )
    routes_probe = routes_commands.add_parser("probe", help="Probe a profile's endpoint.")
    routes_probe.add_argument("name")
    routes_probe.add_argument("--json", action="store_true", dest="json_output")
    routes_probe.add_argument("--timeout", type=_positive_float, default=10.0, metavar="SECONDS")
    routes_discover = routes_commands.add_parser(
        "discover", help="Discover the models an endpoint serves."
    )
    discover_target = routes_discover.add_mutually_exclusive_group(required=True)
    discover_target.add_argument("name", nargs="?")
    discover_target.add_argument("--base-url", dest="base_url")
    routes_discover.add_argument("--api-key-env", dest="api_key_env")
    routes_discover.add_argument("--json", action="store_true", dest="json_output")
    routes_discover.add_argument("--timeout", type=_positive_float, default=10.0, metavar="SECONDS")
    routes_refresh = routes_commands.add_parser(
        "refresh", help="Refresh profiles that came from a Pitwall broker."
    )
    refresh_target = routes_refresh.add_mutually_exclusive_group(required=True)
    refresh_target.add_argument("name", nargs="?")
    refresh_target.add_argument("--all-pitwall", action="store_true", dest="all_pitwall")
    routes_refresh.add_argument("--pitwall-url", dest="pitwall_url")
    routes_refresh.add_argument("--json", action="store_true", dest="json_output")
    routes_add = routes_commands.add_parser("add", help="Add or update a profile.")
    routes_add.add_argument("name")
    routes_add.add_argument("--model", required=False)
    routes_add.add_argument("--from-pitwall", metavar="CAPABILITY", dest="from_pitwall")
    routes_add.add_argument("--auto-serve", metavar="SPEC", dest="auto_serve")
    routes_add.add_argument("--pitwall-url", dest="pitwall_url")
    routes_add.add_argument("--harness")
    routes_add.add_argument("--endpoint")
    routes_add.add_argument("--base-url", dest="base_url")
    routes_add.add_argument("--api-key-env", dest="api_key_env")
    routes_add.add_argument("--api-key", dest="api_key", help=argparse.SUPPRESS)
    routes_add.add_argument("--arg", action="append")
    routes_add.add_argument("--limits", metavar="SPEC")
    routes_add.add_argument("--env", action="append", metavar="KEY=VALUE")
    routes_add.add_argument("--seat", choices=SEATS)
    routes_add.add_argument("--account", metavar="LABEL")
    routes_add.add_argument("--effort")
    routes_add.add_argument("--workspace", choices=WORKSPACES)
    routes_add.add_argument("--task-mode", dest="task_mode", choices=TASK_MODES)
    ms_endpoint = routes_commands.add_parser(
        "add-model-studio-endpoint", help="Add an Alibaba Model Studio endpoint."
    )
    ms_endpoint.add_argument("name")
    ms_endpoint.add_argument(
        "--plan", choices=("token-plan-personal", "token-plan-team", "pay-as-you-go")
    )
    ms_endpoint.add_argument("--api-key-env", dest="api_key_env")
    ms_endpoint.add_argument("--region")
    ms_endpoint.add_argument("--model-studio-workspace", dest="model_studio_workspace")
    ms_endpoint.add_argument("--protocol", choices=("openai", "anthropic"))
    ms_endpoint.add_argument("--tier")
    ms_endpoint.add_argument("--concurrency", type=int)
    ms_endpoint.add_argument("--renews-on", dest="renews_on", metavar="YYYY-MM-DD")
    ms_endpoint.add_argument(
        "--accept-token-plan-automation", action="store_true", dest="accept_token_plan_automation"
    )
    routes_remove = routes_commands.add_parser("remove", help="Remove a profile.")
    routes_remove.add_argument("name")
    routes_sync = routes_commands.add_parser(
        "sync", help="Write profiles into the harnesses configs that need them."
    )
    routes_sync.add_argument("--harness")
    routes_sync.add_argument("--dry-run", action="store_true")
    routes_sync.add_argument("--yes", action="store_true")


def _add_pitwall_and_workflow_commands(subparsers: Any) -> None:
    pitwall = subparsers.add_parser(
        "broker", help="Connect to a Pitwall broker: receiver, subscription, and watch."
    )
    pitwall_commands = pitwall.add_subparsers(dest="pitwall_command", required=True)
    pitwall_receiver = pitwall_commands.add_parser(
        "receiver", help="Run the local receiver for broker notifications."
    )
    pitwall_receiver.add_argument("--host", default="127.0.0.1")
    pitwall_receiver.add_argument("--port", type=int, default=8765)
    pitwall_receiver.add_argument("--install", action="store_true")
    pitwall_receiver.add_argument("--enable", action="store_true")
    pitwall_subscribe = pitwall_commands.add_parser(
        "subscribe", help="Subscribe a receiver URL to broker events."
    )
    pitwall_subscribe.add_argument("--receiver-url", required=True)
    pitwall_watch = pitwall_commands.add_parser(
        "watch", help="Poll the broker and refresh broker-derived profiles."
    )
    pitwall_watch.add_argument("--interval", type=_interval_argument, default=300.0)
    workflow = subparsers.add_parser(
        "workflow", help="Run, list, resume, and cancel dependency-ordered workflows."
    )
    workflow_commands = workflow.add_subparsers(dest="workflow_command", required=True)
    workflow_run = workflow_commands.add_parser("run", help="Run a workflow file.")
    workflow_run.add_argument("path", type=Path)
    workflow_run.add_argument("--host", choices=("claude", "codex", "copilot"), required=True)
    workflow_list = workflow_commands.add_parser("list", help="List workflows.")
    workflow_list.add_argument("--json", action="store_true", dest="json_output")
    workflow_show = workflow_commands.add_parser("show", help="Show one workflow.")
    workflow_show.add_argument("workflow_id")
    workflow_resume = workflow_commands.add_parser("resume", help="Resume a workflow.")
    workflow_resume.add_argument("workflow_id")
    workflow_resume.add_argument("--host", choices=("claude", "codex", "copilot"))
    workflow_cancel = workflow_commands.add_parser("cancel", help="Cancel a workflow.")
    workflow_cancel.add_argument("workflow_id")
    subparsers.add_parser(
        "mcp",
        help="Serve the channel MCP server over stdio (what `pitwall mcp serve channel` runs).",
    )
    issuer = subparsers.add_parser(
        "project-issuer",
        help="Serve project_dispatch over stdio for a trusted host holding an identity socket.",
    )
    issuer.add_argument("--identity-fd", type=int, required=True)


def _project_issuer(identity_fd: int, env: Mapping[str, str]) -> int:
    """Host-started issuer: every identity answer comes over the inherited socket."""
    from .mcp_tools import build_server
    from .project_host import HostIdentityResolver

    if env.get("PITWALL_AGENTS_PROJECT_CONTROL") != "1":
        print("pitwall agents: project control is not enabled for this host", file=sys.stderr)
        return EX_CONFIG
    try:
        resolver = HostIdentityResolver(identity_fd)
    except (OSError, ValueError) as exc:
        print(f"pitwall agents: project identity channel refused: {exc}", file=sys.stderr)
        return EX_CONFIG
    return build_server(env, sys.stdin.buffer, sys.stdout.buffer, project_identity=resolver).serve()


def _add_queue_commands(subparsers: Any) -> None:
    from .queue_cli import add_queue_commands

    add_queue_commands(subparsers)


def build_parser(*, queue_commands: bool = True) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog=_program_name())
    parser.add_argument("--version", action=_VersionAction, nargs=0)
    subparsers = parser.add_subparsers(dest="command", required=True)
    _add_dispatch_commands(subparsers)
    _add_run_commands(subparsers)
    _add_outcome_commands(subparsers)
    _add_adaptive_commands(subparsers)
    _add_worktree_commands(subparsers)
    _add_shell_init_command(subparsers)
    _add_completion_command(subparsers)
    if queue_commands:
        _add_queue_commands(subparsers)
    _add_doctor_commands(subparsers)
    _add_setup_commands(subparsers)
    _add_routes_commands(subparsers)
    _add_pitwall_and_workflow_commands(subparsers)
    return parser


def main(argv: list[str] | None = None) -> int:
    if not supported_python(sys.version_info):
        print(f"pitwall agents requires Python {python_requirement()}", file=sys.stderr)
        return 127
    requested = sys.argv[1:] if argv is None else argv
    entry_clock: PhaseClock | None = None
    if requested[:1] in (["_shim"], ["dispatch"]) or requested[:2] == ["runs", "resume"]:
        from . import timing

        entry_clock = timing.PhaseClock()
        startup_ms = timing.process_age_ms()
        if startup_ms is not None:
            entry_clock.add("cliStartup", startup_ms)
    if requested[:1] == ["migrate"] and not {"-h", "--help"} & set(requested):
        # migrate exists to report the legacy variables, so it must run when they are set.
        from . import migrate

        return migrate.main(requested[1:])
    refusal = legacy_env_refusal(os.environ)
    if refusal is not None:
        print(refusal, file=sys.stderr)
        return 2
    # A non-interactive bash wrapper that waits on a command substitution
    # (``HERE="$(cd ... && pwd -P)"``) before ``exec`` leaves SIGINT ignored in
    # this image, and CPython preserves an inherited SIG_IGN for SIGINT — the
    # supervisor then cannot be interrupted at all. Every invocation owns its
    # SIGINT disposition: take it back whenever it was inherited as ignored.
    try:
        if signal.getsignal(signal.SIGINT) is signal.SIG_IGN:
            signal.signal(signal.SIGINT, signal.default_int_handler)
    except ValueError:
        pass  # not the main thread; this entry point cannot own signals
    # The queue commands are imported only when one is requested: shim and
    # steer-gate invocations must not pay for the queue modules.
    include_queue = requested[:1] in ([], ["-h"], ["--help"], ["queue"], ["completion"])
    args = build_parser(queue_commands=include_queue).parse_args(argv)
    if args.command == "_steer-gate":
        return _steer_gate()
    if args.command == "install":
        if args.preview or args.upgrade is not None or args.rollback is not None:
            from .installation_upgrade import upgrade_cli

            return upgrade_cli(args)
        return _install(args.harnesses, args.plugin_hosts)
    if args.command == "uninstall":
        return _uninstall()
    if args.command == "mcp":
        from . import mcp_server

        return mcp_server.main(os.environ)
    if args.command == "project-issuer":
        return _project_issuer(args.identity_fd, os.environ)
    if args.command in {"dispatch", "_shim"}:
        if args.harness == "route":
            from .profiles_resolve import dispatch_profile

            return dispatch_profile(args.harness_args, clock=entry_clock)
        from .dispatch import dispatch_legacy

        return dispatch_legacy(args.harness, args.harness_args, clock=entry_clock)
    if args.command == "doctor":
        return _doctor(
            args.harness,
            args.installation_only,
            args.live_auth,
            args.discover_models,
            args.probe_routes,
            args.json_output,
        )
    if args.command == "harnesses":
        return _harnesses(args.json_output, args.check_updates)
    if args.command == "inbox":
        return _inbox(args.json_output, args.watch, args.all_sessions)
    if args.command == "answer":
        return _answer(
            args.dispatch_id,
            args.ask_id,
            args.choice,
            args.note,
            args.answered_by,
            args.json_output,
        )
    if args.command == "steer":
        return _steer(args)
    if args.command == "setup":
        if args.setup_command == "profiles":
            from .profiles_setup import run_profiles_setup

            return run_profiles_setup(os.environ, no_color=args.no_color)
        if args.setup_command == "pi":
            return _setup_pi(args.dry_run)
        if args.setup_command == "inventory":
            return _setup_inventory(args.json_output)
        if args.setup_command == "mcp":
            return setup_mcp(
                args.harnesses or [],
                args.server_command,
                args.remove,
                args.dry_run,
                args.yes,
            )
        return _setup_harnesses(args.dry_run, args.no_color)
    if args.command == "profiles":
        if args.routes_command == "list":
            return _routes_list(args.json_output)
        if args.routes_command == "show":
            return _routes_show(args.name)
        if args.routes_command == "resolve":
            return _routes_resolve(
                args.spec,
                args.json_output,
                args.env_values,
                explain_output=args.explain,
                policy_file=args.policy_file,
                snapshot_file=args.snapshot_file,
                observe=args.observe,
                task_class=args.task_class,
            )
        if args.routes_command == "probe":
            return _routes_probe(args.name, args.json_output, args.timeout)
        if args.routes_command == "discover":
            return _routes_discover(args)
        if args.routes_command == "refresh":
            return _routes_refresh(args)
        if args.routes_command == "add":
            return _routes_add(args)
        if args.routes_command == "add-model-studio-endpoint":
            return _routes_add_model_studio_endpoint(args)
        if args.routes_command == "remove":
            return _routes_remove(args.name)
        return _routes_sync(args.harness, args.dry_run, args.yes)
    if args.command == "workflow":
        if args.workflow_command == "run":
            return _workflow_run(args.path, args.host)
        if args.workflow_command == "list":
            return _workflow_list(args.json_output)
        if args.workflow_command == "show":
            return _workflow_show(args.workflow_id)
        if args.workflow_command == "resume":
            return _workflow_resume(args.workflow_id, args.host)
        return _workflow_cancel(args.workflow_id)
    if args.command == "broker":
        if args.pitwall_command == "receiver":
            return _pitwall_receiver(args)
        if args.pitwall_command == "subscribe":
            return _pitwall_subscribe(args.receiver_url)
        return _pitwall_watch(args.interval)
    if args.command == "queue":
        from .queue_cli import handle_queue

        return handle_queue(args, os.environ)
    if args.command == "worktrees":
        if args.worktrees_command == "list":
            return _worktrees_list(args.json_output)
        return _worktrees_prune(args.dry_run, args.force)
    if args.command == "shell-init":
        from . import shell_init

        sys.stdout.write(shell_init.render(args.shell, quiet=args.quiet))
        return 0
    if args.command == "completion":
        from pitwall.cli import GROUPS

        from . import completion

        groups = [name for name, _module, _function in GROUPS]
        sys.stdout.write(completion.render(args.shell, build_parser(), groups=groups))
        return 0
    if args.command == "outcomes":
        return _outcomes(args)
    if args.command == "adaptive":
        return _adaptive(args)
    if args.runs_command == "list":
        return _runs_list(args.json_output)
    if args.runs_command == "path":
        return _runs_path(args.dispatch_id, args.cd)
    if args.runs_command == "usage":
        return _runs_usage(args)
    if args.runs_command == "timing":
        return _runs_timing(args)
    if args.runs_command == "repair-ledger":
        from .ledger_repair import reconcile

        try:
            reconcile(os.environ, find_run(os.environ, args.dispatch_id))
        except OSError, ValueError:
            print(
                "pitwall agents: cannot reconcile ledger, check run ID and storage", file=sys.stderr
            )
            return 1
        return 0
    if args.runs_command == "show":
        return _runs_show(args.dispatch_id, decision=args.decision)
    if args.runs_command == "logs":
        return _runs_logs(args.dispatch_id, args.channel)
    if args.runs_command == "diff":
        return _runs_diff(args.dispatch_id)
    if args.runs_command == "apply":
        return _runs_apply(args.dispatch_id, args.target, args.commits)
    if args.runs_command == "discard":
        return _runs_discard(args.dispatch_id, args.yes)
    if args.runs_command == "resume":
        from .dispatch import resume_legacy

        return resume_legacy(args.dispatch_id, environ=os.environ, clock=entry_clock)
    if args.runs_command == "stop":
        return _runs_stop(args.dispatch_id, args.message, args.grace)
    if args.runs_command == "deliver":
        return _runs_deliver(args.dispatch_id)
    if args.runs_command == "merge":
        return _runs_merge(
            args.dispatch_id,
            args.resume,
            args.queue_id,
            args.json_output,
            args.abort,
            args.verbose,
        )
    if args.runs_command == "land":
        return _runs_land(args.queue_id, args.json_output, args.verbose)
    if args.runs_command == "evidence":
        return _runs_evidence(args.sha)
    return _runs_cleanup(
        args.older_than,
        args.all,
        dry_run=args.dry_run,
        json_output=args.json_output,
        retention_class=args.retention_class,
    )


if __name__ == "__main__":
    raise SystemExit(main())
