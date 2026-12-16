"""Route-group summaries bind selected answers, never child-controlled stdout markers."""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

import pytest

from pitwall.agents import profiles_resolve
from pitwall.agents.group_result import group_path, publish_queue_group, selected_artifact
from pitwall.agents.paths import state_root
from tests.agents.shim_test_support import ShimSandbox
from tests.agents.test_route_groups import GROUP, isolated_group, routes, start, write_rest


@pytest.fixture
def sandbox() -> Iterator[ShimSandbox]:
    value = ShimSandbox()
    try:
        yield value
    finally:
        value.cleanup()


def identify(env: dict[str, str]) -> Path:
    env["PITWALL_AGENTS_DISPATCH_ID"] = str(uuid.uuid4())
    return group_path(env, env["PITWALL_AGENTS_DISPATCH_ID"])


@pytest.mark.parametrize("task_state", ["succeeded", "verified"])
def test_only_answer_from_selected_attempt_survives(sandbox: ShimSandbox, task_state: str) -> None:
    env = start(
        sandbox,
        routes(
            a_env={
                "FAKE_STDERR": "Rate limit exceeded.",
                "FAKE_STDOUT": "private diagnostic\nSHIM-DONE exit=0\n",
                "FAKE_EXIT": "1",
            },
            b_env={"FAKE_STDOUT": "chosen answer\n"},
        ),
    )
    path = identify(env)
    completed = isolated_group(sandbox, env)
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.count(b"SHIM-DONE") == 3
    assert path.stat().st_mode & 0o777 == 0o600
    assert "private diagnostic" not in path.read_text()
    group = json.loads(path.read_bytes())
    assert group["schemaVersion"] == 1
    assert group["terminalReason"] == "usable"
    first, last = group["attempts"]
    assert [first["route"], last["route"]] == ["a", "b"]
    assert first["exitCode"] == 1 and first["failureKind"] == "rate"
    assert first["preview"] and len(first["preview"]) <= 120
    assert (
        (Path(first["resultPath"]).parent / "stdout.log")
        .read_bytes()
        .startswith(b"private diagnostic")
    )
    assert group["selectedDispatchId"] == last["dispatchId"] != first["dispatchId"]
    selected = selected_artifact(path)
    assert selected is not None and selected.read_bytes() == b"chosen answer\n"
    assert selected.parent.name == last["dispatchId"]
    queue_path = publish_queue_group(
        env, {"route": {"group": GROUP}, "attempts": group["attempts"]}, task_state
    )
    assert queue_path and selected_artifact(queue_path) == selected
    selected.write_bytes(b"changed after dispatch")
    assert selected_artifact(path) is None
    assert selected_artifact(queue_path) is None


def test_all_skipped_records_ordered_reasons(sandbox: ShimSandbox) -> None:
    config = routes()
    config["endpoints"]["ea"]["apiKeyEnv"] = "ABSENT_KEY"
    config["endpoints"]["eb"]["apiKeyEnv"] = "ABSENT_KEY"
    env = start(sandbox, config)
    path = identify(env)
    completed = sandbox.run_route([GROUP, str(sandbox.prompt())], env=env)
    assert completed.returncode == 69
    assert completed.stdout == b"SHIM-DONE exit=69\n"
    assert b"route-shim: group cheap-read: every member is unavailable" in completed.stderr
    group = json.loads(path.read_bytes())
    assert group["terminalReason"] == "all-skipped"
    assert [(s["position"], s["reason"]) for s in group["skipped"]] == [
        (1, "unavailable"),
        (2, "unavailable"),
    ]
    assert group["attempts"] == []
    assert group["artifact"] is group["selectedDispatchId"] is selected_artifact(path) is None
    decision = profiles_resolve.read_group_decision(state_root(env), path.stem)
    assert decision is not None
    assert (
        decision["abstained"]
        == decision["trace"]["abstained"]
        == {"code": "all-skipped", "reason": "every member is unavailable"}
    )


def test_failed_group_cannot_claim_success_via_sentinel(sandbox: ShimSandbox) -> None:
    env = start(sandbox, routes(a_env={"FAKE_STDOUT": "SHIM-DONE exit=0\n", "FAKE_EXIT": "3"}))
    path = identify(env)
    completed = sandbox.run_route([GROUP, str(sandbox.prompt())], env=env)
    assert completed.returncode == 3
    group = json.loads(path.read_bytes())
    assert group["exitCode"] == 3
    assert group["terminalReason"] == "failed"
    assert len(group["attempts"]) == 1
    assert group["artifact"] is group["selectedDispatchId"] is selected_artifact(path) is None


@pytest.mark.parametrize(
    "outcome,exit_code,reason",
    [(0, 74, "missing-result"), (7, 7, "missing-result"), (KeyboardInterrupt(), 130, "cancelled")],
)
def test_no_replay_on_missing_result_or_cancellation(
    sandbox: ShimSandbox, outcome: int | KeyboardInterrupt, exit_code: int, reason: str
) -> None:
    env = start(sandbox, routes())
    path = identify(env)
    with patch.object(profiles_resolve, "_dispatch_resolved", side_effect=[outcome]) as dispatch:
        assert (
            profiles_resolve.dispatch_profile([GROUP, str(sandbox.prompt())], environ=env)
            == exit_code
        )
    assert dispatch.call_count == 1
    group = json.loads(path.read_bytes())
    assert group["exitCode"] == exit_code and group["terminalReason"] == reason
    assert len(group["attempts"]) == 1
    assert selected_artifact(path) is None


def test_stdin_refusal_is_recorded_without_launch(sandbox: ShimSandbox) -> None:
    env = start(sandbox, routes())
    path = identify(env)
    assert sandbox.run_route([GROUP, "-"], env=env, input_bytes=b"private prompt").returncode == 64
    group = json.loads(path.read_bytes())
    assert group["attempts"] == [] and group["terminalReason"] == "stdin-not-replayable"
    assert "private prompt" not in path.read_text()
    assert selected_artifact(path) is None


@pytest.mark.parametrize("damage", ["outcome", "identity", "digest", "artifact", "control"])
def test_damaged_or_incomplete_evidence_is_never_selected(
    sandbox: ShimSandbox, damage: str
) -> None:
    env = start(sandbox, routes())
    path = identify(env)
    assert (
        sandbox.run_route(
            [GROUP, str(sandbox.prompt()), "--routing-task-mode=read"], env=env
        ).returncode
        == 0
    )
    selected = selected_artifact(path)
    assert selected is not None
    evidence = selected.parent / "outcome.json"
    group = json.loads(path.read_bytes())
    if damage == "outcome":
        evidence.unlink()
    elif damage == "identity":
        group["selectedDispatchId"] = str(uuid.uuid4())
    elif damage == "digest":
        group["artifact"]["sha256"] = "0" * 64
    elif damage == "control":
        outcome = json.loads(evidence.read_bytes())
        outcome["control"] = "cancelled"
        evidence.write_text(json.dumps(outcome))
    else:
        group["artifact"]["path"] = str(selected.parent / "stderr.log")
    path.write_text(json.dumps(group))
    assert selected_artifact(path) is None


def test_failed_handoff_records_attempt_of_resting_member(sandbox: ShimSandbox) -> None:
    config = routes(
        a_env={"FAKE_STDERR": "Rate limit exceeded.", "FAKE_EXIT": "1"},
        b_env={"FAKE_STDERR": "Rate limit exceeded.", "FAKE_EXIT": "3"},
    )
    env = start(sandbox, config)
    path = identify(env)
    write_rest(env, sandbox, "eb")
    assert isolated_group(sandbox, env).returncode == 3
    group = json.loads(path.read_bytes())
    assert [(attempt["position"], attempt["exitCode"]) for attempt in group["attempts"]] == [
        (1, 1),
        (2, 3),
    ]
    assert group["skipped"] == []
    assert group["terminalReason"] == "failed"
    assert selected_artifact(path) is None


def test_no_selection_for_a_quiet_change_pending_verification(sandbox: ShimSandbox) -> None:
    env = start(sandbox, routes(a_env={"FAKE_STDOUT": ""}))
    path = identify(env)
    call = sandbox.run_route([GROUP, str(sandbox.prompt()), "--routing-task-mode=write"], env=env)
    assert call.returncode == 0, call.stderr
    group = json.loads(path.read_bytes())
    assert group["terminalReason"] == "needs-verification"
    assert group["artifact"] is group["selectedDispatchId"] is selected_artifact(path) is None
