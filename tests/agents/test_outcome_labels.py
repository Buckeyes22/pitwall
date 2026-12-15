"""Outcome labels bind verdicts to recorded dispatches and never inflate a verified score."""

from __future__ import annotations

import hashlib
import json
import stat
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any

import pytest

from pitwall.agents import outcome_labels, result

ROOT = Path(__file__).resolve().parents[2]
LEDGER = ROOT / "plugins" / "claude" / "skills" / "subagent-model-routing" / "ledger"
AT = "2026-12-14T10:00:00.000Z"
LATER = "2026-12-15T09:00:00.000Z"
PATCH = b"diff --git a/a.txt b/a.txt\n--- a/a.txt\n+++ b/a.txt\n@@ -1 +1 @@\n-old\n+new\n"
#: The ``route`` object a route-group dispatch writes into its result.
ROUTE = {
    "spec": "fast@codex",
    "name": "fast",
    "harness": "codex",
    "model": "gpt-5.4",
    "endpointHost": None,
    "effort": "high",
    "effortSource": "route",
}


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _result_document(
    dispatch_id: str,
    *,
    stdout: bytes,
    status: str,
    exit_code: int,
    provider: str,
    requested_model: str,
    workflow_id: str | None,
    task_id: str | None,
    finished_at: str,
    route: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """The result shape the dispatcher writes (as in tests/agents/test_run_retention.py)."""

    document: dict[str, Any] = {
        "schemaVersion": 1,
        "dispatchId": dispatch_id,
        "workflowId": workflow_id,
        "taskId": task_id,
        "provider": provider,
        "model": "resolved/" + requested_model,
        "requestedModel": requested_model,
        "effort": None,
        "arguments": ["exec"],
        "providerVersion": "1.0.0",
        "status": status,
        "outcome": "ok" if status == "succeeded" else status,
        "createdAt": "2026-12-01T00:00:00.000Z",
        "startedAt": "2026-12-01T00:00:01.000Z",
        "finishedAt": finished_at,
        "wallMs": 1000,
        "exitCode": exit_code,
        "signal": None,
        "timeout": {"seconds": None, "expired": False},
        "sentinel": {"emitted": True, "exit": exit_code},
        "workspace": {"mode": "shared", "path": "/tmp/repo"},
        "output": {
            "stdout": {"bytes": len(stdout), "sha256": _sha256(stdout)},
            "stderr": {"bytes": 0, "sha256": _sha256(b"")},
        },
        "artifacts": {},
        "integration": {"status": "not_applied", "appliedAt": None, "target": None},
    }
    if route is not None:
        document["route"] = route
    return document


def _outcome_document(
    document: dict[str, Any],
    *,
    stdout: bytes,
    response: str,
    identity: str,
    control: str,
    expected: str,
    reported_model: str | None,
) -> dict[str, Any]:
    """The outcome.json shape the dispatcher writes beside a result."""

    return {
        "schemaVersion": 2,
        "policyVersion": result.POLICY_VERSION,
        "dispatchId": document["dispatchId"],
        "resultDigest": result.result_digest(document),
        "answerDigest": _sha256(stdout),
        "reportedModel": reported_model,
        "childExit": 0,
        "strictIdentity": False,
        "response": response,
        "identity": identity,
        "control": control,
        "persistence": "appended",
        "expected": expected,
    }


def _json(document: dict[str, Any]) -> bytes:
    return (json.dumps(document, indent=2, sort_keys=True) + "\n").encode("utf-8")


def _run(
    state_root: Path,
    *,
    stdout: bytes = b"final answer\n",
    patch: bytes | None = None,
    evidence: bool = True,
    status: str = "succeeded",
    exit_code: int = 0,
    control: str = "completed",
    expected: str = "answer",
    identity: str = "match",
    reported_model: str | None = "gpt-5.4",
    provider: str = "codex",
    requested_model: str = "gpt-5.4",
    workflow_id: str | None = None,
    task_id: str | None = None,
    finished_at: str = "2026-12-01T00:00:02.000Z",
    versioned: bool = True,
    route: dict[str, Any] | None = None,
) -> Path:
    """One finished run directory with the files the dispatcher writes."""

    dispatch_id = str(uuid.uuid4())
    run = state_root / "runs" / dispatch_id
    run.mkdir(parents=True)
    document = _result_document(
        dispatch_id,
        stdout=stdout,
        status=status,
        exit_code=exit_code,
        provider=provider,
        requested_model=requested_model,
        workflow_id=workflow_id,
        task_id=task_id,
        finished_at=finished_at,
        route=route,
    )
    if not versioned:
        del document["schemaVersion"]
    (run / "result.json").write_bytes(_json(document))
    if evidence:
        (run / result.EVIDENCE_FILE).write_bytes(
            _json(
                _outcome_document(
                    document,
                    stdout=stdout,
                    response="valid",
                    identity=identity,
                    control=control,
                    expected=expected,
                    reported_model=reported_model,
                )
            )
        )
        (run / "completion.json").write_bytes(_json(result.completion(run, 0)))
    (run / "stdout.log").write_bytes(stdout)
    if patch is not None:
        (run / "changes.patch").write_bytes(patch)
    return run


def _workflow_task(state_root: Path, workflow_id: str, task_id: str, attempts: list[Path]) -> None:
    """Record a workflow task whose attempts are *attempts*, the last one accepted."""

    last = attempts[-1]
    document = json.loads((last / "result.json").read_bytes())
    facts = json.loads((last / result.EVIDENCE_FILE).read_bytes())
    directory = state_root / "workflows" / workflow_id
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "state.json").write_bytes(
        _json(
            {
                "workflowId": workflow_id,
                "tasks": {
                    task_id: {
                        "state": "verified",
                        "attempts": [
                            {"attempt": index, "dispatchId": run.name}
                            for index, run in enumerate(attempts, 1)
                        ],
                        "acceptance": {
                            "dispatchId": last.name,
                            "result": result.result_digest(document),
                            "policy": result.POLICY_VERSION,
                            "evidence": hashlib.sha256(
                                json.dumps(
                                    facts, sort_keys=True, separators=(",", ":"), ensure_ascii=False
                                ).encode()
                            ).hexdigest(),
                            "outputs": {"stdout.log": _sha256((last / "stdout.log").read_bytes())},
                            "decision": "verified",
                        },
                    }
                },
            }
        )
    )


def _queue_task(state_root: Path, queue_id: str, task_id: str, attempts: list[Path]) -> None:
    """Record a queue task; a run's workflowId is the first 12 characters of the queue id."""

    directory = state_root / "queues" / (queue_id + "0123456789abcdef0123456789abcdef")
    directory.mkdir(parents=True)
    (directory / "queue.json").write_bytes(
        _json(
            {
                "schemaVersion": 1,
                "nextId": 2,
                "tasks": [
                    {
                        "id": task_id,
                        "state": "succeeded",
                        "attempts": [{"dispatchId": run.name} for run in attempts],
                    }
                ],
            }
        )
    )


def _env(state_root: Path) -> dict[str, str]:
    return {"PITWALL_AGENTS_STATE_HOME": str(state_root)}


def _label(
    env: dict[str, str],
    run: Path,
    *,
    verdict: str = "accepted",
    source: str = "human",
    task_class: str = "code-repair",
    now: str = AT,
    **fields: Any,
) -> dict[str, Any]:
    return outcome_labels.record_label(
        env,
        run.name,
        verdict=verdict,
        source=source,
        task_class=task_class,
        now=now,
        **fields,
    )


def _entry(env: dict[str, str], run: Path) -> dict[str, Any]:
    outcomes = outcome_labels.current_view(env)["outcomes"]
    return next(item for item in outcomes if item["dispatchId"] == run.name)


def _counts(**expected: int) -> dict[str, Any]:
    """Expected report counts for a bucket; coverage follows from audited and eligible."""

    counts: dict[str, Any] = dict.fromkeys(
        (
            "eligible",
            "audited",
            "unaudited",
            "verified",
            "acceptedUnaudited",
            "rejected",
            "unresolved",
            "reversed",
            "invalid",
        ),
        0,
    )
    counts.update(expected)
    eligible, audited = counts["eligible"], counts["audited"]
    counts["coverage"] = None if eligible == 0 else audited / eligible
    return counts


def _tree_digest(root: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(item for item in root.rglob("*") if item.is_file()):
        digest.update(path.relative_to(root).as_posix().encode("utf-8"))
        digest.update(b"\0")
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def test_transport_only_success_labeled_accepted_is_not_verified(tmp_path: Path) -> None:
    env = _env(tmp_path)
    run = _run(tmp_path, expected="transport", stdout=b"copied 3 files\n")

    assert outcome_labels.bind(env, run.name)["attemptVerdict"] == "recorded"
    _label(env, run, task_class="tool-use")

    entry = _entry(env, run)
    assert entry["attemptVerdict"] == "recorded"
    assert entry["status"] == "accepted-unaudited"
    assert entry["excludedBecause"] == "attempt-verdict:recorded"
    assert outcome_labels.report(env)["verified"] == 0


@pytest.mark.parametrize(("with_evidence", "identity"), [(False, "unknown"), (True, "unknown")])
def test_missing_identity_is_not_verified(
    tmp_path: Path, with_evidence: bool, identity: str
) -> None:
    env = _env(tmp_path)
    run = _run(tmp_path, evidence=with_evidence, identity=identity, reported_model=None)

    record = _label(env, run)

    assert record["subject"]["identity"] == "unknown"
    assert record["subject"]["reportedModel"] is None
    entry = _entry(env, run)
    assert entry["status"] == "accepted-unaudited"
    assert entry["excludedBecause"] == "identity-unknown"
    assert outcome_labels.report(env)["verified"] == 0


def test_mismatched_identity_is_not_verified(tmp_path: Path) -> None:
    env = _env(tmp_path)
    run = _run(tmp_path, identity="mismatch", reported_model="other-model")

    _label(env, run)

    assert _entry(env, run)["excludedBecause"] == "identity-mismatch"
    assert outcome_labels.report(env)["verified"] == 0


@pytest.mark.parametrize("control", ["stopped", "cancelled"])
def test_stopped_or_cancelled_run_is_not_verified(tmp_path: Path, control: str) -> None:
    env = _env(tmp_path)
    run = _run(tmp_path, control=control)

    assert outcome_labels.bind(env, run.name)["attemptVerdict"] == control
    _label(env, run)

    entry = _entry(env, run)
    assert entry["status"] == "accepted-unaudited"
    assert entry["excludedBecause"] == f"attempt-verdict:{control}"
    assert outcome_labels.report(env)["verified"] == 0


@pytest.mark.parametrize(
    ("stdout", "patch", "expected", "verdict"),
    [
        (b"final answer\n", None, "answer", "usable"),
        (b"", PATCH, "change", "needs-verification"),
    ],
)
@pytest.mark.parametrize("source", outcome_labels.INDEPENDENT)
def test_independent_acceptance_of_intact_deliverable_is_verified(
    tmp_path: Path, stdout: bytes, patch: bytes | None, expected: str, verdict: str, source: str
) -> None:
    env = _env(tmp_path)
    run = _run(tmp_path, stdout=stdout, patch=patch, expected=expected)

    _label(env, run, source=source)

    entry = _entry(env, run)
    assert entry["attemptVerdict"] == verdict
    assert entry["status"] == "verified"
    assert "excludedBecause" not in entry
    counts = outcome_labels.report(env)
    assert (counts["audited"], counts["unaudited"], counts["verified"]) == (1, 0, 1)
    assert counts["coverage"] == 1.0


def test_self_report_acceptance_is_accepted_unaudited(tmp_path: Path) -> None:
    env = _env(tmp_path)
    run = _run(tmp_path)

    _label(env, run, source="self-report")

    entry = _entry(env, run)
    assert entry["status"] == "accepted-unaudited"
    assert entry["excludedBecause"] == "self-report"
    counts = outcome_labels.report(env)
    assert (counts["audited"], counts["unaudited"], counts["coverage"]) == (0, 1, 0.0)
    assert (counts["verified"], counts["acceptedUnaudited"]) == (0, 1)


def test_label_without_bound_artifact_is_not_verified(tmp_path: Path) -> None:
    env = _env(tmp_path)
    run = _run(tmp_path, stdout=b"", expected="no-change")

    assert outcome_labels.bind(env, run.name)["artifact"] == {"kind": "none"}
    _label(env, run)

    entry = _entry(env, run)
    assert entry["status"] == "accepted-unaudited"
    assert entry["excludedBecause"] == "no-bound-artifact"


@pytest.mark.parametrize(
    ("stdout", "patch", "expected", "name"),
    [
        (b"final answer\n", None, "answer", "stdout.log"),
        (b"", PATCH, "change", "changes.patch"),
    ],
)
def test_modified_artifact_after_labelling_is_invalid(
    tmp_path: Path, stdout: bytes, patch: bytes | None, expected: str, name: str
) -> None:
    env = _env(tmp_path)
    run = _run(tmp_path, stdout=stdout, patch=patch, expected=expected)
    _label(env, run)
    assert _entry(env, run)["status"] == "verified"

    (run / name).write_bytes((run / name).read_bytes() + b"edited after the label\n")

    entry = _entry(env, run)
    assert entry["status"] == "invalid"
    assert entry["excludedBecause"] == "artifact-modified"
    counts = outcome_labels.report(env)
    assert (counts["verified"], counts["invalid"], counts["audited"]) == (0, 1, 1)


def test_deleted_artifact_is_invalid(tmp_path: Path) -> None:
    env = _env(tmp_path)
    run = _run(tmp_path)
    _label(env, run)

    (run / "stdout.log").unlink()

    entry = _entry(env, run)
    assert entry["status"] == "invalid"
    assert entry["excludedBecause"] == "artifact-missing"
    assert outcome_labels.report(env)["invalid"] == 1


@pytest.mark.parametrize(
    ("damage", "because"),
    [
        ("result", "result-changed"),
        ("run", "run-missing"),
    ],
)
def test_changed_result_or_missing_run_is_invalid(
    tmp_path: Path, damage: str, because: str
) -> None:
    env = _env(tmp_path)
    run = _run(tmp_path)
    _label(env, run)

    if damage == "result":
        document = json.loads((run / "result.json").read_bytes())
        document["wallMs"] += 1
        (run / "result.json").write_bytes(_json(document))
    else:
        for path in run.iterdir():
            path.unlink()
        run.rmdir()

    entry = _entry(env, run)
    assert entry["status"] == "invalid"
    assert entry["excludedBecause"] == because


def test_stale_outcome_leaves_identity_unknown(tmp_path: Path) -> None:
    env = _env(tmp_path)
    run = _run(tmp_path)
    facts = json.loads((run / result.EVIDENCE_FILE).read_bytes())
    facts["resultDigest"] = "0" * 64
    (run / result.EVIDENCE_FILE).write_bytes(_json(facts))

    record = _label(env, run)

    assert record["subject"]["identity"] == "unknown"
    assert record["subject"]["attemptVerdict"] == "awaiting-review"
    assert _entry(env, run)["status"] == "accepted-unaudited"


def test_repeated_resume_counts_once(tmp_path: Path) -> None:
    env = _env(tmp_path)
    run = _run(tmp_path)

    _label(env, run, source="self-report", now=AT)
    second = _label(env, run, source="machine-check", now=LATER)

    view = outcome_labels.current_view(env)
    assert [entry["labelId"] for entry in view["labels"]] == [second["labelId"]]
    assert view["outcomes"] == view["labels"]
    counts = outcome_labels.report(env)
    assert (counts["eligible"], counts["audited"], counts["verified"]) == (1, 1, 1)


def test_later_attempt_supersedes_earlier_attempt(tmp_path: Path) -> None:
    """The first attempt was final and verified when it was labelled; a fix round followed."""

    env = _env(tmp_path)
    workflow_id, task_id = "wf-" + uuid.uuid4().hex[:8], "t1"
    first = _run(tmp_path, workflow_id=workflow_id, task_id=task_id)
    _workflow_task(tmp_path, workflow_id, task_id, [first])
    assert outcome_labels.bind(env, first.name)["attempt"] == 1
    _label(env, first)
    assert _entry(env, first)["status"] == "verified"

    second = _run(tmp_path, workflow_id=workflow_id, task_id=task_id)
    _workflow_task(tmp_path, workflow_id, task_id, [first, second])
    assert outcome_labels.bind(env, second.name)["attempt"] == 2
    _label(env, second)

    view = outcome_labels.current_view(env)
    by_dispatch = {entry["dispatchId"]: entry for entry in view["labels"]}
    assert set(by_dispatch) == {first.name, second.name}
    assert by_dispatch[first.name]["status"] == "verified"  # true of the attempt on its own
    assert by_dispatch[first.name]["supersededBy"] == second.name
    assert "supersededBy" not in by_dispatch[second.name]
    assert [entry["dispatchId"] for entry in view["outcomes"]] == [second.name]
    assert view["outcomes"][0]["status"] == "verified"
    counts = outcome_labels.report(env)
    assert (counts["eligible"], counts["audited"]) == (2, 2)
    assert (counts["verified"], counts["acceptedUnaudited"]) == (1, 0)


def test_unlabelled_later_attempt_leaves_the_task_counted_by_its_only_label(tmp_path: Path) -> None:
    env = _env(tmp_path)
    workflow_id, task_id = "wf-" + uuid.uuid4().hex[:8], "t1"
    first = _run(tmp_path, workflow_id=workflow_id, task_id=task_id)
    _workflow_task(tmp_path, workflow_id, task_id, [first])
    _label(env, first)
    second = _run(tmp_path, workflow_id=workflow_id, task_id=task_id)
    _workflow_task(tmp_path, workflow_id, task_id, [first, second])

    view = outcome_labels.current_view(env)

    assert [entry["dispatchId"] for entry in view["outcomes"]] == [first.name]
    counts = outcome_labels.report(env)
    assert (counts["eligible"], counts["audited"], counts["unaudited"]) == (2, 1, 1)
    assert counts["verified"] == 1


def test_queue_task_attempt_position_comes_from_the_queue(tmp_path: Path) -> None:
    env = _env(tmp_path)
    queue_id = uuid.uuid4().hex[:12]
    first = _run(tmp_path, workflow_id=queue_id, task_id="task-1")
    second = _run(tmp_path, workflow_id=queue_id, task_id="task-1")
    untracked = _run(tmp_path, workflow_id=queue_id, task_id="task-2")
    _queue_task(tmp_path, queue_id, "task-1", [first, second])

    assert outcome_labels.bind(env, first.name)["attempt"] == 1
    assert outcome_labels.bind(env, second.name)["attempt"] == 2
    assert outcome_labels.bind(env, untracked.name)["attempt"] is None


def test_reversal_after_acceptance_is_reversed_and_keeps_history(tmp_path: Path) -> None:
    env = _env(tmp_path)
    run = _run(tmp_path)
    label = _label(env, run)
    path = outcome_labels.labels_path(env)
    assert outcome_labels.report(env)["verified"] == 1
    before = path.read_bytes()

    reversal = outcome_labels.record_reversal(env, run.name, reason="rollback", now=LATER)

    after = path.read_bytes()
    assert after.startswith(before)
    assert len(after) > len(before)
    assert reversal["labelId"] == label["labelId"]
    records, invalid = outcome_labels.read_records(env)
    assert invalid == 0
    assert records[0] == label
    entry = _entry(env, run)
    assert entry["status"] == "reversed"
    assert entry["excludedBecause"] == "reversal:rollback"
    assert entry["reversal"] == {"reason": "rollback", "recordedAt": LATER}
    counts = outcome_labels.report(env)
    assert (counts["verified"], counts["reversed"], counts["audited"]) == (0, 1, 1)


def test_reversal_wins_over_a_broken_binding(tmp_path: Path) -> None:
    env = _env(tmp_path)
    run = _run(tmp_path)
    _label(env, run)
    outcome_labels.record_reversal(env, run.name, reason="regression", now=LATER)

    (run / "stdout.log").unlink()

    assert _entry(env, run)["status"] == "reversed"


def test_label_after_reversal_is_effective_and_not_reversed(tmp_path: Path) -> None:
    env = _env(tmp_path)
    run = _run(tmp_path)
    _label(env, run, now=AT)
    outcome_labels.record_reversal(env, run.name, reason="reopened", now=LATER)
    relabelled = _label(env, run, now="2026-12-16T09:00:00.000Z")

    entry = _entry(env, run)
    assert entry["labelId"] == relabelled["labelId"]
    assert entry["status"] == "verified"
    assert "reversal" not in entry
    counts = outcome_labels.report(env)
    assert (counts["verified"], counts["reversed"]) == (1, 0)


def test_correction_changes_verdict_and_retraction_removes_the_label(tmp_path: Path) -> None:
    env = _env(tmp_path)
    run = _run(tmp_path)
    label = _label(env, run)

    correction = outcome_labels.record_correction(
        env, label["labelId"], verdict="rejected", reason="tests still fail", now=LATER
    )

    assert correction == {
        "schemaVersion": 1,
        "kind": "correction",
        "labelId": label["labelId"],
        "recordedAt": LATER,
        "retract": False,
        "verdict": "rejected",
        "reason": "tests still fail",
    }
    entry = _entry(env, run)
    assert (entry["verdict"], entry["status"], entry["reason"]) == (
        "rejected",
        "rejected",
        "tests still fail",
    )
    assert (entry["source"], entry["labelId"]) == ("human", label["labelId"])
    assert outcome_labels.report(env)["rejected"] == 1

    outcome_labels.record_correction(env, label["labelId"], retract=True, now=LATER)

    assert outcome_labels.current_view(env) == {"labels": [], "outcomes": []}
    counts = outcome_labels.report(env)
    assert (counts["audited"], counts["unaudited"], counts["rejected"]) == (0, 1, 0)
    with pytest.raises(outcome_labels.OutcomeError, match="unknown label"):
        outcome_labels.record_correction(env, label["labelId"], verdict="accepted")


def test_retraction_restores_the_previous_label(tmp_path: Path) -> None:
    env = _env(tmp_path)
    run = _run(tmp_path)
    first = _label(env, run, verdict="rejected", reason="wrong file", now=AT)
    second = _label(env, run, now=LATER)

    outcome_labels.record_correction(env, second["labelId"], retract=True, now=LATER)

    entry = _entry(env, run)
    assert entry["labelId"] == first["labelId"]
    assert entry["status"] == "rejected"


def test_correction_refuses_unknown_label_and_fields(tmp_path: Path) -> None:
    env = _env(tmp_path)
    run = _run(tmp_path)
    label = _label(env, run)
    before = outcome_labels.labels_path(env).read_bytes()

    for call in (
        lambda: outcome_labels.record_correction(env, str(uuid.uuid4()), verdict="rejected"),
        lambda: outcome_labels.record_correction(env, label["labelId"]),
        lambda: outcome_labels.record_correction(
            env, label["labelId"], retract=True, verdict="rejected"
        ),
        lambda: outcome_labels.record_correction(env, label["labelId"], retract="yes"),
        lambda: outcome_labels.record_correction(env, label["labelId"], dispatch="other"),
        lambda: outcome_labels.record_correction(env, label["labelId"], verdict="rejected"),
        lambda: outcome_labels.record_correction(
            env, label["labelId"], evidence_ref="https://u:p@h"
        ),
    ):
        with pytest.raises(outcome_labels.OutcomeError):
            call()
    assert outcome_labels.labels_path(env).read_bytes() == before

    amended = outcome_labels.record_correction(
        env, label["labelId"], task_class="extraction", difficulty="high", minutes=20.5, now=AT
    )

    assert amended == {
        "schemaVersion": 1,
        "kind": "correction",
        "labelId": label["labelId"],
        "recordedAt": AT,
        "retract": False,
        "taskClass": "extraction",
        "difficulty": "high",
        "minutes": 20.5,
    }
    entry = _entry(env, run)
    assert (entry["taskClass"], entry["difficulty"], entry["minutes"]) == (
        "extraction",
        "high",
        20.5,
    )
    assert entry["verdict"] == "accepted"


def test_correction_keeps_the_rejection_reason_of_the_label(tmp_path: Path) -> None:
    env = _env(tmp_path)
    run = _run(tmp_path)
    label = _label(env, run, reason="minor nits")

    outcome_labels.record_correction(env, label["labelId"], verdict="rejected", now=LATER)

    assert _entry(env, run)["reason"] == "minor nits"


def test_a_repeated_correction_is_refused_and_the_original_value_is_accepted(
    tmp_path: Path,
) -> None:
    env = _env(tmp_path)
    run = _run(tmp_path)
    label = _label(env, run)  # difficulty defaults to "unknown"

    outcome_labels.record_correction(env, label["labelId"], difficulty="high", now=LATER)
    assert _entry(env, run)["difficulty"] == "high"

    before = outcome_labels.labels_path(env).read_bytes()
    with pytest.raises(
        outcome_labels.OutcomeError, match="a correction must change at least one label field"
    ):
        outcome_labels.record_correction(env, label["labelId"], difficulty="high", now=LATER)
    assert outcome_labels.labels_path(env).read_bytes() == before

    # Correcting back to the original value must be accepted.
    outcome_labels.record_correction(env, label["labelId"], difficulty="unknown", now=LATER)
    assert outcome_labels.current_view(env)["outcomes"][0]["difficulty"] == "unknown"


def test_a_correction_that_changes_one_of_two_named_fields_is_accepted(
    tmp_path: Path,
) -> None:
    env = _env(tmp_path)
    run = _run(tmp_path)
    label = _label(env, run, difficulty="medium", fix_rounds=1)

    correction = outcome_labels.record_correction(
        env, label["labelId"], difficulty="medium", fix_rounds=2, now=LATER
    )
    assert correction["difficulty"] == "medium"
    assert correction["fixRounds"] == 2
    entry = outcome_labels.current_view(env)["outcomes"][0]
    assert (entry["difficulty"], entry["fixRounds"]) == ("medium", 2)

    # Repeating the same two-field correction is refused.
    before = outcome_labels.labels_path(env).read_bytes()
    with pytest.raises(
        outcome_labels.OutcomeError, match="a correction must change at least one label field"
    ):
        outcome_labels.record_correction(
            env, label["labelId"], difficulty="medium", fix_rounds=2, now=LATER
        )
    assert outcome_labels.labels_path(env).read_bytes() == before


def test_reversal_requires_a_label_and_a_known_reason(tmp_path: Path) -> None:
    env = _env(tmp_path)
    run = _run(tmp_path)
    label = _label(env, run)
    before = outcome_labels.labels_path(env).read_bytes()

    with pytest.raises(outcome_labels.OutcomeError, match="no label to reverse"):
        outcome_labels.record_reversal(env, str(uuid.uuid4()), reason="rollback")
    with pytest.raises(outcome_labels.OutcomeError, match="reason must be one of"):
        outcome_labels.record_reversal(env, run.name, reason="changed-my-mind")
    assert outcome_labels.labels_path(env).read_bytes() == before

    by_prefix = outcome_labels.record_reversal(env, run.name[:8], reason="rollback", now=LATER)

    assert by_prefix == {
        "schemaVersion": 1,
        "kind": "reversal",
        "labelId": label["labelId"],
        "dispatchId": run.name,
        "reason": "rollback",
        "recordedAt": LATER,
    }


def test_reversal_refuses_an_ambiguous_prefix(tmp_path: Path) -> None:
    env = _env(tmp_path)
    label = _label(env, _run(tmp_path))
    path = outcome_labels.labels_path(env)
    lines = []
    for suffix in ("aaaa", "bbbb"):
        twin = json.loads(json.dumps(label))
        twin["labelId"] = str(uuid.uuid4())
        twin["subject"]["dispatchId"] = "shared-prefix-" + suffix
        lines.append(json.dumps(twin))
    path.write_text("\n".join([*lines, ""]), encoding="utf-8")

    with pytest.raises(outcome_labels.OutcomeError, match="ambiguous"):
        outcome_labels.record_reversal(env, "shared-prefix", reason="rollback")


def test_reversal_is_recorded_after_the_run_is_gone(tmp_path: Path) -> None:
    env = _env(tmp_path)
    run = _run(tmp_path)
    _label(env, run)
    for path in run.iterdir():
        path.unlink()
    run.rmdir()

    outcome_labels.record_reversal(env, run.name, reason="rollback", now=LATER)

    entry = outcome_labels.current_view(env)["outcomes"][0]
    assert entry["status"] == "reversed"


def test_malformed_and_foreign_version_lines_count_as_invalid(tmp_path: Path) -> None:
    env = _env(tmp_path)
    run = _run(tmp_path)
    label = _label(env, run)
    path = outcome_labels.labels_path(env)
    foreign = {**label, "schemaVersion": 2}
    incomplete = {key: value for key, value in label.items() if key != "source"}
    with path.open("ab") as handle:
        for line in (
            json.dumps(foreign),
            json.dumps(incomplete),
            "{not json",
            "[]",
            "",
            '{"schemaVersion":1,"kind":"label","reason":"\udcff"}',
        ):
            handle.write(line.encode("utf-8", "surrogateescape") + b"\n")

    records, invalid = outcome_labels.read_records(env)

    assert invalid == 5
    assert [record["labelId"] for record in records] == [label["labelId"]]
    counts = outcome_labels.report(env)
    assert (counts["invalidLines"], counts["audited"], counts["verified"]) == (5, 1, 1)


def test_dangling_corrections_and_reversals_are_ignored(tmp_path: Path) -> None:
    env = _env(tmp_path)
    run = _run(tmp_path)
    label = _label(env, run)
    orphan = str(uuid.uuid4())
    with outcome_labels.labels_path(env).open("a", encoding="utf-8") as handle:
        handle.write(
            json.dumps(
                {
                    "schemaVersion": 1,
                    "kind": "correction",
                    "labelId": orphan,
                    "recordedAt": LATER,
                    "retract": False,
                    "verdict": "rejected",
                    "reason": "typo",
                }
            )
            + "\n"
        )
        handle.write(
            json.dumps(
                {
                    "schemaVersion": 1,
                    "kind": "reversal",
                    "labelId": orphan,
                    "dispatchId": run.name,
                    "reason": "rollback",
                    "recordedAt": LATER,
                }
            )
            + "\n"
        )

    records, invalid = outcome_labels.read_records(env)

    assert invalid == 0
    assert len(records) == 3
    entry = _entry(env, run)
    assert (entry["labelId"], entry["status"]) == (label["labelId"], "verified")


def test_rejected_label_without_reason_is_refused(tmp_path: Path) -> None:
    env = _env(tmp_path)
    run = _run(tmp_path)

    for reason in (None, "", "   "):
        with pytest.raises(outcome_labels.OutcomeError, match="rejected label requires a reason"):
            _label(env, run, verdict="rejected", reason=reason)
    assert not outcome_labels.labels_path(env).exists()


@pytest.mark.parametrize(
    "reference",
    [
        "https://user:pass@example.com/review/1",
        "ssh://git:token@host/review.git",
        "https://user:p@ss@host",
    ],
)
def test_credential_like_evidence_ref_is_refused(tmp_path: Path, reference: str) -> None:
    env = _env(tmp_path)
    run = _run(tmp_path)

    with pytest.raises(outcome_labels.OutcomeError, match="credentials"):
        _label(env, run, evidence_ref=reference)
    assert not outcome_labels.labels_path(env).exists()


@pytest.mark.parametrize(
    "reference", ["https://example.com/review/1", "reviews/42.md", "user@host"]
)
def test_clean_evidence_ref_is_kept(tmp_path: Path, reference: str) -> None:
    env = _env(tmp_path)

    label = _label(env, _run(tmp_path), evidence_ref=reference)

    assert label["evidenceRef"] == reference


@pytest.mark.parametrize(
    ("fields", "message"),
    [
        ({"verdict": "maybe"}, "verdict must be one of"),
        ({"source": "vibe"}, "source must be one of"),
        ({"task_class": "bug-fix"}, "task_class must be one of"),
        ({"difficulty": "trivial"}, "difficulty must be one of"),
        ({"reason": "x" * 201}, "single line of at most 200"),
        ({"reason": "two\nlines"}, "single line of at most 200"),
        ({"evidence_ref": "x" * 201}, "single line of at most 200"),
        ({"fix_rounds": -1}, "fix_rounds must be a non-negative integer"),
        ({"fix_rounds": True}, "fix_rounds must be a non-negative integer"),
        ({"fix_rounds": 1.0}, "fix_rounds must be a non-negative integer"),
        ({"minutes": -5}, "minutes must be a finite"),
        ({"minutes": float("nan")}, "minutes must be a finite"),
        ({"minutes": True}, "minutes must be a finite"),
        ({"now": "yesterday"}, "now must be an ISO-8601 time"),
    ],
)
def test_label_field_validation(tmp_path: Path, fields: dict[str, Any], message: str) -> None:
    env = _env(tmp_path)
    run = _run(tmp_path)

    with pytest.raises(outcome_labels.OutcomeError, match=message):
        _label(env, run, **fields)
    assert not outcome_labels.labels_path(env).exists()


def test_label_fields_are_normalized(tmp_path: Path) -> None:
    env = _env(tmp_path)

    label = _label(
        env,
        _run(tmp_path),
        verdict="unresolved",
        reason="  reviewer unavailable  ",
        evidence_ref=" ",
        fix_rounds=2,
        minutes=12.5,
        difficulty="high",
    )

    assert (label["reason"], label["evidenceRef"]) == ("reviewer unavailable", None)
    assert (label["fixRounds"], label["minutes"], label["difficulty"]) == (2, 12.5, "high")
    assert label["schemaVersion"] == 1
    assert label["kind"] == "label"
    assert label["recordedAt"] == AT
    assert uuid.UUID(label["labelId"]).version == 4
    lines = outcome_labels.labels_path(env).read_text(encoding="utf-8").splitlines()
    assert lines == [json.dumps(label, separators=(",", ":"), sort_keys=True)]


def test_rejected_and_unresolved_labels_carry_their_status(tmp_path: Path) -> None:
    env = _env(tmp_path)
    rejected = _run(tmp_path)
    unresolved = _run(tmp_path)
    _label(env, rejected, verdict="rejected", reason="wrong file edited")
    _label(env, unresolved, verdict="unresolved")

    view = outcome_labels.current_view(env)
    statuses = {
        entry["dispatchId"]: (entry["status"], entry["excludedBecause"])
        for entry in view["outcomes"]
    }
    assert statuses == {
        rejected.name: ("rejected", "rejected"),
        unresolved.name: ("unresolved", "unresolved"),
    }
    counts = outcome_labels.report(env)
    assert (counts["audited"], counts["rejected"], counts["unresolved"]) == (2, 1, 1)


def test_report_coverage_and_group_counts_on_a_mixed_fixture(tmp_path: Path) -> None:
    env = _env(tmp_path)
    verified = _run(tmp_path)
    self_reported = _run(tmp_path)
    rejected = _run(tmp_path)
    unresolved = _run(tmp_path, provider="claude", requested_model="opus")
    transport = _run(
        tmp_path,
        expected="transport",
        stdout=b"copied\n",
        provider="claude",
        requested_model="opus",
    )
    _run(tmp_path, provider="claude", requested_model="opus")  # never labelled
    _run(tmp_path, versioned=False)  # a legacy result is not eligible
    (tmp_path / "runs" / str(uuid.uuid4())).mkdir()  # an unfinished run is not eligible
    _label(env, verified, task_class="code-repair")
    _label(env, self_reported, task_class="code-repair", source="self-report")
    _label(env, rejected, task_class="extraction", verdict="rejected", reason="wrong output")
    _label(env, unresolved, task_class="ambiguous", verdict="unresolved")
    _label(env, transport, task_class="code-repair", source="machine-check")

    counts = outcome_labels.report(env)

    assert counts == {
        "since": None,
        **_counts(
            eligible=6,
            audited=4,
            unaudited=2,
            verified=1,
            acceptedUnaudited=2,
            rejected=1,
            unresolved=1,
        ),
        "invalidLines": 0,
        "groups": [
            {
                "taskClass": "ambiguous",
                "harness": "claude",
                "model": "opus",
                **_counts(eligible=1, audited=1, unresolved=1),
            },
            {
                "taskClass": "code-repair",
                "harness": "claude",
                "model": "opus",
                **_counts(eligible=1, audited=1, acceptedUnaudited=1),
            },
            {
                "taskClass": "code-repair",
                "harness": "codex",
                "model": "gpt-5.4",
                **_counts(eligible=2, audited=1, unaudited=1, verified=1, acceptedUnaudited=1),
            },
            {
                "taskClass": "extraction",
                "harness": "codex",
                "model": "gpt-5.4",
                **_counts(eligible=1, audited=1, rejected=1),
            },
            {
                "taskClass": "unlabeled",
                "harness": "claude",
                "model": "opus",
                **_counts(eligible=1, audited=0, unaudited=1),
            },
        ],
    }


def test_report_since_filters_runs_and_refuses_a_bad_time(tmp_path: Path) -> None:
    env = _env(tmp_path)
    _run(tmp_path)
    late = _run(tmp_path, finished_at=LATER)
    _label(env, late)

    assert outcome_labels.report(env, since=LATER) == {
        "since": LATER,
        **_counts(eligible=1, audited=1, verified=1),
        "invalidLines": 0,
        "groups": [
            {
                "taskClass": "code-repair",
                "harness": "codex",
                "model": "gpt-5.4",
                **_counts(eligible=1, audited=1, verified=1),
            }
        ],
    }
    assert outcome_labels.report(env, since="2026-12-01T00:00:02Z")["eligible"] == 2
    with pytest.raises(outcome_labels.OutcomeError, match="since must be an ISO-8601 time"):
        outcome_labels.report(env, since="last week")


def test_bind_refuses_missing_unfinished_and_legacy_runs(tmp_path: Path) -> None:
    env = _env(tmp_path)
    unfinished = tmp_path / "runs" / str(uuid.uuid4())
    unfinished.mkdir(parents=True)
    legacy = _run(tmp_path, versioned=False)
    unreadable = tmp_path / "runs" / str(uuid.uuid4())
    unreadable.mkdir(parents=True)
    (unreadable / "result.json").write_bytes(b"{")
    malformed = _run(tmp_path)
    document = json.loads((malformed / "result.json").read_bytes())
    del document["status"]
    (malformed / "result.json").write_bytes(_json(document))

    for dispatch_id, message in (
        (str(uuid.uuid4()), "not found"),
        (unfinished.name, "no recorded result"),
        (legacy.name, "schema-versioned"),
        (unreadable.name, "unreadable"),
        (malformed.name, "is invalid"),
        ("", "non-empty string"),
    ):
        with pytest.raises(outcome_labels.OutcomeError, match=message):
            outcome_labels.bind(env, dispatch_id)
    assert outcome_labels.report(env)["eligible"] == 0


def test_label_refuses_an_ambiguous_run_prefix(tmp_path: Path) -> None:
    env = _env(tmp_path)
    prefix = "3f2a9c4e-1b7d-4e5a-9c8a-"
    ids = [prefix + suffix for suffix in ("000000000000", "111111111111")]
    for dispatch_id in ids:
        (tmp_path / "runs" / dispatch_id).mkdir(parents=True)

    # find_run's own message names the runs the prefix matches, so the fix shows.
    with pytest.raises(outcome_labels.OutcomeError, match="ambiguous") as raised:
        outcome_labels.record_label(
            env, prefix, verdict="accepted", source="human", task_class="code-repair"
        )

    assert all(dispatch_id in str(raised.value) for dispatch_id in ids)
    assert isinstance(raised.value.__cause__, FileNotFoundError)


def test_bind_records_subject_facts(tmp_path: Path) -> None:
    env = _env(tmp_path)
    answer = _run(tmp_path)
    document = json.loads((answer / "result.json").read_bytes())
    workflow_id, task_id = "wf-" + uuid.uuid4().hex[:8], "t1"
    first = _run(tmp_path, workflow_id=workflow_id, task_id=task_id)
    last = _run(
        tmp_path,
        workflow_id=workflow_id,
        task_id=task_id,
        stdout=b"",
        patch=PATCH,
        expected="change",
    )
    _workflow_task(tmp_path, workflow_id, task_id, [first, last])

    subject = outcome_labels.bind(env, answer.name[:8])

    assert subject == {
        "dispatchId": answer.name,
        "workflowId": None,
        "taskId": None,
        "attempt": None,
        "resultDigest": result.result_digest(document),
        "artifact": {"kind": "answer", "name": "stdout.log", "sha256": _sha256(b"final answer\n")},
        "attemptVerdict": "usable",
        "identity": "match",
        "reportedModel": "gpt-5.4",
        "harness": "codex",
        "requestedModel": "gpt-5.4",
        "route": None,
    }
    change = outcome_labels.bind(env, last.name)
    assert change["attempt"] == 2
    assert change["artifact"] == {
        "kind": "change",
        "name": "changes.patch",
        "sha256": _sha256(PATCH),
    }
    assert change["attemptVerdict"] == "verified"
    assert outcome_labels.bind(env, first.name)["attemptVerdict"] == "awaiting-review"


def test_bind_binds_the_change_before_the_answer(tmp_path: Path) -> None:
    env = _env(tmp_path)

    subject = outcome_labels.bind(env, _run(tmp_path, patch=PATCH).name)

    assert subject["artifact"] == {
        "kind": "change",
        "name": "changes.patch",
        "sha256": _sha256(PATCH),
    }


def test_subject_carries_the_route_and_the_groups_ignore_it(tmp_path: Path) -> None:
    env = _env(tmp_path)
    direct = _run(tmp_path)
    routed = _run(tmp_path, route=ROUTE)
    _label(env, direct)
    _label(env, routed)

    assert outcome_labels.bind(env, direct.name)["route"] is None
    assert outcome_labels.bind(env, routed.name)["route"] == ROUTE
    assert _entry(env, direct)["route"] is None
    assert _entry(env, routed)["route"] == ROUTE
    counts = outcome_labels.report(env)
    assert [
        (group["taskClass"], group["harness"], group["model"]) for group in counts["groups"]
    ] == [("code-repair", "codex", "gpt-5.4")]
    assert counts["groups"][0]["eligible"] == 2


def test_a_stored_label_keeps_a_route_without_optional_fields(tmp_path: Path) -> None:
    env = _env(tmp_path)
    label = _label(env, _run(tmp_path, route=ROUTE))
    minimal = {name: ROUTE[name] for name in ("spec", "name", "harness", "model", "endpointHost")}
    tampered = json.loads(json.dumps(label))
    tampered["subject"]["route"] = minimal
    outcome_labels.labels_path(env).write_text(json.dumps(tampered) + "\n", encoding="utf-8")

    records, invalid = outcome_labels.read_records(env)

    assert invalid == 0
    assert records[0]["subject"]["route"] == minimal


@pytest.mark.parametrize(
    "route",
    [
        "fast@codex",
        [],
        {},
        {"spec": "fast@codex"},
        {**ROUTE, "apiKey": "redacted"},
        {**ROUTE, "spec": ""},
        {**ROUTE, "model": None},
        {**ROUTE, "endpointHost": 1},
        {**ROUTE, "effort": 3},
        {**ROUTE, "effortSource": "profile"},
    ],
)
def test_a_stored_label_with_a_malformed_route_is_an_invalid_line(
    tmp_path: Path, route: Any
) -> None:
    env = _env(tmp_path)
    label = _label(env, _run(tmp_path, route=ROUTE))
    tampered = json.loads(json.dumps(label))
    tampered["subject"]["route"] = route
    outcome_labels.labels_path(env).write_text(json.dumps(tampered) + "\n", encoding="utf-8")

    records, invalid = outcome_labels.read_records(env)

    assert invalid == 1
    assert records == []


def test_a_stored_label_without_a_route_field_is_an_invalid_line(tmp_path: Path) -> None:
    env = _env(tmp_path)
    label = _label(env, _run(tmp_path))
    tampered = json.loads(json.dumps(label))
    del tampered["subject"]["route"]
    outcome_labels.labels_path(env).write_text(json.dumps(tampered) + "\n", encoding="utf-8")

    records, invalid = outcome_labels.read_records(env)

    assert invalid == 1
    assert records == []


def test_frozen_constants() -> None:
    assert outcome_labels.SCHEMA_VERSION == 1
    assert outcome_labels.TASK_CLASSES == (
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
    assert outcome_labels.DIFFICULTY == ("low", "medium", "high", "unknown")
    assert outcome_labels.VERDICTS == ("accepted", "rejected", "unresolved")
    assert outcome_labels.SOURCES == ("machine-check", "blinded-review", "human", "self-report")
    assert outcome_labels.INDEPENDENT == ("machine-check", "blinded-review", "human")
    assert outcome_labels.REVERSAL_REASONS == ("rollback", "regression", "reopened")
    assert set(outcome_labels.INDEPENDENT) == set(outcome_labels.SOURCES) - {"self-report"}


def test_records_file_and_directory_are_private(tmp_path: Path) -> None:
    env = _env(tmp_path)
    run = _run(tmp_path)
    label = _label(env, run)
    outcome_labels.record_correction(env, label["labelId"], difficulty="high", now=LATER)
    outcome_labels.record_reversal(env, run.name, reason="rollback", now=LATER)

    path = outcome_labels.labels_path(env)
    assert path == tmp_path / "outcomes" / "labels.jsonl"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700


def test_unreadable_records_file_raises_outcome_error(tmp_path: Path) -> None:
    env = _env(tmp_path)
    outcome_labels.labels_path(env).mkdir(parents=True)

    for call in (
        outcome_labels.read_records,
        outcome_labels.current_view,
        outcome_labels.report,
    ):
        with pytest.raises(outcome_labels.OutcomeError, match="unreadable"):
            call(env)


def test_empty_state_has_no_labels_and_no_coverage(tmp_path: Path) -> None:
    state = tmp_path / "state"
    env = _env(state)

    assert outcome_labels.read_records(env) == ([], 0)
    assert outcome_labels.current_view(env) == {"labels": [], "outcomes": []}
    assert outcome_labels.report(env) == {
        "since": None,
        **_counts(eligible=0, audited=0),
        "invalidLines": 0,
        "groups": [],
    }
    assert not state.exists()  # reading an empty state creates nothing


def test_current_view_replays_records_without_a_file(tmp_path: Path) -> None:
    run = _run(tmp_path)
    env = _env(tmp_path)
    label = _label(env, run)
    records, invalid = outcome_labels.read_records(env)
    outcome_labels.labels_path(env).unlink()
    retraction = {
        "schemaVersion": 1,
        "kind": "correction",
        "labelId": label["labelId"],
        "recordedAt": LATER,
        "retract": True,
    }

    assert invalid == 0
    kept = outcome_labels.current_view(env, records)
    assert [entry["labelId"] for entry in kept["outcomes"]] == [label["labelId"]]
    assert outcome_labels.current_view(env, [*records, retraction]) == {
        "labels": [],
        "outcomes": [],
    }
    assert not outcome_labels.labels_path(env).exists()  # the view never writes


def test_model_cards_unchanged_by_a_full_module_run(tmp_path: Path) -> None:
    assert LEDGER.is_dir()
    before = _tree_digest(LEDGER)

    completed = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            "--basetemp",
            str(tmp_path / "inner"),
            str(Path(__file__).resolve()),
            "-k",
            "not model_cards_unchanged",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=900,
        check=False,
    )

    assert completed.returncode == 0, completed.stdout[-3000:] + completed.stderr[-3000:]
    assert " passed" in completed.stdout
    assert _tree_digest(LEDGER) == before
