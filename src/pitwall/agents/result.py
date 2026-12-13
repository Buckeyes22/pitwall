"""Semantic validation for dispatch result documents."""

from __future__ import annotations

import hashlib
import json
import math
import re
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .failure import KINDS as FAILURE_KINDS


class ResultError(ValueError):
    pass


REQUIRED_FIELDS = {
    "schemaVersion",
    "dispatchId",
    "workflowId",
    "taskId",
    "provider",
    "model",
    "requestedModel",
    "effort",
    "arguments",
    "providerVersion",
    "status",
    "outcome",
    "createdAt",
    "startedAt",
    "finishedAt",
    "wallMs",
    "exitCode",
    "signal",
    "timeout",
    "sentinel",
    "workspace",
    "output",
    "artifacts",
    "integration",
}


def validate_result(value: Any) -> None:
    if not isinstance(value, dict):
        raise ResultError("result must be an object")
    missing = REQUIRED_FIELDS - set(value)
    extra = (
        set(value)
        - REQUIRED_FIELDS
        - {
            "route",
            "caller",
            "usage",
            "usageError",
            "failure",
            "group",
        }
    )
    if missing or extra:
        raise ResultError(f"result field mismatch: missing={sorted(missing)} extra={sorted(extra)}")
    usage = value.get("usage")
    if usage is not None:
        counts = {"inputTokens", "outputTokens"}
        optional_counts = {"cacheReadTokens", "cacheWriteTokens", "reasoningTokens", "totalTokens"}
        if not isinstance(usage, dict) or set(usage) != counts | optional_counts | {
            "costUsd",
            "complete",
            "source",
        }:
            raise ResultError("usage must contain exactly the public token usage fields")
        for field in counts | optional_counts:
            count = usage[field]
            if count is None and field in optional_counts:
                continue
            if type(count) is not int or count < 0:
                raise ResultError(f"usage {field} must be a non-negative integer")
        cost = usage["costUsd"]
        if cost is not None and (
            isinstance(cost, bool)
            or not isinstance(cost, (int, float))
            or not math.isfinite(cost)
            or cost < 0
        ):
            raise ResultError("usage costUsd must be a finite non-negative number or null")
        if not isinstance(usage["complete"], bool) or not isinstance(usage["source"], str):
            raise ResultError("usage complete must be boolean and source must be a string")
    if "usageError" in value and not isinstance(value["usageError"], str):
        raise ResultError("usageError must be a string")
    if "caller" in value:
        caller = value["caller"]
        if (
            not isinstance(caller, dict)
            or not {"session", "source"} <= set(caller)
            or not set(caller) <= {"session", "source", "host", "parentDispatchId"}
            or not all(isinstance(caller[field], str) for field in ("session", "source"))
        ):
            raise ResultError("invalid caller metadata")
        for field in ("host", "parentDispatchId"):
            if caller.get(field) is not None and not isinstance(caller[field], str):
                raise ResultError(f"caller {field} must be a string or null")
    if "failure" in value:
        _validate_failure(value["failure"])
    if "group" in value:
        validate_group(value["group"])
    if value["schemaVersion"] != 1:
        raise ResultError("unsupported result schema version")
    try:
        uuid.UUID(value["dispatchId"])
    except (ValueError, TypeError, AttributeError) as exc:
        raise ResultError("dispatchId must be a UUID") from exc
    if value["status"] not in {"succeeded", "failed", "timed_out", "cancelled", "preflight_failed"}:
        raise ResultError("invalid result status")
    if value["outcome"] not in {"ok", "error", "timeout", "cancelled"}:
        raise ResultError("invalid result outcome")
    for field in ("provider", "model", "requestedModel", "createdAt", "finishedAt"):
        if not isinstance(value[field], str) or not value[field]:
            raise ResultError(f"{field} must be a non-empty string")
    for field in ("workflowId", "taskId", "effort", "providerVersion", "startedAt"):
        if value[field] is not None and not isinstance(value[field], str):
            raise ResultError(f"{field} must be a string or null")
    if not isinstance(value["arguments"], list) or not all(
        isinstance(item, str) for item in value["arguments"]
    ):
        raise ResultError("arguments must be a list of strings")
    if type(value["wallMs"]) is not int or value["wallMs"] < 0:
        raise ResultError("wallMs must be a non-negative integer")
    if type(value["exitCode"]) is not int or not 0 <= value["exitCode"] <= 255:
        raise ResultError("invalid result exit code")
    if value["signal"] is not None and (type(value["signal"]) is not int or value["signal"] <= 0):
        raise ResultError("signal must be a positive integer or null")
    timeout = value["timeout"]
    if not isinstance(timeout, dict) or set(timeout) != {"seconds", "expired"}:
        raise ResultError("invalid timeout metadata")
    if timeout["seconds"] is not None and (
        not isinstance(timeout["seconds"], (int, float))
        or isinstance(timeout["seconds"], bool)
        or timeout["seconds"] < 0
    ):
        raise ResultError("timeout seconds must be a non-negative number or null")
    if not isinstance(timeout["expired"], bool):
        raise ResultError("timeout expired must be boolean")
    if value["sentinel"] != {"emitted": True, "exit": value["exitCode"]}:
        raise ResultError("sentinel metadata must match the result exit code")
    workspace = value["workspace"]
    if (
        not isinstance(workspace, dict)
        or workspace.get("mode") not in {"shared", "isolated"}
        or not isinstance(workspace.get("path"), str)
    ):
        raise ResultError("invalid workspace metadata")
    output = value["output"]
    if not isinstance(output, dict) or set(output) != {"stdout", "stderr"}:
        raise ResultError("invalid output metadata")
    for channel in ("stdout", "stderr"):
        digest = output[channel]
        if (
            not isinstance(digest, dict)
            or type(digest.get("bytes")) is not int
            or digest["bytes"] < 0
            or not isinstance(digest.get("sha256"), str)
            or re.fullmatch(r"[a-f0-9]{64}", digest["sha256"]) is None
        ):
            raise ResultError(f"invalid {channel} digest")
    if not isinstance(value["artifacts"], dict) or not all(
        isinstance(key, str) and isinstance(path, str) for key, path in value["artifacts"].items()
    ):
        raise ResultError("artifacts must map strings to strings")
    integration = value["integration"]
    required_integration = {"status", "appliedAt", "target"}
    allowed_integration = required_integration | {"method", "identity", "conflictedFiles"}
    if (
        not isinstance(integration, dict)
        or not required_integration <= set(integration)
        or not set(integration) <= allowed_integration
        or integration.get("status") not in {"not_applied", "applied", "conflicted", "discarded"}
    ):
        raise ResultError("invalid integration status")
    for field in ("appliedAt", "target", "identity"):
        if (
            field in integration
            and integration[field] is not None
            and not isinstance(integration[field], str)
        ):
            raise ResultError(f"integration {field} must be a string or null")
    if integration.get("method") not in {None, "patch", "cherry-pick", "discard"}:
        raise ResultError("invalid integration method")
    if "conflictedFiles" in integration and (
        not isinstance(integration["conflictedFiles"], list)
        or not all(isinstance(path, str) for path in integration["conflictedFiles"])
    ):
        raise ResultError("integration conflictedFiles must be a list of strings")
    if "route" in value:
        route = value["route"]
        required_route_fields = {"spec", "name", "harness", "model", "endpointHost"}
        allowed_route_fields = required_route_fields | {"effort", "effortSource"}
        if (
            not isinstance(route, dict)
            or not required_route_fields <= set(route)
            or not set(route) <= allowed_route_fields
        ):
            raise ResultError(
                "route must contain spec, name, harness, model, endpointHost and only known fields"
            )
        for field in ("spec", "name", "harness", "model"):
            if not isinstance(route[field], str) or not route[field]:
                raise ResultError(f"route {field} must be a non-empty string")
        if route["endpointHost"] is not None and not isinstance(route["endpointHost"], str):
            raise ResultError("route endpointHost must be a string or null")
        if (
            "effort" in route
            and route["effort"] is not None
            and not isinstance(route["effort"], str)
        ):
            raise ResultError("route effort must be a string or null")
        if "effortSource" in route and route["effortSource"] not in {
            None,
            "route",
            "harness",
            "caller",
        }:
            raise ResultError("route effortSource must be route, harness, caller, or null")


GROUP_KEYS = {"name", "member", "position", "skipped", "attempts"}


def validate_group(group: Any) -> None:
    if not isinstance(group, dict) or set(group) != GROUP_KEYS:
        raise ResultError("group must contain exactly name, member, position, skipped, attempts")
    if not isinstance(group["name"], str) or not isinstance(group["member"], str):
        raise ResultError("group name and member must be strings")
    if type(group["position"]) is not int or group["position"] < 1:
        raise ResultError("group position must be a positive integer")
    skipped = group["skipped"]
    if not isinstance(skipped, list):
        raise ResultError("group skipped must be a list")
    for item in skipped:
        if not isinstance(item, dict) or set(item) != {"route", "reason", "kind", "until"}:
            raise ResultError("group skipped items must contain exactly route, reason, kind, until")
        if not isinstance(item["route"], str):
            raise ResultError("group skipped route must be a string")
        if item["reason"] not in {"resting", "unavailable"}:
            raise ResultError("group skipped reason must be resting or unavailable")
        for field in ("kind", "until"):
            if item[field] is not None and not isinstance(item[field], str):
                raise ResultError(f"group skipped {field} must be a string or null")
    attempts = group["attempts"]
    if not isinstance(attempts, list):
        raise ResultError("group attempts must be a list")
    for item in attempts:
        if not isinstance(item, dict) or set(item) != {
            "route",
            "dispatchId",
            "exitCode",
            "failureKind",
        }:
            raise ResultError(
                "group attempts items must contain exactly route, dispatchId, exitCode, failureKind"
            )
        for field in ("route", "dispatchId"):
            if not isinstance(item[field], str):
                raise ResultError(f"group attempts {field} must be a string")
        if type(item["exitCode"]) is not int:
            raise ResultError("group attempts exitCode must be an integer")
        if item["failureKind"] is not None and not isinstance(item["failureKind"], str):
            raise ResultError("group attempts failureKind must be a string or null")


def _validate_failure(failure: Any) -> None:
    keys = {"kind", "source", "resetsAt", "evidence", "failoverSafe", "rest"}
    if not isinstance(failure, dict) or set(failure) != keys:
        raise ResultError(
            "failure must contain exactly kind, source, resetsAt, evidence, failoverSafe, rest"
        )
    if not isinstance(failure["kind"], str) or failure["kind"] not in FAILURE_KINDS:
        raise ResultError("failure kind is not a known failure class")
    if failure["source"] not in {"output", "rest"}:
        raise ResultError("failure source must be output or rest")
    if failure["resetsAt"] is not None and not isinstance(failure["resetsAt"], str):
        raise ResultError("failure resetsAt must be a string or null")
    if not isinstance(failure["evidence"], str):
        raise ResultError("failure evidence must be a string")
    if type(failure["failoverSafe"]) is not bool:
        raise ResultError("failure failoverSafe must be a boolean")
    rest = failure["rest"]
    if rest is None:
        return
    rest_keys = {"subject", "until", "rung", "untilSource"}
    if not isinstance(rest, dict) or set(rest) != rest_keys:
        raise ResultError(
            "failure rest must be null or contain exactly subject, until, rung, untilSource"
        )
    for field in ("subject", "until", "untilSource"):
        if not isinstance(rest[field], str):
            raise ResultError(f"failure rest {field} must be a string")
    if type(rest["rung"]) is not int:
        raise ResultError("failure rest rung must be an integer")


SHIM_DONE = re.compile(r"SHIM-DONE exit=([0-9]+)")
SHIM_RESULT_PREFIX = "SHIM-RESULT "


def parse_shim_receipt(stdout: str) -> dict[str, Any]:
    """Return the authoritative trailing ``SHIM-RESULT`` receipt from shim stdout.

    A dispatched child controls its own stdout and can print lines that look like a
    receipt. Only the ``SHIM-RESULT`` line immediately before the final ``SHIM-DONE``
    was written by the shim, so this reads the last two lines and nothing else, then
    cross-checks the receipt's exit code against the sentinel's.
    """

    lines = [line.rstrip("\r\n") for line in stdout.splitlines()]
    while lines and not lines[-1]:
        lines.pop()
    if len(lines) < 2:
        raise ResultError("missing trailing receipt/sentinel pair")
    receipt_line, sentinel_line = lines[-2:]
    sentinel = SHIM_DONE.fullmatch(sentinel_line)
    if sentinel is None or not receipt_line.startswith(SHIM_RESULT_PREFIX):
        raise ResultError("last two lines are not SHIM-RESULT then SHIM-DONE")
    try:
        receipt = json.loads(receipt_line[len(SHIM_RESULT_PREFIX) :])
    except json.JSONDecodeError as exc:
        raise ResultError(f"invalid receipt JSON: {exc.msg}") from exc
    if not isinstance(receipt, dict):
        raise ResultError("receipt is not a JSON object")
    if receipt.get("exit") != int(sentinel.group(1)):
        raise ResultError("receipt exit does not match SHIM-DONE")
    return receipt


POLICY_VERSION = 2
EVIDENCE_FILE = "outcome.json"
CHOICES = {
    "response": ("valid", "empty", "incomplete", "provider-error", "unparseable", "none"),
    "identity": ("match", "mismatch", "unknown"),
    "control": ("completed", "paused", "stopped", "cancelled", "timed-out", "uncertain"),
    "persistence": ("appended", "deferred", "failed"),
    "expected": ("answer", "change", "no-change", "transport"),
}


def result_digest(result: Mapping[str, Any]) -> str:
    # Integration can be updated later by workspace landing.
    stable = {k: v for k, v in result.items() if k != "integration"}
    return hashlib.sha256(
        json.dumps(stable, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def validate_evidence(result: Mapping[str, Any], evidence: Any) -> None:
    validate_result(result)
    if (
        not isinstance(evidence, dict)
        or evidence.get("schemaVersion") != 2
        or evidence.get("policyVersion") != POLICY_VERSION
    ):
        raise ResultError("unsupported outcome version, upgrade Pitwall and reconcile this run")
    if set(evidence) != set(CHOICES) | {
        "schemaVersion",
        "policyVersion",
        "dispatchId",
        "resultDigest",
        "answerDigest",
        "reportedModel",
        "childExit",
        "strictIdentity",
    }:
        raise ResultError("invalid outcome fields")
    for field, choices in CHOICES.items():
        if evidence[field] not in choices:
            raise ResultError(f"invalid outcome {field}")
    if result["dispatchId"] != evidence["dispatchId"] or evidence["resultDigest"] != result_digest(
        result
    ):
        raise ResultError("stale or unrelated outcome, reconcile before proceeding")
    if (
        type(evidence["strictIdentity"]) is not bool
        or type(evidence["childExit"]) is not int
        or not 0 <= evidence["childExit"] <= 255
    ):
        raise ResultError("invalid identity policy or child exit")
    model = evidence["reportedModel"]
    if (model is not None and (not isinstance(model, str) or not model.strip())) or (
        not model and evidence["identity"] != "unknown"
    ):
        raise ResultError("missing model observation")
    digest = evidence["answerDigest"]
    if digest is not None and (
        not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest)
    ):
        raise ResultError("invalid selected answer digest")


def read_evidence(path: Path, result: Mapping[str, Any]) -> dict[str, Any] | None:
    """Read a companion next to a strict v1 result without modifying either."""
    validate_result(result)
    try:
        raw = (path / EVIDENCE_FILE).read_bytes()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ResultError("outcome unavailable, reconcile this run") from exc
    try:
        value: dict[str, Any] = json.loads(raw)
    except ValueError as exc:
        raise ResultError("unreadable outcome, reconcile this run") from exc
    validate_evidence(result, value)
    return value


def response_issue(
    response: str, expected: str, has_answer: bool, identity: str, strict_identity: bool
) -> str | None:
    if response in {"provider-error", "incomplete", "unparseable"}:
        return "provider-error"
    if expected == "answer" and (response != "valid" or not has_answer):
        return "missing-answer"
    if strict_identity and identity != "match":
        return "identity-unconfirmed"
    return None


def verdict(
    result: Mapping[str, Any],
    evidence: Mapping[str, Any] | None,
    *,
    answer: bytes | None = None,
    verified: bool | None = None,
    require_check: bool = False,
) -> str:
    """Evaluate attempt evidence. The caller binds later verification to its artifact."""
    validate_result(result)
    if evidence is not None:
        validate_evidence(result, evidence)
        if evidence["control"] != "completed":
            return str(evidence["control"])
    if (
        result["status"] != "succeeded"
        or result["exitCode"]
        or result["signal"] is not None
        or result["timeout"]["expired"]
    ):
        return "failed"
    if evidence is None:
        return "recorded"
    if evidence["childExit"]:
        return "failed"
    expected = evidence["expected"]
    if issue := response_issue(
        evidence["response"],
        expected,
        bool(
            answer
            and answer.strip()
            and hashlib.sha256(answer).hexdigest() == evidence["answerDigest"]
        ),
        evidence["identity"],
        evidence["strictIdentity"],
    ):
        return issue
    if verified is False:
        return "verification-failed"
    if expected == "transport":
        return "recorded"
    if verified is True:
        return "verified"
    if require_check or expected != "answer":
        return "needs-verification"
    return "usable"


def completion(run: Path, code: int) -> dict[str, Any]:
    return {
        "dispatchId": run.name,
        "exitCode": code,
        "outcome": hashlib.sha256((run / EVIDENCE_FILE).read_bytes()).hexdigest(),
    }


def completed(run: Path, code: int, capture: Path | None = None) -> bool:
    """Bind the wrapper flush to this attempt, checking captured framing where available."""
    try:
        if json.loads((run / "completion.json").read_bytes()) != completion(run, code):
            return False
        if capture is not None:
            suffix = f"\nSHIM-DONE exit={code}\n".encode()
            with capture.open("rb") as stream:
                stream.seek(-len(suffix), 2)
                return stream.read() == suffix
        return True
    except OSError, ValueError:
        return False


def _task_record(root: Path, workflow: str, task: str) -> Mapping[str, Any]:
    if Path(workflow).name != workflow or workflow in {".", ".."}:
        raise ValueError("invalid workflow")
    state = root / "workflows" / workflow / "state.json"
    if state.is_file():
        doc = json.loads(state.read_bytes())
        if doc["workflowId"] == workflow:
            return dict(doc["tasks"][task])
    for path in (root / "queues").glob("*/queue.json"):
        if path.parent.name[:12] == workflow:
            queue = json.loads(path.read_bytes())
            return next(t for t in queue["tasks"] if t["id"] == task)
    raise ValueError("missing task")


def inspect_decision(
    run: Path, capture: Path | None = None, *, task: Mapping[str, Any] | None = None
) -> str:
    """Read-only operator view. Never promote a task on its child exit alone."""
    pending = "awaiting-review"
    try:
        result = json.loads((run / "result.json").read_bytes())
        if "schemaVersion" not in result:
            return "recorded" if result.get("status") == "succeeded" else pending
        if result["dispatchId"] != run.name or run.is_symlink():
            return pending
        facts = read_evidence(run, result)
        if facts is None or facts["control"] != "completed" or result["exitCode"]:
            return verdict(result, facts)
        if not completed(run, 0, capture) or facts["persistence"] == "failed":
            return pending
        output = run / "stdout.log"
        if output.is_symlink():
            return pending
        answer = output.read_bytes()
        if not result.get("workflowId"):
            return verdict(result, facts, answer=answer)
        if task is None:
            task = _task_record(run.parent.parent, result["workflowId"], result["taskId"])
        if task["attempts"][-1]["dispatchId"] != run.name:
            return pending
        if task["state"] == "verification_failed":
            return "verification-failed"
        if task["state"] not in {"succeeded", "verified", "merged"}:
            return pending
        proof = task["acceptance"]
        if (
            proof["dispatchId"] != run.name
            or proof["result"] != result_digest(result)
            or proof["policy"] != POLICY_VERSION
            or proof["evidence"]
            != hashlib.sha256(
                json.dumps(
                    facts, sort_keys=True, separators=(",", ":"), ensure_ascii=False
                ).encode()
            ).hexdigest()
        ):
            return pending
        for name, digest in proof["outputs"].items():
            if (
                name not in {"stdout.log", "stderr.log", "changes.patch", "changeset.json"}
                or (run / name).is_symlink()
                or hashlib.sha256((run / name).read_bytes()).hexdigest() != digest
            ):
                return pending
        if (
            "verificationDigest" in proof
            and hashlib.sha256(Path(task["verificationPath"]).read_bytes()).hexdigest()
            != proof["verificationDigest"]
        ):
            return pending
        decision = verdict(
            result, facts, answer=answer, verified=True if proof["decision"] == "verified" else None
        )
        return decision if decision == proof["decision"] else pending
    except OSError, ValueError, KeyError, IndexError, TypeError, AttributeError, StopIteration:
        return pending
