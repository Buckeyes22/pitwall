"""Parking, decisions and answers for the project queue (plan Task 17)."""

from __future__ import annotations

import json
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from pitwall.agents.decisions import (
    REASONS,
    Decision,
    answer,
    open_decisions,
    park,
    release,
)
from pitwall.agents.mailbox import Mailbox
from pitwall.agents.queue_store import QueueError, QueueStore
from pitwall.agents.run_store import state_root, utc_now


@dataclass
class QueueFixture:
    root: Path
    repo: Path
    env: dict[str, str]

    @property
    def store(self) -> QueueStore:
        return QueueStore(self.env, self.repo)


@pytest.fixture
def fx(tmp_path: Path) -> QueueFixture:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
    (repo / "seed.txt").write_text("seed\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "seed.txt"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "seed"], check=True)
    env = {
        "PITWALL_AGENTS_STATE_HOME": str(tmp_path / "state"),
        "HOME": str(tmp_path / "home"),
        "PATH": os.environ.get("PATH", ""),
    }
    return QueueFixture(tmp_path, repo, env)


def queue_task(**overrides: Any) -> dict[str, Any]:
    value: dict[str, Any] = {
        "title": "queue task",
        "brief": "Do the task.",
        "route": {"provider": "opencode", "model": "test/model-1"},
        "mode": "write",
    }
    value.update(overrides)
    return value


def records(fx: QueueFixture) -> dict[str, dict[str, Any]]:
    return {record["id"]: record for record in fx.store.read()["tasks"]}


def park_at(fx: QueueFixture, task_id: str, reason: str, at: str, *, detail: str = "") -> None:
    def apply(state: dict[str, Any]) -> None:
        park(state, task_id, reason, detail=detail)
        for record in state["tasks"]:
            if record["id"] == task_id:
                record["parkedAt"] = at

    fx.store.edit(apply)


def make_ask(env: dict[str, str], dispatch_id: str, **overrides: Any) -> Mailbox:
    options = overrides.pop("options", [{"id": "a", "text": "option a"}, {"id": "b", "text": "b"}])
    box = Mailbox(state_root(env) / "runs" / dispatch_id, dispatch_id)
    box.write_ask(
        blocked_on=overrides.pop("blocked_on", "choice"),
        question=overrides.pop("question", "Which option should I take?"),
        options=options,
        default=overrides.pop("default", "b"),
        deadline_s=overrides.pop("deadline_s", 600),
        **overrides,
    )
    return box


def test_park_holds_transitive_dependents_and_leaves_independent_work(fx: QueueFixture) -> None:
    fx.store.add(
        [
            queue_task(title="root"),
            queue_task(title="child", dependsOn=["T-001"]),
            queue_task(title="grandchild", dependsOn=["T-002"]),
            queue_task(title="independent"),
            queue_task(title="already merged", dependsOn=["T-001"]),
        ]
    )
    fx.store.set("T-005", state="merged")

    fx.store.edit(lambda state: park(state, "T-001", "fix_rounds_exhausted", detail="gate red"))

    tasks = records(fx)
    assert tasks["T-001"]["state"] == "parked"
    assert tasks["T-001"]["parkReason"] == "fix_rounds_exhausted"
    assert tasks["T-001"]["parkDetail"] == "gate red"
    assert tasks["T-001"]["parkedAt"]
    assert tasks["T-002"]["state"] == "held"
    assert tasks["T-003"]["state"] == "held"
    assert tasks["T-004"]["state"] == "pending"
    assert tasks["T-005"]["state"] == "merged"


def test_decisions_ranked_by_unblocked_count_then_age(fx: QueueFixture) -> None:
    fx.store.add(
        [
            queue_task(title="two-unblocks"),
            queue_task(title="two-child", dependsOn=["T-001"]),
            queue_task(title="two-grandchild", dependsOn=["T-002"]),
            queue_task(title="one-unblock-newer"),
            queue_task(title="one-child-newer", dependsOn=["T-004"]),
            queue_task(title="nothing"),
            queue_task(title="one-unblock-older"),
            queue_task(title="one-child-older", dependsOn=["T-007"]),
        ]
    )
    park_at(fx, "T-001", "base_red", "2026-12-04T00:00:00Z", detail="base")
    park_at(fx, "T-004", "route_down", "2026-12-03T00:00:00Z", detail="route")
    park_at(fx, "T-006", "merge_conflict", "2026-12-02T00:00:00Z", detail="conflict")
    park_at(fx, "T-007", "base_red", "2026-12-01T00:00:00Z", detail="base")

    decisions = open_decisions(fx.store.read(), now="2026-12-05T00:00:00Z")

    assert all(isinstance(decision, Decision) for decision in decisions)
    assert [decision.task_id for decision in decisions] == ["T-001", "T-007", "T-004", "T-006"]
    assert [decision.unblocks for decision in decisions] == [2, 1, 1, 0]
    ages = {decision.task_id: decision.age_seconds for decision in decisions}
    assert ages["T-007"] > ages["T-004"]
    assert ages["T-001"] == pytest.approx(86400.0)


def test_recommendation_from_ask_options_and_from_last_failure_summary(fx: QueueFixture) -> None:
    dispatch = "00000000-0000-4000-8000-00000000a001"
    box = make_ask(
        fx.env,
        dispatch,
        options=[{"id": "a", "text": "first"}, {"id": "b", "text": "second"}],
        default="b",
        question="Pick a path",
    )

    fx.store.add(
        [
            queue_task(title="ask", state="parked"),
            queue_task(title="strong", state="parked", fixRoute={"provider": "p", "model": "m"}),
            queue_task(title="weak", state="parked"),
            queue_task(title="conflict", state="parked"),
        ]
    )

    def apply(state: dict[str, Any]) -> None:
        by_id = {record["id"]: record for record in state["tasks"]}
        by_id["T-001"].update({"parkReason": "ask_unanswered", "parkDetail": "first line\nsecond"})
        by_id["T-001"]["pausedDispatchId"] = dispatch
        by_id["T-001"]["parkedAt"] = "2026-12-01T00:00:00Z"
        by_id["T-002"].update(
            {"parkReason": "fix_rounds_exhausted", "parkDetail": "first failure line\nsecond"}
        )
        by_id["T-002"]["parkedAt"] = "2026-12-02T00:00:00Z"
        by_id["T-003"].update(
            {"parkReason": "fix_rounds_exhausted", "parkDetail": "third failure line"}
        )
        by_id["T-003"]["parkedAt"] = "2026-12-03T00:00:00Z"
        by_id["T-004"].update(
            {"parkReason": "merge_conflict", "parkDetail": "conflict at foo\nmore"}
        )
        by_id["T-004"]["parkedAt"] = "2026-12-04T00:00:00Z"

    fx.store.edit(apply)

    decisions = {
        decision.task_id: decision
        for decision in open_decisions(fx.store.read(), now="2026-12-05T00:00:00Z", env=fx.env)
    }
    assert decisions["T-001"].question == "Pick a path"
    assert "a" in decisions["T-001"].evidence
    assert "b" in decisions["T-001"].evidence
    assert decisions["T-001"].recommendation == "b (last failure: first line)"
    assert decisions["T-002"].recommendation == (
        "retry_stronger_route (last failure: first failure line)"
    )
    assert decisions["T-003"].recommendation.startswith("edit_brief:")
    assert decisions["T-004"].recommendation == "retry (last failure: conflict at foo)"

    no_env = {
        decision.task_id: decision for decision in open_decisions(fx.store.read(), now=utc_now())
    }
    assert no_env["T-001"].evidence == "first line\nsecond"
    assert no_env["T-001"].recommendation.startswith("answer_the_ask")
    assert box.pending_asks()[0]["question"] == "Pick a path"


def test_release_keeps_dependents_held_while_another_ancestor_parked(fx: QueueFixture) -> None:
    fx.store.add(
        [
            queue_task(title="ancestor-a"),
            queue_task(title="ancestor-b"),
            queue_task(title="child", dependsOn=["T-001", "T-002"]),
            queue_task(title="grandchild", dependsOn=["T-003"]),
        ]
    )
    fx.store.edit(
        lambda state: (
            park(state, "T-001", "base_red", detail="a"),
            park(state, "T-002", "route_down", detail="b"),
        )
    )
    assert records(fx)["T-003"]["state"] == "held"

    fx.store.edit(lambda state: release(state, "T-001"))
    tasks = records(fx)
    assert tasks["T-001"]["state"] == "pending"
    assert "parkReason" not in tasks["T-001"]
    assert "parkDetail" not in tasks["T-001"]
    assert "parkedAt" not in tasks["T-001"]
    assert tasks["T-003"]["state"] == "held"
    assert tasks["T-004"]["state"] == "held"

    fx.store.edit(lambda state: release(state, "T-002"))
    tasks = records(fx)
    assert tasks["T-003"]["state"] == "pending"
    assert tasks["T-004"]["state"] == "pending"


def test_answer_retry_stronger_route_changes_route_and_requeues(fx: QueueFixture) -> None:
    stronger = {"provider": "opencode", "model": "test/stronger"}
    fx.store.add(
        [
            queue_task(title="task", fixRoute=stronger),
            queue_task(title="dependent", dependsOn=["T-001"]),
        ]
    )
    fx.store.set(
        "T-001",
        gateRounds=[{"round": 1}],
        mergeState={"status": "merged", "mergedSha": "abc"},
        deliverySha="deadbeef",
        pausedDispatchId="dispatch",
        attempts=[
            {
                "attempt": 1,
                "dispatchId": "dispatch",
                "status": "succeeded",
                "exitCode": 0,
            }
        ],
    )
    fx.store.edit(lambda state: park(state, "T-001", "fix_rounds_exhausted", detail="red"))

    answer(fx.env, fx.repo, "T-001", "retry_stronger_route")

    tasks = records(fx)
    task = tasks["T-001"]
    assert task["state"] == "pending"
    assert task["route"] == stronger
    assert not task.get("parkReason")
    assert not task.get("gateRounds")
    assert not task.get("mergeState")
    assert not task.get("deliverySha")
    assert task["attempts"][-1]["status"] == "superseded"
    assert tasks["T-002"]["state"] == "pending"


def test_gate_command_needed_yes_updates_gates_and_new_setup_hash(fx: QueueFixture) -> None:
    fx.store.add([queue_task(title="gated")])
    proposed = {"quick": [["pytest", "-q"]], "setup": [["make", "setup"]]}
    old_hash = fx.store.config()["setupHash"]
    fx.store.edit(
        lambda state: park(state, "T-001", "gate_command_needed", detail=json.dumps(proposed))
    )

    answer(fx.env, fx.repo, "T-001", "yes")

    config = fx.store.config()
    assert config["gates"] == proposed
    assert config["setupHash"] != old_hash
    task = records(fx)["T-001"]
    assert task["state"] == "pending"
    assert not task.get("parkReason")


def test_ask_answer_uses_mailbox(fx: QueueFixture) -> None:
    dispatch = "00000000-0000-4000-8000-00000000b001"
    box = make_ask(fx.env, dispatch)
    fx.store.add(
        [
            queue_task(title="ask", dependsOn=[]),
            queue_task(title="dependent", dependsOn=["T-001"]),
        ]
    )
    fx.store.edit(
        lambda state: (
            park(state, "T-001", "ask_unanswered", detail="waiting"),
            state["tasks"][0].update({"pausedDispatchId": dispatch}),
        )
    )

    answer(fx.env, fx.repo, "T-001", "a")

    saved = box.get_answer("0001")
    assert saved is not None
    assert saved["choice"] == "a"
    assert saved["answered_by"] == "operator"
    answer_file = state_root(fx.env) / "runs" / dispatch / "mailbox" / "answers" / "0001.json"
    assert json.loads(answer_file.read_text(encoding="utf-8"))["choice"] == "a"
    tasks = records(fx)
    assert tasks["T-001"]["state"] == "pending"
    assert tasks["T-002"]["state"] == "pending"
    assert tasks["T-001"]["pausedDispatchId"] == dispatch


def test_answer_refuses_unoffered_ask_choice(fx: QueueFixture) -> None:
    dispatch = "00000000-0000-4000-8000-00000000c001"
    box = make_ask(fx.env, dispatch)
    fx.store.add([queue_task(title="ask")])
    fx.store.edit(
        lambda state: (
            park(state, "T-001", "ask_unanswered", detail="waiting"),
            state["tasks"][0].update({"pausedDispatchId": dispatch}),
        )
    )

    with pytest.raises(QueueError):
        answer(fx.env, fx.repo, "T-001", "zzz")

    assert box.get_answer("0001") is None
    assert records(fx)["T-001"]["state"] == "parked"


def test_retry_marks_last_attempt_superseded_and_clears_delivery_state(fx: QueueFixture) -> None:
    fx.store.add([queue_task(title="task")])
    fx.store.set(
        "T-001",
        gateRounds=[{"round": 2}],
        mergeState={"status": "merged", "mergedSha": "abc"},
        deliverySha="deadbeef",
        verificationPath="verification.json",
        pausedDispatchId="dispatch",
        attempts=[
            {
                "attempt": 3,
                "dispatchId": "dispatch",
                "status": "succeeded",
                "exitCode": 0,
            }
        ],
    )
    fx.store.edit(lambda state: park(state, "T-001", "merge_conflict", detail="conflict"))

    answer(fx.env, fx.repo, "T-001", "retry")

    task = records(fx)["T-001"]
    assert task["state"] == "pending"
    assert task["attempts"][-1]["status"] == "superseded"
    assert not task.get("gateRounds")
    assert not task.get("mergeState")
    assert not task.get("deliverySha")
    assert not task.get("pausedDispatchId")


def test_cancel_leaves_dependents_held(fx: QueueFixture) -> None:
    fx.store.add(
        [
            queue_task(title="root"),
            queue_task(title="dependent", dependsOn=["T-001"]),
        ]
    )
    fx.store.edit(lambda state: park(state, "T-001", "base_red", detail="base"))

    answer(fx.env, fx.repo, "T-001", "cancel")

    tasks = records(fx)
    assert tasks["T-001"]["state"] == "cancelled"
    assert not tasks["T-001"].get("parkReason")
    assert tasks["T-002"]["state"] == "held"


def test_unknown_reason_refused(fx: QueueFixture) -> None:
    fx.store.add([queue_task(title="task")])
    state = fx.store.read()

    with pytest.raises(QueueError):
        park(state, "T-001", "not-a-reason", detail="x")
    assert state["tasks"][0]["state"] == "pending"
    assert "parkReason" not in state["tasks"][0]
    assert "not-a-reason" not in REASONS

    with pytest.raises(QueueError):
        park(state, "T-999", "base_red", detail="x")
    with pytest.raises(QueueError):
        release(state, "T-999")


def test_waiting_task_with_open_ask_listed_as_decision(fx: QueueFixture) -> None:
    dispatch = "00000000-0000-4000-8000-00000000d001"
    make_ask(fx.env, dispatch, question="Which way now?")
    fx.store.add(
        [
            queue_task(
                title="live ask",
                state="waiting_for_answer",
                attempts=[{"attempt": 1, "dispatchId": dispatch, "status": "running"}],
            )
        ]
    )

    decisions = {
        decision.task_id: decision
        for decision in open_decisions(fx.store.read(), now=utc_now(), env=fx.env)
    }

    assert decisions["T-001"].reason == "ask_unanswered"
    assert decisions["T-001"].question == "Which way now?"
    assert decisions["T-001"].recommendation == "b"


def test_waiting_task_without_open_ask_not_listed(fx: QueueFixture) -> None:
    dispatch = "00000000-0000-4000-8000-00000000d002"
    box = make_ask(fx.env, dispatch)
    box.write_answer("0001", choice="a", answered_by="operator")
    fx.store.add(
        [
            queue_task(
                title="answered ask",
                state="waiting_for_answer",
                attempts=[{"attempt": 1, "dispatchId": dispatch, "status": "running"}],
            )
        ]
    )

    assert open_decisions(fx.store.read(), now=utc_now(), env=fx.env) == []


def test_answering_live_waiting_task_writes_mailbox_and_leaves_state(fx: QueueFixture) -> None:
    dispatch = "00000000-0000-4000-8000-00000000d003"
    box = make_ask(fx.env, dispatch)
    fx.store.add(
        [
            queue_task(
                title="live ask",
                state="waiting_for_answer",
                attempts=[{"attempt": 1, "dispatchId": dispatch, "status": "running"}],
            )
        ]
    )

    answer(fx.env, fx.repo, "T-001", "a")

    saved = box.get_answer("0001")
    assert saved is not None
    assert saved["choice"] == "a"
    task = records(fx)["T-001"]
    assert task["state"] == "waiting_for_answer"
    assert task["attempts"][-1]["status"] == "running"
    assert not task.get("parkReason")
    assert not task.get("pausedDispatchId")


def test_base_red_retry_keeps_delivery_state_and_attempts(fx: QueueFixture) -> None:
    fx.store.add(
        [
            queue_task(title="delivered"),
            queue_task(title="dependent", dependsOn=["T-001"]),
        ]
    )
    fx.store.set(
        "T-001",
        gateRounds=[{"round": 1, "status": "pass"}],
        mergeState={"status": "conflict", "mergeSha": "abc"},
        deliverySha="deadbeef",
        attempts=[{"attempt": 1, "dispatchId": "dispatch", "status": "succeeded", "exitCode": 0}],
    )
    fx.store.edit(lambda state: park(state, "T-001", "base_red", detail="base is red"))

    answer(fx.env, fx.repo, "T-001", "retry")

    tasks = records(fx)
    task = tasks["T-001"]
    assert task["state"] == "pending"
    assert not task.get("parkReason")
    assert not task.get("parkDetail")
    assert not task.get("parkedAt")
    assert not task.get("mergeState")
    assert task["gateRounds"] == [{"round": 1, "status": "pass"}]
    assert task["deliverySha"] == "deadbeef"
    assert task["attempts"] == [
        {"attempt": 1, "dispatchId": "dispatch", "status": "succeeded", "exitCode": 0}
    ]
    assert tasks["T-002"]["state"] == "pending"


def test_other_reasons_retry_still_supersede_last_attempt(fx: QueueFixture) -> None:
    fx.store.add([queue_task(title="exhausted")])
    fx.store.set(
        "T-001",
        gateRounds=[{"round": 3}],
        mergeState={"status": "pending"},
        deliverySha="deadbeef",
        attempts=[{"attempt": 3, "dispatchId": "dispatch", "status": "succeeded", "exitCode": 0}],
    )
    fx.store.edit(lambda state: park(state, "T-001", "fix_rounds_exhausted", detail="red"))

    answer(fx.env, fx.repo, "T-001", "retry")

    task = records(fx)["T-001"]
    assert task["state"] == "pending"
    assert task["attempts"][-1]["status"] == "superseded"
    assert not task.get("gateRounds")
    assert not task.get("mergeState")
    assert not task.get("deliverySha")


def test_gate_yes_refused_when_no_proposed_gates(fx: QueueFixture) -> None:
    fx.store.add([queue_task(title="gated")])
    before = fx.store.config()["gates"]
    fx.store.edit(lambda state: park(state, "T-001", "gate_command_needed", detail="{}"))

    with pytest.raises(
        QueueError, match=r"no proposed gates; set them with queue set gates <file>"
    ):
        answer(fx.env, fx.repo, "T-001", "yes")

    assert fx.store.config()["gates"] == before
    task = records(fx)["T-001"]
    assert task["state"] == "parked"
    assert task["parkReason"] == "gate_command_needed"


def test_gate_proposal_rendered_readably_in_evidence(fx: QueueFixture) -> None:
    proposed = {
        "quick": [["pytest", "-q"], ["ruff", "check", "src"]],
        "setup": [["make", "setup"]],
    }
    fx.store.add([queue_task(title="gated")])
    fx.store.edit(
        lambda state: park(state, "T-001", "gate_command_needed", detail=json.dumps(proposed))
    )

    decision = open_decisions(fx.store.read(), now=utc_now())[0]

    assert decision.evidence == ("quick: pytest -q; ruff check src\nsetup: make setup")
    assert '{"' not in decision.evidence
    assert len(decision.evidence) <= 2000


def _options(fx: QueueFixture) -> tuple[str, ...]:
    decisions = open_decisions(fx.store.read(), now=utc_now(), env=fx.env)
    assert len(decisions) == 1
    return decisions[0].options


def test_decision_options_fix_rounds_exhausted_without_fix_route(fx: QueueFixture) -> None:
    fx.store.add([queue_task(title="exhausted")])
    fx.store.edit(lambda state: park(state, "T-001", "fix_rounds_exhausted", detail="red"))

    assert _options(fx) == ("retry", "cancel")


def test_decision_options_fix_rounds_exhausted_with_fix_route(fx: QueueFixture) -> None:
    fx.store.add([queue_task(title="exhausted", fixRoute={"provider": "p", "model": "m"})])
    fx.store.edit(lambda state: park(state, "T-001", "fix_rounds_exhausted", detail="red"))

    assert _options(fx) == ("retry", "retry_stronger_route", "cancel")


@pytest.mark.parametrize("reason", ["merge_conflict", "base_red", "route_down"])
def test_decision_options_retry_or_cancel(fx: QueueFixture, reason: str) -> None:
    fx.store.add([queue_task(title="task")])
    fx.store.edit(lambda state: park(state, "T-001", reason, detail="detail"))

    assert _options(fx) == ("retry", "cancel")


def test_decision_options_gate_command_needed(fx: QueueFixture) -> None:
    fx.store.add([queue_task(title="gated")])
    fx.store.edit(
        lambda state: park(
            state, "T-001", "gate_command_needed", detail=json.dumps({"quick": [["pytest", "-q"]]})
        )
    )

    assert _options(fx) == ("yes", "no")


def test_decision_options_guard_report_invalid(fx: QueueFixture) -> None:
    fx.store.add([queue_task(title="guarded")])
    fx.store.edit(lambda state: park(state, "T-001", "guard_report_invalid", detail="bad"))

    assert _options(fx) == ("retry", "skip")


def test_decision_options_come_from_open_ask(fx: QueueFixture) -> None:
    dispatch = "00000000-0000-4000-8000-00000000d001"
    make_ask(fx.env, dispatch, options=[{"id": "a", "text": "a"}, {"id": "b", "text": "b"}])
    fx.store.add([queue_task(title="ask")])
    fx.store.edit(
        lambda state: (
            park(state, "T-001", "ask_unanswered", detail="waiting"),
            state["tasks"][0].update({"pausedDispatchId": dispatch}),
        )
    )

    assert _options(fx) == ("a", "b")


def test_decision_options_empty_when_no_choices_are_offered(fx: QueueFixture) -> None:
    fx.store.add([queue_task(title="ask")])
    fx.store.edit(lambda state: park(state, "T-001", "ask_unanswered", detail="waiting"))

    assert _options(fx) == ()


def test_decision_options_default_is_empty_tuple() -> None:
    decision = Decision(
        task_id="T-001",
        reason="merge_conflict",
        unblocks=0,
        age_seconds=0.0,
        question="q",
        evidence="e",
        recommendation="retry",
    )

    assert decision.options == ()


@pytest.mark.parametrize(
    ("reason", "answer_choice"),
    [
        ("fix_rounds_exhausted", "retry"),
        ("fix_rounds_exhausted", "retry_stronger_route"),
        ("fix_rounds_exhausted", "cancel"),
        ("merge_conflict", "retry"),
        ("merge_conflict", "cancel"),
        ("base_red", "retry"),
        ("base_red", "cancel"),
        ("route_down", "retry"),
        ("route_down", "cancel"),
        ("gate_command_needed", "yes"),
        ("gate_command_needed", "no"),
        ("guard_report_invalid", "skip"),
    ],
)
def test_every_offered_choice_is_accepted(
    fx: QueueFixture, reason: str, answer_choice: str
) -> None:
    extra: dict[str, Any] = {}
    if reason == "fix_rounds_exhausted":
        extra["fixRoute"] = {"provider": "opencode", "model": "test/stronger"}
    fx.store.add([queue_task(title="task", **extra)])
    detail = (
        json.dumps({"quick": [["pytest", "-q"]]}) if reason == "gate_command_needed" else "detail"
    )
    fx.store.edit(lambda state: park(state, "T-001", reason, detail=detail))

    decision = open_decisions(fx.store.read(), now=utc_now(), env=fx.env)[0]
    assert answer_choice in decision.options

    answer(fx.env, fx.repo, "T-001", answer_choice)


@pytest.mark.parametrize("choice", ["a", "b"])
def test_every_offered_ask_choice_is_accepted(fx: QueueFixture, choice: str) -> None:
    dispatch = "00000000-0000-4000-8000-00000000e001"
    make_ask(fx.env, dispatch, options=[{"id": "a", "text": "a"}, {"id": "b", "text": "b"}])
    fx.store.add([queue_task(title="ask")])
    fx.store.edit(
        lambda state: (
            park(state, "T-001", "ask_unanswered", detail="waiting"),
            state["tasks"][0].update({"pausedDispatchId": dispatch}),
        )
    )

    decision = open_decisions(fx.store.read(), now=utc_now(), env=fx.env)[0]
    assert choice in decision.options

    answer(fx.env, fx.repo, "T-001", choice)
