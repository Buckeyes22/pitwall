"""Durable route-group decisions. Wrapper stdout is never selection evidence."""

from __future__ import annotations

import contextlib
import json
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .result import completed, read_evidence, verdict
from .run_store import atomic_create_json, atomic_write_json, state_root


def group_path(env: Mapping[str, str], group_id: str) -> Path:
    return state_root(env) / "groups" / f"{uuid.UUID(group_id)}.json"


def _decision(run: Path, result: Mapping[str, Any], code: int) -> tuple[str, str | None]:
    """Only an intact, completed answer can be selected, even after a zero exit."""
    if result.get("dispatchId") != run.name or result.get("exitCode") != code:
        return "inconsistent-result", None
    evidence = read_evidence(run, result)
    if evidence is None:
        return (
            "preflight-failed" if result["status"] == "preflight_failed" else "missing-evidence"
        ), None
    if not code and not completed(run, code):
        return "missing-completion", None
    if evidence["persistence"] == "failed":
        return "persistence-failed", None
    if evidence["control"] == "completed" and evidence["response"] == "incomplete":
        return "incomplete", None
    answer = (
        (run / "stdout.log").read_bytes()
        if code == 0 and evidence["expected"] == "answer"
        else None
    )
    reason = verdict(result, evidence, answer=answer)
    if reason == "usable":
        if result["output"]["stdout"]["sha256"] != evidence["answerDigest"]:
            return "invalid-artifact", None
        return reason, evidence["answerDigest"]
    return reason, None


class GroupResult:
    """One invocation. Keep the per-attempt v1 group context unchanged."""

    def __init__(self, path: Path, name: str, *, queue: bool = False) -> None:
        self.path = path
        self.skipped: list[dict[str, Any]] = []
        self.attempts: list[dict[str, Any]] = []
        self.document: dict[str, Any] = {
            "schemaVersion": 1,
            "groupId": path.stem,
            "name": name,
            "source": "queue" if queue else "route",
            "skipped": self.skipped,
            "attempts": self.attempts,
            "terminalReason": "running",
            "exitCode": None,
            "selectedDispatchId": None,
            "artifact": None,
        }
        if not atomic_create_json(path, self.document):
            raise FileExistsError("group ID already used")

    def attempt(
        self, run: Path, member: str, position: int, code: int, result: dict[str, Any] | None
    ) -> str:
        reason = {130: "cancelled", 143: "cancelled", 124: "timed-out", 75: "paused"}.get(
            code, "missing-result"
        )
        digest = None
        kind = None
        if result is not None:
            try:
                reason, digest = _decision(run, result, code)
                if self.document["source"] == "route":
                    group = result["group"]
                    if (group["name"], group["member"], group["position"]) != (
                        self.document["name"],
                        member,
                        position,
                    ):
                        raise ValueError("wrong attempt")
                failure = result.get("failure")
                if isinstance(failure, dict) and reason != "inconsistent-result":
                    kind = failure.get("kind")
            except OSError, ValueError, KeyError, TypeError, AttributeError:
                reason, digest = "invalid-result", None
        if digest:
            self.document["selectedDispatchId"] = run.name
            self.document["artifact"] = {
                "path": str((run / "stdout.log").absolute()),
                "sha256": digest,
            }
        self.attempts.append(
            {
                "position": position,
                "route": member,
                "dispatchId": run.name,
                "exitCode": code,
                "resultPath": str((run / "result.json").absolute()),
                "failureKind": kind,
                "decision": reason,
                # Only validated reason codes enter previews. Full private logs stay per attempt.
                "preview": None
                if digest
                else f"{reason} (exit {code}, {kind or 'unclassified'})"[:120],
            }
        )
        return reason

    def finish(self, code: int, reason: str) -> int:
        if reason != "usable":
            self.document.update(selectedDispatchId=None, artifact=None)
        if code == 0 and reason not in ("usable", "recorded", "needs-verification"):
            code = 74
        self.document.update(exitCode=code, terminalReason=reason)
        atomic_write_json(self.path, self.document)
        if reason == "usable" and selected_artifact(self.path) is None:
            return self.finish(74, "invalid-artifact")
        return code


def selected_artifact(group_path: Path) -> Path | None:
    """Recheck the last attempted dispatch, its companion and artifact before use."""
    try:
        group = json.loads(group_path.read_bytes())
        attempt = group["attempts"][-1]
        artifact = group["artifact"]
        selected = group["selectedDispatchId"]
        if not (
            group["schemaVersion"] == 1
            and group["source"] in ("route", "queue")
            and group["groupId"] == group_path.stem
            and (group["source"] != "queue" or selected == group["groupId"])
            and group["terminalReason"] == "usable"
            and group["exitCode"] == 0
            and attempt["dispatchId"] == selected
            and attempt["decision"] == "usable"
            and attempt["exitCode"] == 0
        ):
            return None
        run = Path(attempt["resultPath"]).parent
        if (
            run.name != str(uuid.UUID(selected))
            or run.parent.name != "runs"
            or attempt["resultPath"] != str(run / "result.json")
            or run.is_symlink()
            or artifact["path"] != str(run / "stdout.log")
            or (run / "stdout.log").is_symlink()
        ):
            return None
        result = json.loads((run / "result.json").read_bytes())
        if group["source"] == "route":
            context = result["group"]
            if (context["name"], context["member"], context["position"]) != (
                group["name"],
                attempt["route"],
                attempt["position"],
            ):
                return None
        if _decision(run, result, 0) == ("usable", artifact["sha256"]):
            return run / "stdout.log"
    except OSError, ValueError, TypeError, KeyError, IndexError, AttributeError:
        return None
    return None


def publish_queue_group(
    env: Mapping[str, str], record: Mapping[str, Any], task_state: str
) -> Path | None:
    """Summarize concrete queue attempts without inventing unrecorded skips."""
    route = record.get("route")
    name = route.get("group") if isinstance(route, dict) else None
    rows = record.get("attempts")
    if not isinstance(name, str) or not isinstance(rows, list) or not rows:
        return None
    try:
        if any(str(uuid.UUID(row["dispatchId"])) != row["dispatchId"] for row in rows):
            return None
        path = group_path(env, rows[-1]["dispatchId"])
    except KeyError, ValueError, TypeError, AttributeError:
        return None
    if path.exists():
        return path
    summary = GroupResult(path, name, queue=True)
    reason = "missing-result"
    code = 74
    for index, row in enumerate(rows, 1):
        dispatch_id = row["dispatchId"]
        run = state_root(env) / "runs" / dispatch_id
        result = None
        if isinstance(row.get("resultPath"), str):
            candidate = Path(row["resultPath"])
            if candidate.name == "result.json" and candidate.parent.name == dispatch_id:
                run = candidate.parent
                with contextlib.suppress(OSError, ValueError):
                    result = json.loads(candidate.read_bytes())
        spec = (result or {}).get("route") if isinstance(result, dict) else None
        member = (
            spec["name"] if isinstance(spec, dict) and isinstance(spec.get("name"), str) else ""
        )
        code = row["exitCode"] if type(row.get("exitCode")) is int else 74
        reason = summary.attempt(run, member, index, code, result)
    if any(
        attempt["decision"] not in ("failed", "preflight-failed")
        for attempt in summary.attempts[:-1]
    ):
        reason = "incomplete-history"
    summary.finish(code, reason if task_state in ("succeeded", "verified") else task_state)
    return path
