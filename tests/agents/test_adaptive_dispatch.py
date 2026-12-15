"""Group-dispatch proofs: early finish, redaction failure, and the real decision store.

Nothing here contacts a provider. The fake harness and an isolated home stand in.
The store tests call ``adaptive gate --record`` and then dispatch. They do not mock
``_current_verdicts``.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from pitwall.agents import adaptive, adaptive_gate, cli, profiles_resolve
from pitwall.agents.paths import state_root
from tests.agents import test_adaptive_order as order
from tests.agents.shim_test_support import ShimSandbox
from tests.agents.test_adaptive_gate import COMPARISON, REPORT, _changed
from tests.agents.test_observation_mode import GROUP, MEMBERS, _ranked_store

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "tests" / "fixtures" / "adaptive"
REPORT_PROMOTE = FIXTURES / "report-promote.json"
AUDIT_CLEAN = FIXTURES / "audit-clean.json"
PLACEHOLDERS = ["member-1", "member-2", "member-3"]
CLASS = "code-repair"


@pytest.fixture
def sandbox() -> Iterator[ShimSandbox]:
    value = ShimSandbox()
    try:
        yield value
    finally:
        value.cleanup()


def _record(sandbox: ShimSandbox, monkeypatch: pytest.MonkeyPatch, report: Path) -> dict[str, str]:
    """``adaptive gate --record`` into this sandbox, then enough labels to rank."""

    order._write_group(sandbox)
    env = order._group_env(sandbox, order.INSIDE_20)
    monkeypatch.setattr(os, "environ", env)
    assert (
        cli.main(
            [
                "adaptive",
                "gate",
                "--report",
                str(report),
                "--audit",
                str(AUDIT_CLEAN),
                "--record",
            ]
        )
        == 0
    )
    _ranked_store(env, state_root(env))
    return env


def _held_report(sandbox: ShimSandbox) -> Path:
    target = sandbox.root / "report-hold.json"
    held = _changed(REPORT, (*COMPARISON, "p95TimeRatio"), 2.0)
    target.write_text(json.dumps(held), encoding="utf-8")
    return target


def _raise_redaction(*_args: object, **_kwargs: object) -> Any:
    raise RuntimeError("redaction failed")


def test_policy_refusal_before_the_loop_is_not_dispatched(
    sandbox: ShimSandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A policy refusal before any member runs is ``not-dispatched``, not ``applied``.

    Ported from the review proof ``test_policy_refused_dispatch_records_applied_true``.
    The decision id, policy revision, cohort and recommender reasons stay.
    """

    env = _record(sandbox, monkeypatch, REPORT_PROMOTE)
    adaptive.set_switch(env, "on")
    promote = adaptive_gate.current_verdicts(env)[CLASS]
    assert promote.verdict == "PROMOTE"
    env[profiles_resolve.POLICY_ENV_VAR] = "scope-without-a-file"

    code = order._dispatch(sandbox, env)
    decision = order._group_decision(env, order.INSIDE_20)
    record = decision["adaptive"]

    assert code == profiles_resolve.EX_CONFIG
    assert decision["members"] == []
    assert decision["chosen"] is None
    assert record["applied"] is False
    assert record["reason"] == "not-dispatched"
    assert record["appliedOrder"] == record["configuredOrder"] == MEMBERS
    assert record["decisionId"] == promote.decision_id
    assert record["policyRevision"] == promote.policy_revision
    assert record["cohortPercent"] == 20
    assert record["recommenderReasons"] == ["ranked-by-cost-per-accepted"]


def test_stdin_refusal_before_the_loop_is_not_dispatched(sandbox: ShimSandbox) -> None:
    """A stdin prompt is refused before the member loop. Nothing was applied."""

    order._write_group(sandbox)
    env = order._group_env(sandbox, order.INSIDE_20)

    code = profiles_resolve.dispatch_profile([GROUP, "-"], environ=env)
    decision = order._group_decision(env, order.INSIDE_20)
    record = decision["adaptive"]

    assert code == 64
    assert decision["members"] == []
    assert decision["chosen"] is None
    assert record["applied"] is False
    assert record["reason"] == "not-dispatched"
    assert record["appliedOrder"] == record["configuredOrder"] == MEMBERS


def test_promote_record_applies_with_the_real_store(
    sandbox: ShimSandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``gate --record`` of a promotion, then a fake-provider dispatch, applies the order."""

    env = _record(sandbox, monkeypatch, REPORT_PROMOTE)
    adaptive.set_switch(env, "on")
    promote = adaptive_gate.current_verdicts(env)[CLASS]
    assert promote.verdict == "PROMOTE"

    assert order._dispatch(sandbox, env) == 0
    decision = order._group_decision(env, order.INSIDE_20)
    record = decision["adaptive"]

    assert record["applied"] is True
    assert record["reason"] == "applied"
    assert record["appliedOrder"] == [MEMBERS[2], MEMBERS[1], MEMBERS[0]]
    assert record["configuredOrder"] == MEMBERS
    assert record["decisionId"] == promote.decision_id
    assert record["policyRevision"] == promote.policy_revision
    assert record["cohortPercent"] == 20
    assert decision["chosen"]["route"] == MEMBERS[2]


def test_hold_record_is_no_promotion(sandbox: ShimSandbox, monkeypatch: pytest.MonkeyPatch) -> None:
    """A recorded HOLD, with the switch on, keeps configured order as ``no-promotion``."""

    env = _record(sandbox, monkeypatch, _held_report(sandbox))
    adaptive.set_switch(env, "on")
    held = adaptive_gate.current_verdicts(env)[CLASS]
    assert held.verdict == "HOLD"

    assert order._dispatch(sandbox, env) == 0
    record = order._group_decision(env, order.INSIDE_20)["adaptive"]

    assert record["applied"] is False
    assert record["reason"] == "no-promotion"
    assert record["appliedOrder"] == record["configuredOrder"] == MEMBERS
    assert record["decisionId"] == held.decision_id
    assert record["policyRevision"] == held.policy_revision


def test_disable_then_dispatch_is_switch_off(
    sandbox: ShimSandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``adaptive disable`` after a promotion leaves the next dispatch at ``switch-off``."""

    env = _record(sandbox, monkeypatch, REPORT_PROMOTE)
    adaptive.set_switch(env, "on")
    assert adaptive.switch_state(env) == "on"
    assert cli.main(["adaptive", "disable"]) == 0
    assert adaptive.switch_state(env) == "off"

    assert order._dispatch(sandbox, env) == 0
    record = order._group_decision(env, order.INSIDE_20)["adaptive"]

    assert record["applied"] is False
    assert record["reason"] == "switch-off"
    assert record["appliedOrder"] == record["configuredOrder"] == MEMBERS


def test_redaction_failure_does_not_record_raw_member_specs(
    sandbox: ShimSandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When redaction fails, the error record uses placeholder names, not member specs."""

    monkeypatch.setattr(profiles_resolve, "_adaptive_members", _raise_redaction)
    monkeypatch.setattr(profiles_resolve, "_redact_adaptive_record", _raise_redaction)
    order._write_group(sandbox)
    env = order._group_env(sandbox, order.INSIDE_20)

    assert order._dispatch(sandbox, env) == 0
    record = order._group_decision(env, order.INSIDE_20)["adaptive"]
    dumped = json.dumps(record)

    assert record["reason"] == "error"
    assert record["applied"] is False
    assert record["configuredOrder"] == PLACEHOLDERS
    assert record["appliedOrder"] == PLACEHOLDERS
    for name in MEMBERS:
        assert name not in dumped


def test_early_finish_redaction_failure_uses_placeholders(
    sandbox: ShimSandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An early finish whose redaction fails still does not write the member specs."""

    monkeypatch.setattr(profiles_resolve, "_redact_adaptive_record", _raise_redaction)
    order._write_group(sandbox)
    env = order._group_env(sandbox, order.INSIDE_20)

    code = profiles_resolve.dispatch_profile([GROUP, "-"], environ=env)
    record = order._group_decision(env, order.INSIDE_20)["adaptive"]
    dumped = json.dumps(record)

    assert code == 64
    assert record["reason"] == "not-dispatched"
    assert record["applied"] is False
    assert record["configuredOrder"] == PLACEHOLDERS
    assert record["appliedOrder"] == PLACEHOLDERS
    for name in MEMBERS:
        assert name not in dumped
