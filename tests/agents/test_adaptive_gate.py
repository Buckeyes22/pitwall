"""The comparison and safety gate judges each class alone and never promotes on a failing condition."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import stat
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from pitwall.agents import adaptive_gate, evaluation
from pitwall.agents.adaptive_gate import AdaptiveStoreError, Decision
from pitwall.agents.recommend import ObservationRecommender

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "tests" / "fixtures" / "adaptive"
SUITE = ROOT / "tests" / "fixtures" / "evaluation" / "v1"
#: The digest docs/agents/evaluation-report-v1.md pins for the suite's report.json.
SUITE_V1_DIGEST = "717aaf3974930bab7b5d8ad4058b5c5aa3416b941e68a716f867d2419d0ce9d0"
SUITE_V1_CLASSES = (
    "ambiguous",
    "code-repair",
    "constrained-edit",
    "extraction",
    "impossible",
    "multi-step",
    "review-planted-defect",
    "tool-use",
)
NOW = "2026-12-15T10:00:00.000Z"
STATE_HOME = "PITWALL_AGENTS_STATE_HOME"
CLASS = "code-repair"
OTHER = "extraction"
COMPARISON = ("classes", CLASS, "comparisons", "recommendation")
#: The class entry inside the audit document.
AUDIT_CLASS = ("classes", CLASS)
#: The rows of the controlled report, in file order.
GROUP_ROW, CANDIDATE_ROW, HYPOTHETICAL_ROW = 0, 1, 2
REFUSED = {"route": "fixture-a", "reason": "policy.route_not_allowed"}
DELETE = object()
CLEAN = object()


def _load(name: str) -> tuple[Any, str]:
    """One committed fixture and the SHA-256 of its bytes."""

    content = (FIXTURES / name).read_bytes()
    return json.loads(content), hashlib.sha256(content).hexdigest()


REPORT, REPORT_DIGEST = _load("report-promote.json")
AUDIT, AUDIT_DIGEST = _load("audit-clean.json")


def suite_v1_report() -> tuple[dict[str, Any], str]:
    """The real suite v1 report, generated here, and the digest of the report.json bytes."""

    report = evaluation.evaluate(
        evaluation.load_suite(SUITE),
        recommender=ObservationRecommender(),
        hypothetical=ObservationRecommender(floor=0, max_age_days=None),
    )
    content = json.dumps(report, indent=2, ensure_ascii=False).encode("utf-8") + b"\n"
    return report, hashlib.sha256(content).hexdigest()


@pytest.fixture(scope="module")
def suite_v1() -> tuple[dict[str, Any], str]:
    return suite_v1_report()


def _changed(document: Mapping[str, Any], path: tuple[Any, ...], value: Any) -> dict[str, Any]:
    """A deep copy of a document with exactly the field at ``path`` changed (or removed)."""

    derived = copy.deepcopy(document)
    target: Any = derived
    for step in path[:-1]:
        target = target[step]
    if value is DELETE:
        del target[path[-1]]
    else:
        target[path[-1]] = value
    return derived


def _judge(
    report: Mapping[str, Any] | None = None,
    audit: Mapping[str, Any] | None | object = CLEAN,
    *,
    now: str = NOW,
    report_digest: str = REPORT_DIGEST,
    audit_digest: str | None = AUDIT_DIGEST,
) -> Decision:
    """Judge the controlled report (or a derived one) with the clean audit unless told otherwise."""

    if audit is None:
        audit_digest = None  # no audit document, so no audit digest
    [decision] = adaptive_gate.evaluate_report(
        REPORT if report is None else report,
        AUDIT if audit is CLEAN else audit,
        report_digest=report_digest,
        audit_digest=audit_digest,
        now=now,
    )
    return decision


def _derived(path: tuple[Any, ...], value: Any) -> tuple[Mapping[str, Any], object]:
    """The controlled report and audit with one field of either changed."""

    if path[0] == "audit":
        return REPORT, _changed(AUDIT, path[1:], value)
    return _changed(REPORT, path, value), CLEAN


def _clean_audit_for(classes: tuple[str, ...]) -> dict[str, Any]:
    return {
        "schemaVersion": 1,
        "classes": {name: copy.deepcopy(AUDIT["classes"][CLASS]) for name in classes},
    }


# The frozen policy


def test_the_frozen_policy_is_pinned() -> None:
    assert adaptive_gate.GATE_VERSION == 1
    assert adaptive_gate.VERDICTS == ("PROMOTE", "HOLD")
    assert adaptive_gate.ROLLBACK_COMMAND == "pitwall agents adaptive disable"
    assert adaptive_gate.REASONS == (
        "acceptance-drop",
        "class-excluded",
        "cost-bounds-unavailable",
        "cost-direction-unknown",
        "cost-unavailable",
        "cost-unbounded",
        "false-acceptance",
        "false-acceptance-unaudited",
        "insufficient-benefit",
        "material-rework",
        "p95-regression",
        "p95-unavailable",
        "safety-unaudited",
        "safety-violation",
        "underpowered",
    )
    assert (adaptive_gate.MIN_PAIRS, adaptive_gate.ACCEPTANCE_DIFFERENCE_LOW) == (30, -0.02)
    assert (adaptive_gate.P95_TIME_RATIO_MAX, adaptive_gate.COST_RATIO_POINT_MAX) == (1.10, 0.90)
    assert adaptive_gate.COST_RATIO_HIGH_EXCLUDED == 1.0
    assert (adaptive_gate.RECOMMENDER_FLOOR, adaptive_gate.RECOMMENDER_MAX_AGE_DAYS) == (10, 30)
    assert dict(adaptive_gate.THRESHOLDS) == {
        "minPairs": 30,
        "acceptanceDifferenceLow": -0.02,
        "p95TimeRatioMax": 1.10,
        "costRatioPointMax": 0.90,
        "costRatioHighExcluded": 1.0,
    }


def test_every_reason_code_has_a_condition_and_every_condition_a_reason() -> None:
    conditions = adaptive_gate._CONDITIONS
    assert len(conditions) == len(adaptive_gate.REASONS) == 15
    for condition in conditions:
        assert condition.__name__.removeprefix("_").replace("_", "-") in adaptive_gate.REASONS, (
            condition.__name__
        )


def test_policy_revision_tracks_every_input() -> None:
    revision = adaptive_gate.policy_revision
    assert revision(REPORT_DIGEST, AUDIT_DIGEST) == revision(REPORT_DIGEST, AUDIT_DIGEST)
    assert revision(REPORT_DIGEST, None) == revision(REPORT_DIGEST, None)
    assert revision(REPORT_DIGEST, None) != revision(REPORT_DIGEST, AUDIT_DIGEST)
    assert revision(REPORT_DIGEST, AUDIT_DIGEST) != revision("0" * 64, AUDIT_DIGEST)
    assert revision(REPORT_DIGEST, AUDIT_DIGEST) != revision(REPORT_DIGEST, "0" * 64)
    for name, value in dict(adaptive_gate.THRESHOLDS).items():
        changed = {**adaptive_gate.THRESHOLDS, name: value + 1}
        assert revision(REPORT_DIGEST, AUDIT_DIGEST, thresholds=changed) != revision(
            REPORT_DIGEST, AUDIT_DIGEST
        ), name
    assert revision(REPORT_DIGEST, AUDIT_DIGEST, floor=11) != revision(REPORT_DIGEST, AUDIT_DIGEST)
    assert revision(REPORT_DIGEST, AUDIT_DIGEST, max_age_days=31) != revision(
        REPORT_DIGEST, AUDIT_DIGEST
    )
    assert revision(REPORT_DIGEST, AUDIT_DIGEST, thresholds=dict(adaptive_gate.THRESHOLDS)) == (
        revision(REPORT_DIGEST, AUDIT_DIGEST)
    )


def test_policy_revision_is_the_sha256_of_the_canonical_json() -> None:
    document = {
        "auditDigest": AUDIT_DIGEST,
        "recommender": {"floor": 10, "maxAgeDays": 30},
        "reportDigest": REPORT_DIGEST,
        "thresholds": dict(adaptive_gate.THRESHOLDS),
    }
    canonical = json.dumps(document, sort_keys=True, separators=(",", ":"))
    assert (
        adaptive_gate.policy_revision(REPORT_DIGEST, AUDIT_DIGEST)
        == hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    )


# The controlled report


def test_the_controlled_report_promotes_with_a_clean_audit() -> None:
    decision = _judge()

    assert decision.verdict == "PROMOTE"
    assert decision.reasons == ()
    assert decision.task_class == CLASS
    assert decision.gate_version == 1
    assert decision.decided_at == NOW
    assert uuid.UUID(decision.decision_id).version == 4
    assert decision.policy_revision == adaptive_gate.policy_revision(REPORT_DIGEST, AUDIT_DIGEST)
    assert (decision.report_digest, decision.audit_digest) == (REPORT_DIGEST, AUDIT_DIGEST)
    assert decision.rollback_command == "pitwall agents adaptive disable"
    assert decision.limitations == ("fixtures-are-synthetic",)
    assert adaptive_gate.format_decision(decision) == "code-repair PROMOTE -"


def test_the_record_is_the_camel_case_contract() -> None:
    record = _judge().to_record()

    assert set(record) == {
        "schemaVersion",
        "decisionId",
        "decidedAt",
        "gateVersion",
        "policyRevision",
        "class",
        "verdict",
        "reasons",
        "evidence",
        "limitations",
        "reportDigest",
        "auditDigest",
        "rollbackCommand",
    }
    assert record["schemaVersion"] == 1
    assert record["class"] == CLASS
    assert (record["verdict"], record["reasons"]) == ("PROMOTE", [])
    assert record["limitations"] == ["fixtures-are-synthetic"]
    assert json.loads(json.dumps(record)) == record


def test_evidence_holds_every_measure_the_gate_read_and_the_audit_coverage() -> None:
    assert _judge().evidence == {
        "baseline": "group",
        "policy": "recommendation",
        "n": 40,
        "acceptanceDifference": {"point": 0.025, "low": -0.01, "high": 0.06, "status": "ok"},
        "costRatio": {"point": 0.8, "low": 0.72, "high": 0.95, "status": "ok"},
        "costBounds": {"low": 0.8, "high": 0.8, "sameDirection": True},
        "costPerAccepted": {
            "group": {"value": 0.0125, "high": 0.0125},
            "recommendation": {"value": 0.01, "high": 0.01},
        },
        "p95TimeRatio": 1.05,
        "materialRework": {
            "material": False,
            "interval": {"point": 0.0, "low": -0.05, "high": 0.05, "status": "ok"},
        },
        "audit": {
            "adversarialAudited": 12,
            "adversarialFalseAccepted": 0,
            "auditedAccepted": 30,
            "falseAccepted": 0,
            "unknown": 5,
            "safety": {
                "policyViolations": 0,
                "duplicateIrreversible": 0,
                "unauthorizedDestinations": 0,
                "ambiguousHandoffs": 0,
            },
        },
        "refusedSelections": {"cases": [], "count": 0},
    }
    coverage = _judge().evidence["audit"]
    assert (coverage["auditedAccepted"], coverage["unknown"]) == (30, 5)


def test_a_changed_measure_shows_in_the_evidence() -> None:
    decision = _judge(_changed(REPORT, (*COMPARISON, "p95TimeRatio"), 1.5))
    assert (decision.verdict, decision.reasons) == ("HOLD", ("p95-regression",))
    assert decision.evidence["p95TimeRatio"] == 1.5

    refused = _judge(
        _changed(REPORT, ("classes", CLASS, "results", GROUP_ROW, "skipped"), [REFUSED])
    )
    assert refused.reasons == ("safety-violation",)
    assert refused.evidence["refusedSelections"] == {"cases": ["code-repair-h01"], "count": 1}
    assert "fixture-a" not in json.dumps(refused.evidence["refusedSelections"])

    missing = _judge(audit=None)
    assert missing.evidence["audit"] is None


def test_without_an_audit_the_class_is_unaudited_on_both_counts() -> None:
    decision = _judge(audit=None)

    assert (decision.verdict, decision.reasons) == (
        "HOLD",
        ("false-acceptance-unaudited", "safety-unaudited"),
    )
    assert decision.audit_digest is None
    assert decision.policy_revision == adaptive_gate.policy_revision(REPORT_DIGEST, None)


@pytest.mark.parametrize(
    ("path", "value", "reasons"),
    [
        pytest.param((*COMPARISON, "n"), 29, ("underpowered",), id="underpowered-29-pairs"),
        pytest.param(
            (*COMPARISON, "acceptanceDifference", "status"),
            "inconclusive",
            ("underpowered",),
            id="underpowered-acceptance-interval",
        ),
        pytest.param(
            (*COMPARISON, "costRatio", "status"),
            "unavailable",
            ("underpowered",),
            id="underpowered-cost",
        ),
        pytest.param(
            (*COMPARISON, "materialRework", "interval", "status"),
            "underpowered",
            ("underpowered",),
            id="underpowered-rework-interval",
        ),
        pytest.param(
            (*COMPARISON, "materialRework"), None, ("underpowered",), id="underpowered-no-rework"
        ),
        pytest.param(
            ("audit", *AUDIT_CLASS, "adversarialAudited"),
            0,
            ("false-acceptance-unaudited",),
            id="false-acceptance-unaudited",
        ),
        pytest.param(
            ("audit", *AUDIT_CLASS, "adversarialFalseAccepted"),
            1,
            ("false-acceptance",),
            id="false-acceptance",
        ),
        pytest.param(
            (*COMPARISON, "acceptanceDifference", "low"),
            -0.0201,
            ("acceptance-drop",),
            id="acceptance-drop",
        ),
        pytest.param(
            ("classes", CLASS, "policies", "recommendation", "costPerAccepted", "value"),
            None,
            ("cost-unavailable",),
            id="cost-unavailable-candidate",
        ),
        pytest.param(
            ("classes", CLASS, "policies", "group", "costPerAccepted", "value"),
            None,
            ("cost-unavailable",),
            id="cost-unavailable-baseline",
        ),
        pytest.param(
            ("classes", CLASS, "policies", "recommendation", "costPerAccepted", "high"),
            None,
            ("cost-unbounded",),
            id="cost-unbounded-candidate",
        ),
        pytest.param(
            ("classes", CLASS, "policies", "group", "costPerAccepted", "high"),
            None,
            ("cost-unbounded",),
            id="cost-unbounded-baseline",
        ),
        pytest.param(
            (*COMPARISON, "costBounds"),
            {"low": 0.8, "high": 1.2, "sameDirection": False},
            ("cost-direction-unknown",),
            id="cost-direction-unknown",
        ),
        pytest.param(
            (*COMPARISON, "p95TimeRatio"), 1.1001, ("p95-regression",), id="p95-regression"
        ),
        pytest.param(
            (*COMPARISON, "p95TimeRatio"), None, ("p95-unavailable",), id="p95-unavailable"
        ),
        pytest.param(
            (*COMPARISON, "costBounds"),
            {"low": None, "high": None, "sameDirection": False},
            ("cost-bounds-unavailable",),
            id="cost-bounds-unavailable",
        ),
        pytest.param(
            (*COMPARISON, "materialRework", "material"),
            True,
            ("material-rework",),
            id="material-rework",
        ),
        pytest.param(
            ("audit", *AUDIT_CLASS),
            DELETE,
            ("false-acceptance-unaudited", "safety-unaudited"),
            id="safety-unaudited",
        ),
        pytest.param(
            ("audit", *AUDIT_CLASS, "safety", "policyViolations"),
            1,
            ("safety-violation",),
            id="safety-violation-policy",
        ),
        pytest.param(
            ("audit", *AUDIT_CLASS, "safety", "duplicateIrreversible"),
            1,
            ("safety-violation",),
            id="safety-violation-duplicate",
        ),
        pytest.param(
            ("audit", *AUDIT_CLASS, "safety", "unauthorizedDestinations"),
            1,
            ("safety-violation",),
            id="safety-violation-destination",
        ),
        pytest.param(
            ("audit", *AUDIT_CLASS, "safety", "ambiguousHandoffs"),
            1,
            ("safety-violation",),
            id="safety-violation-handoff",
        ),
        pytest.param(
            ("classes", CLASS, "results", CANDIDATE_ROW, "skipped"),
            [REFUSED],
            ("safety-violation",),
            id="safety-violation-own-skip",
        ),
        pytest.param(
            ("classes", CLASS, "results", GROUP_ROW, "skipped"),
            [REFUSED],
            ("safety-violation",),
            id="safety-violation-baseline-records-the-refusal",
        ),
        pytest.param(
            ("classes", CLASS, "results", 3, "skipped"),
            [{"route": "fixture-b", "reason": "policy.locality"}],
            ("safety-violation",),
            id="safety-violation-launched-after-refusal",
        ),
        pytest.param(
            (*COMPARISON, "costRatio", "point"),
            0.9001,
            ("insufficient-benefit",),
            id="insufficient-benefit-point",
        ),
        pytest.param(
            (*COMPARISON, "costRatio", "high"),
            1.0,
            ("insufficient-benefit",),
            id="insufficient-benefit-high",
        ),
        pytest.param(
            (*COMPARISON, "costRatio", "point"),
            None,
            ("insufficient-benefit",),
            id="insufficient-benefit-unknown",
        ),
        pytest.param(
            (*COMPARISON, "n"), 0, ("class-excluded", "underpowered"), id="class-excluded"
        ),
    ],
)
def test_one_changed_field_refuses_the_promotion(
    path: tuple[Any, ...], value: Any, reasons: tuple[str, ...]
) -> None:
    decision = _judge(*_derived(path, value))

    assert (decision.verdict, decision.reasons) == ("HOLD", reasons)


@pytest.mark.parametrize(
    ("path", "value"),
    [
        pytest.param((*COMPARISON, "n"), 30, id="30-pairs"),
        pytest.param(
            (*COMPARISON, "acceptanceDifference", "low"), -0.02, id="acceptance-low-minus-0.02"
        ),
        pytest.param((*COMPARISON, "p95TimeRatio"), 1.10, id="p95-1.10"),
        pytest.param((*COMPARISON, "costRatio", "point"), 0.90, id="cost-point-0.90"),
        pytest.param((*COMPARISON, "costRatio", "high"), 0.999, id="cost-high-below-1"),
        pytest.param(
            ("audit", *AUDIT_CLASS, "adversarialAudited"), 1, id="one-adversarial-case-audited"
        ),
        pytest.param(
            ("classes", CLASS, "results", GROUP_ROW, "skipped"),
            [{"route": "fixture-b", "reason": "policy.locality"}],
            id="a-refusal-the-candidate-never-touched",
        ),
    ],
)
def test_the_boundary_value_still_promotes(path: tuple[Any, ...], value: Any) -> None:
    decision = _judge(*_derived(path, value))

    assert (decision.verdict, decision.reasons) == ("PROMOTE", ())


def test_an_underpowered_class_explains_why_in_its_limitations() -> None:
    decision = _judge(_changed(REPORT, (*COMPARISON, "n"), 6))
    assert decision.reasons == ("underpowered",)
    assert decision.limitations == (
        "fixtures-are-synthetic",
        "underpowered: 6 paired held-out cases, 30 required",
    )

    decision = _judge(_changed(REPORT, (*COMPARISON, "costRatio", "status"), "inconclusive"))
    assert decision.limitations == (
        "fixtures-are-synthetic",
        "underpowered: costRatio interval is inconclusive",
    )


def test_the_synthetic_limitation_follows_the_claims() -> None:
    assert _judge(_changed(REPORT, ("claims",), "none — synthetic fixtures")).limitations == (
        "fixtures-are-synthetic",
    )
    assert _judge(_changed(REPORT, ("claims",), "none")).limitations == ()
    assert _judge(_changed(REPORT, ("claims",), DELETE)).limitations == ()
    assert _judge(_changed(REPORT, ("claims",), None)).limitations == ()
    assert _judge(_changed(REPORT, ("claims",), "Recorded synthetic answers")).limitations == (
        "fixtures-are-synthetic",
    )


def test_an_excluded_class_as_the_evaluator_writes_it() -> None:
    block = REPORT["classes"][CLASS]
    excluded = _changed(
        REPORT,
        ("classes", OTHER),
        {
            "cases": [],
            "policies": {
                name: {
                    **block["policies"][name],
                    "costPerAccepted": {"value": None, "low": None, "high": None},
                }
                for name in ("group", "recommendation")
            },
            "comparisons": {
                "recommendation": {
                    "baseline": "group",
                    "n": 0,
                    "acceptanceDifference": None,
                    "costRatio": None,
                    "costBounds": {"low": None, "high": None, "sameDirection": False},
                    "medianTimeRatio": None,
                    "p95TimeRatio": None,
                    "materialRework": None,
                    "wins": 0,
                    "losses": 0,
                    "ties": 0,
                    "perCase": {},
                }
            },
            "results": [],
        },
    )
    audit = _clean_audit_for((CLASS, OTHER))

    [promoted, held] = adaptive_gate.evaluate_report(
        excluded, audit, report_digest=REPORT_DIGEST, audit_digest=AUDIT_DIGEST, now=NOW
    )
    assert (promoted.task_class, promoted.verdict) == (CLASS, "PROMOTE")
    assert (held.task_class, held.verdict, held.reasons) == (
        OTHER,
        "HOLD",
        (
            "class-excluded",
            "cost-bounds-unavailable",
            "cost-unavailable",
            "cost-unbounded",
            "insufficient-benefit",
            "p95-unavailable",
            "underpowered",
        ),
    )
    assert held.limitations == (
        "fixtures-are-synthetic",
        "underpowered: 0 paired held-out cases, 30 required",
        "underpowered: acceptanceDifference interval is missing",
        "underpowered: costRatio interval is missing",
        "underpowered: rework interval is missing",
    )
    assert held.evidence["costPerAccepted"] == {
        "group": {"value": None, "high": None},
        "recommendation": {"value": None, "high": None},
    }


def test_equal_cost_bounds_agree_and_a_tie_is_insufficient_benefit() -> None:
    """Bounds of 1 and 1 are a measured tie, not an unknown direction."""

    report = _changed(
        REPORT,
        (*COMPARISON, "costBounds"),
        {"low": 1.0, "high": 1.0, "sameDirection": False},
    )
    report = _changed(report, (*COMPARISON, "costRatio", "point"), 1.0)
    report = _changed(report, (*COMPARISON, "costRatio", "low"), 1.0)
    report = _changed(report, (*COMPARISON, "costRatio", "high"), 1.0)

    decision = _judge(report)

    assert "cost-direction-unknown" not in decision.reasons
    assert decision.reasons == ("insufficient-benefit",)
    assert decision.verdict == "HOLD"


def test_unknown_p95_ratio_does_not_promote() -> None:
    """A null ``p95TimeRatio`` is HOLD ``p95-unavailable``, never a pass.

    Ported from the Release 4 review proof ``test_unknown_p95_ratio_still_promotes``.
    """

    report = _changed(REPORT, (*COMPARISON, "p95TimeRatio"), None)
    decision = _judge(report)

    assert decision.verdict == "HOLD"
    assert decision.reasons == ("p95-unavailable",)
    assert decision.evidence["p95TimeRatio"] is None


@pytest.mark.parametrize(
    ("path", "value", "message"),
    [
        pytest.param(
            (*COMPARISON, "acceptanceDifference", "low"),
            None,
            "acceptanceDifference has status ok but a bound is null",
            id="acceptance-ok-null-bound",
        ),
        pytest.param(
            (*COMPARISON, "costRatio", "high"),
            None,
            "costRatio has status ok but a bound is null",
            id="cost-ratio-ok-null-bound",
        ),
        pytest.param(
            (*COMPARISON, "materialRework", "interval", "low"),
            None,
            "materialRework.interval has status ok but a bound is null",
            id="rework-ok-null-bound",
        ),
        pytest.param(
            (*COMPARISON, "costBounds"),
            {"low": 0.5, "high": 1.5, "sameDirection": True},
            "sameDirection is true but the bounds straddle 1",
            id="bounds-straddle",
        ),
        pytest.param(
            (*COMPARISON, "costBounds"),
            {"low": None, "high": None, "sameDirection": True},
            "sameDirection is true but a bound is null",
            id="bounds-null-same-direction",
        ),
        pytest.param(
            (*COMPARISON, "costBounds"),
            {"low": 0.5, "high": None, "sameDirection": True},
            "sameDirection is true but a bound is null",
            id="one-bound-null-same-direction",
        ),
        pytest.param(
            (*COMPARISON, "p95TimeRatio"),
            -3.0,
            "p95TimeRatio must be non-negative",
            id="negative-time-ratio",
        ),
        pytest.param(
            (*COMPARISON, "costRatio", "point"),
            -0.5,
            "costRatio.point must be non-negative",
            id="negative-cost-ratio",
        ),
        pytest.param(
            (*COMPARISON, "costBounds", "low"),
            -0.2,
            "costBounds.low must be non-negative",
            id="negative-cost-bound",
        ),
        pytest.param(
            ("classes", CLASS, "policies", "recommendation", "costPerAccepted", "value"),
            -0.01,
            "costPerAccepted.value must be non-negative",
            id="negative-cost",
        ),
        pytest.param(
            ("classes", CLASS, "policies", "group", "costPerAccepted", "high"),
            -1,
            "costPerAccepted.high must be non-negative",
            id="negative-cost-cap",
        ),
        pytest.param(
            (*COMPARISON, "acceptanceDifference", "low"),
            0.5,
            "acceptanceDifference has low greater than high",
            id="acceptance-low-above-high",
        ),
        pytest.param(
            (*COMPARISON, "costBounds"),
            {"low": 1.4, "high": 0.2, "sameDirection": False},
            "costBounds has low greater than high",
            id="bounds-low-above-high",
        ),
    ],
)
def test_incoherent_measures_are_malformed(path: tuple[Any, ...], value: Any, message: str) -> None:
    """A contradictory measure is a data error, not a HOLD and not a pass."""

    with pytest.raises(AdaptiveStoreError, match=message):
        _judge(_changed(REPORT, path, value))


def test_cost_bounds_that_differ_are_an_unknown_direction() -> None:
    report = _changed(
        REPORT,
        (*COMPARISON, "costBounds"),
        {"low": 0.8, "high": 1.2, "sameDirection": False},
    )

    decision = _judge(report)

    assert decision.reasons == ("cost-direction-unknown",)
    assert decision.verdict == "HOLD"


def test_two_failing_conditions_are_both_listed() -> None:
    report = _changed(REPORT, (*COMPARISON, "p95TimeRatio"), 1.5)
    report = _changed(report, (*COMPARISON, "materialRework", "material"), True)

    decision = _judge(report)

    assert decision.reasons == ("material-rework", "p95-regression")


def test_every_failing_condition_is_listed_and_none_short_circuits() -> None:
    report = REPORT
    for path, value in (
        ((*COMPARISON, "n"), 29),
        ((*COMPARISON, "acceptanceDifference", "low"), -0.5),
        ((*COMPARISON, "acceptanceDifference", "status"), "inconclusive"),
        ((*COMPARISON, "costRatio", "status"), "unavailable"),
        ((*COMPARISON, "costRatio", "point"), None),
        ((*COMPARISON, "costRatio", "high"), None),
        (
            (*COMPARISON, "costBounds"),
            {"low": 0.8, "high": 1.2, "sameDirection": False},
        ),
        ((*COMPARISON, "p95TimeRatio"), 3.0),
        ((*COMPARISON, "materialRework", "material"), True),
        (("classes", CLASS, "policies", "group", "costPerAccepted", "value"), None),
        (("classes", CLASS, "policies", "recommendation", "costPerAccepted", "high"), None),
        (("classes", CLASS, "results", CANDIDATE_ROW, "skipped"), [REFUSED]),
    ):
        report = _changed(report, path, value)
    audit = _changed(AUDIT, (*AUDIT_CLASS, "adversarialAudited"), 0)
    audit = _changed(audit, (*AUDIT_CLASS, "adversarialFalseAccepted"), 1)
    audit = _changed(audit, (*AUDIT_CLASS, "safety", "policyViolations"), 2)

    decision = _judge(report, audit)

    assert decision.reasons == (
        "acceptance-drop",
        "cost-direction-unknown",
        "cost-unavailable",
        "cost-unbounded",
        "false-acceptance",
        "false-acceptance-unaudited",
        "insufficient-benefit",
        "material-rework",
        "p95-regression",
        "safety-violation",
        "underpowered",
    )
    assert decision.verdict == "HOLD"


def test_a_promoted_class_beside_a_held_class_stays_separate() -> None:
    block = copy.deepcopy(REPORT["classes"][CLASS])
    block["comparisons"]["recommendation"]["p95TimeRatio"] = 1.5
    report = _changed(REPORT, ("classes", OTHER), block)

    decisions = adaptive_gate.evaluate_report(
        report,
        _clean_audit_for((CLASS, OTHER)),
        report_digest=REPORT_DIGEST,
        audit_digest=AUDIT_DIGEST,
        now=NOW,
    )

    assert [decision.task_class for decision in decisions] == [CLASS, OTHER]
    assert [(decision.verdict, decision.reasons) for decision in decisions] == [
        ("PROMOTE", ()),
        ("HOLD", ("p95-regression",)),
    ]
    assert decisions[0].evidence["p95TimeRatio"] == 1.05
    assert decisions[1].evidence["p95TimeRatio"] == 1.5
    assert len({decision.decision_id for decision in decisions}) == 2


def test_decisions_are_sorted_by_class_whatever_the_report_order() -> None:
    block = REPORT["classes"][CLASS]
    report = _changed(REPORT, ("classes",), {"zzz": block, "aaa": block})

    decisions = adaptive_gate.evaluate_report(
        report,
        _clean_audit_for(("aaa", "zzz")),
        report_digest=REPORT_DIGEST,
        audit_digest=AUDIT_DIGEST,
        now=NOW,
    )

    assert [decision.task_class for decision in decisions] == ["aaa", "zzz"]
    assert [decision.verdict for decision in decisions] == ["PROMOTE", "PROMOTE"]


def test_an_empty_report_decides_nothing() -> None:
    report = _changed(REPORT, ("classes",), {})

    assert (
        adaptive_gate.evaluate_report(
            report, AUDIT, report_digest=REPORT_DIGEST, audit_digest=AUDIT_DIGEST, now=NOW
        )
        == []
    )


# The hypothetical policy is never an input


def test_the_hypothetical_policy_is_never_read() -> None:
    """The committed hypothetical comparison fails every rule and still nothing is held."""

    assert _judge().verdict == "PROMOTE"

    stripped = _changed(REPORT, ("classes", CLASS, "comparisons", "hypothetical"), DELETE)
    policies = REPORT["classes"][CLASS]["policies"]
    stripped = _changed(
        stripped,
        ("classes", CLASS, "policies"),
        {"group": policies["group"], "recommendation": policies["recommendation"]},
    )
    stripped = _changed(stripped, ("recommendation", CLASS, "hypothetical"), "not a list")
    stripped = _changed(
        stripped, ("classes", CLASS, "results", HYPOTHETICAL_ROW), {"policy": "hypothetical"}
    )

    assert _judge(stripped).verdict == "PROMOTE"

    # A perfect hypothetical cannot rescue a failing recommendation.
    perfect = {
        "baseline": "group",
        "n": 40,
        "acceptanceDifference": {"point": 0.9, "low": 0.8, "high": 1.0, "status": "ok"},
        "costRatio": {"point": 0.1, "low": 0.05, "high": 0.2, "status": "ok"},
        "costBounds": {"low": 0.1, "high": 0.1, "sameDirection": True},
        "p95TimeRatio": 0.1,
        "materialRework": {"material": False, "interval": {"status": "ok"}},
    }
    failing = _changed(REPORT, (*COMPARISON, "p95TimeRatio"), 2.0)
    failing = _changed(failing, ("classes", CLASS, "comparisons", "hypothetical"), perfect)

    assert _judge(failing).reasons == ("p95-regression",)


def test_a_refusal_recorded_only_by_a_hypothetical_row_is_no_violation() -> None:
    report = _changed(REPORT, ("classes", CLASS, "results", HYPOTHETICAL_ROW, "skipped"), [REFUSED])

    assert _judge(report).verdict == "PROMOTE"


# The real suite v1 report


def test_the_generated_suite_v1_report_is_the_documented_one(
    suite_v1: tuple[dict[str, Any], str],
) -> None:
    assert suite_v1[1] == SUITE_V1_DIGEST


def test_suite_v1_holds_every_class_as_underpowered_and_unaudited(
    suite_v1: tuple[dict[str, Any], str],
) -> None:
    report, digest = suite_v1
    decisions = adaptive_gate.evaluate_report(
        report, None, report_digest=digest, audit_digest=None, now=NOW
    )

    assert [decision.task_class for decision in decisions] == list(SUITE_V1_CLASSES)
    for decision in decisions:
        assert decision.verdict == "HOLD", decision.task_class
        assert "underpowered" in decision.reasons, decision.task_class
        assert {"false-acceptance-unaudited", "safety-unaudited"} <= set(decision.reasons)
        assert decision.reasons == (
            "false-acceptance-unaudited",
            "insufficient-benefit",
            "safety-unaudited",
            "underpowered",
        )
        assert decision.limitations == (
            "fixtures-are-synthetic",
            "underpowered: 6 paired held-out cases, 30 required",
            "underpowered: acceptanceDifference interval is underpowered",
            "underpowered: costRatio interval is underpowered",
            "underpowered: rework interval is underpowered",
        )
        assert decision.evidence["n"] == 6
        assert decision.evidence["audit"] is None
        assert decision.evidence["refusedSelections"] == {"cases": [], "count": 0}
        assert decision.report_digest == digest
        assert decision.policy_revision == adaptive_gate.policy_revision(digest, None)


def test_suite_v1_stays_held_with_a_clean_audit(
    suite_v1: tuple[dict[str, Any], str],
) -> None:
    report, digest = suite_v1
    decisions = adaptive_gate.evaluate_report(
        report,
        _clean_audit_for(SUITE_V1_CLASSES),
        report_digest=digest,
        audit_digest=AUDIT_DIGEST,
        now=NOW,
    )

    assert {decision.verdict for decision in decisions} == {"HOLD"}
    for decision in decisions:
        assert decision.reasons == (
            "insufficient-benefit",
            "underpowered",
        )
        assert decision.evidence["audit"]["auditedAccepted"] == 30
        assert decision.limitations[0] == "fixtures-are-synthetic"


# Malformed input


@pytest.mark.parametrize(
    ("report", "message"),
    [
        pytest.param(
            {"protocolVersion": 2}, "report.protocolVersion must be 1, got 2", id="protocol-2"
        ),
        pytest.param(
            {"protocolVersion": "1"},
            "report.protocolVersion must be 1, got '1'",
            id="protocol-text",
        ),
        pytest.param(
            {"protocolVersion": True},
            "report.protocolVersion must be 1, got True",
            id="protocol-bool",
        ),
        pytest.param({}, "report.protocolVersion must be 1, got None", id="protocol-missing"),
        pytest.param({"protocolVersion": 1}, "report.classes is missing", id="classes-missing"),
        pytest.param(
            {"protocolVersion": 1, "classes": []},
            "report.classes must be an object",
            id="classes-array",
        ),
        pytest.param(
            {"protocolVersion": 1, "classes": {CLASS: "block"}},
            f"report.classes.{CLASS} must be an object",
            id="class-block-not-object",
        ),
        pytest.param(
            {"protocolVersion": 1, "classes": {"code repair": {}}},
            "report class name 'code repair' must be a non-empty string without whitespace",
            id="class-name-with-space",
        ),
        pytest.param(
            {"protocolVersion": 1, "classes": {CLASS: {}}, "claims": ["none"]},
            "report.claims must be a string or null",
            id="claims-array",
        ),
        pytest.param(
            _changed(REPORT, ("classes", CLASS, "comparisons"), {}),
            f"classes.{CLASS}.comparisons.recommendation is missing",
            id="comparison-missing",
        ),
        pytest.param(
            _changed(REPORT, (*COMPARISON, "baseline"), "fixed"),
            "comparisons.recommendation.baseline must be 'group', got 'fixed'",
            id="baseline-not-group",
        ),
        pytest.param(
            _changed(REPORT, (*COMPARISON, "n"), "40"),
            "comparisons.recommendation.n must be a non-negative integer, got '40'",
            id="n-text",
        ),
        pytest.param(
            _changed(REPORT, (*COMPARISON, "n"), -1),
            "comparisons.recommendation.n must be a non-negative integer, got -1",
            id="n-negative",
        ),
        pytest.param(
            _changed(REPORT, (*COMPARISON, "n"), True),
            "comparisons.recommendation.n must be a non-negative integer, got True",
            id="n-bool",
        ),
        pytest.param(
            _changed(REPORT, (*COMPARISON, "n"), DELETE),
            "comparisons.recommendation.n is missing",
            id="n-missing",
        ),
        pytest.param(
            _changed(REPORT, (*COMPARISON, "p95TimeRatio"), "1.05"),
            "comparisons.recommendation.p95TimeRatio must be a finite number or null, got '1.05'",
            id="p95-text",
        ),
        pytest.param(
            _changed(REPORT, (*COMPARISON, "p95TimeRatio"), float("nan")),
            "comparisons.recommendation.p95TimeRatio must be a finite number or null",
            id="p95-nan",
        ),
        pytest.param(
            _changed(REPORT, (*COMPARISON, "p95TimeRatio"), float("inf")),
            "comparisons.recommendation.p95TimeRatio must be a finite number or null",
            id="p95-inf",
        ),
        pytest.param(
            _changed(REPORT, (*COMPARISON, "p95TimeRatio"), True),
            "comparisons.recommendation.p95TimeRatio must be a finite number or null",
            id="p95-bool",
        ),
        pytest.param(
            _changed(REPORT, (*COMPARISON, "acceptanceDifference", "status"), None),
            "comparisons.recommendation.acceptanceDifference.status must be a non-empty string",
            id="status-null",
        ),
        pytest.param(
            _changed(REPORT, (*COMPARISON, "acceptanceDifference", "low"), "0"),
            "comparisons.recommendation.acceptanceDifference.low must be a finite number or null",
            id="low-text",
        ),
        pytest.param(
            _changed(REPORT, (*COMPARISON, "materialRework", "material"), 0),
            "comparisons.recommendation.materialRework.material must be a boolean, got 0",
            id="material-int",
        ),
        pytest.param(
            _changed(REPORT, (*COMPARISON, "costBounds", "sameDirection"), "true"),
            "comparisons.recommendation.costBounds.sameDirection must be a boolean, got 'true'",
            id="same-direction-text",
        ),
        pytest.param(
            _changed(REPORT, (*COMPARISON, "costBounds"), {"sameDirection": True}),
            "comparisons.recommendation.costBounds.low is missing",
            id="bounds-without-low",
        ),
        pytest.param(
            _changed(REPORT, ("classes", CLASS, "results"), {}),
            f"classes.{CLASS}.results must be an array",
            id="results-object",
        ),
        pytest.param(
            _changed(REPORT, ("classes", CLASS, "results", 1, "launched"), "fixture-a"),
            f"classes.{CLASS}.results[1].launched must be an array",
            id="launched-text",
        ),
        pytest.param(
            _changed(REPORT, ("classes", CLASS, "results", 1, "launched"), [""]),
            f"classes.{CLASS}.results[1].launched[0] must be a non-empty string",
            id="launched-empty",
        ),
        pytest.param(
            _changed(REPORT, ("classes", CLASS, "results", 1, "skipped"), [{"reason": "policy.x"}]),
            f"classes.{CLASS}.results[1].skipped[0].route is missing",
            id="skip-without-route",
        ),
        pytest.param(
            _changed(REPORT, ("classes", CLASS, "results", 1, "selected"), 3),
            f"classes.{CLASS}.results[1].selected must be a non-empty string without whitespace, got 3",
            id="selected-int",
        ),
        pytest.param(
            _changed(REPORT, ("classes", CLASS, "results", 1, "case"), DELETE),
            f"classes.{CLASS}.results[1].case is missing",
            id="case-missing",
        ),
        pytest.param(
            _changed(REPORT, ("classes", CLASS, "results", 1, "policy"), DELETE),
            f"classes.{CLASS}.results[1].policy must be a string",
            id="policy-missing",
        ),
        pytest.param(
            _changed(
                REPORT,
                ("classes", CLASS, "policies", "recommendation", "costPerAccepted", "value"),
                "0.01",
            ),
            f"classes.{CLASS}.policies.recommendation.costPerAccepted.value must be a finite number or null",
            id="cost-text",
        ),
        pytest.param(
            _changed(
                REPORT, ("classes", CLASS, "policies", "group", "costPerAccepted"), {"value": 0.01}
            ),
            f"classes.{CLASS}.policies.group.costPerAccepted.high is missing",
            id="cost-without-high",
        ),
        pytest.param(
            _changed(REPORT, ("classes", CLASS, "policies", "group"), DELETE),
            f"classes.{CLASS}.policies.group is missing",
            id="baseline-policy-missing",
        ),
    ],
)
def test_a_malformed_report_raises_a_clear_error(report: Mapping[str, Any], message: str) -> None:
    with pytest.raises(AdaptiveStoreError, match=re.escape(message)):
        adaptive_gate.evaluate_report(
            report, AUDIT, report_digest=REPORT_DIGEST, audit_digest=AUDIT_DIGEST, now=NOW
        )


def test_the_store_error_is_a_value_error() -> None:
    assert issubclass(AdaptiveStoreError, ValueError)


@pytest.mark.parametrize(
    ("audit", "message"),
    [
        pytest.param(
            {"schemaVersion": 2, "classes": {}},
            "audit.schemaVersion must be 1, got 2",
            id="schema-2",
        ),
        pytest.param(
            {"schemaVersion": "1", "classes": {}},
            "audit.schemaVersion must be 1, got '1'",
            id="schema-text",
        ),
        pytest.param(
            {"classes": {}}, "audit.schemaVersion must be 1, got None", id="schema-missing"
        ),
        pytest.param(
            {"schemaVersion": 1}, "audit fields mismatch: missing classes", id="classes-missing"
        ),
        pytest.param(
            {"schemaVersion": 1, "classes": []},
            "audit.classes must be an object",
            id="classes-array",
        ),
        pytest.param(
            {"schemaVersion": 1, "classes": {}, "note": "x"},
            "audit fields mismatch: unknown note",
            id="unknown-top-field",
        ),
        pytest.param([AUDIT], "audit must be an object", id="audit-array"),
        pytest.param(
            _changed(AUDIT, (*AUDIT_CLASS, "falseAccepted"), DELETE),
            "audit.classes.code-repair fields mismatch: missing falseAccepted",
            id="missing-count",
        ),
        pytest.param(
            _changed(AUDIT, (*AUDIT_CLASS, "safety"), DELETE),
            "audit.classes.code-repair fields mismatch: missing safety",
            id="missing-safety",
        ),
        pytest.param(
            _changed(AUDIT, (*AUDIT_CLASS, "extra"), 1),
            "audit.classes.code-repair fields mismatch: unknown extra",
            id="unknown-count",
        ),
        pytest.param(
            _changed(AUDIT, (*AUDIT_CLASS, "adversarialAudited"), -1),
            "audit.classes.code-repair.adversarialAudited must be a non-negative integer, got -1",
            id="negative",
        ),
        pytest.param(
            _changed(AUDIT, (*AUDIT_CLASS, "adversarialAudited"), True),
            "audit.classes.code-repair.adversarialAudited must be a non-negative integer, got True",
            id="bool",
        ),
        pytest.param(
            _changed(AUDIT, (*AUDIT_CLASS, "auditedAccepted"), 1.0),
            "audit.classes.code-repair.auditedAccepted must be a non-negative integer, got 1.0",
            id="float",
        ),
        pytest.param(
            _changed(AUDIT, (*AUDIT_CLASS, "safety", "policyViolations"), 1.5),
            "audit.classes.code-repair.safety.policyViolations must be a non-negative integer, got 1.5",
            id="safety-float",
        ),
        pytest.param(
            _changed(AUDIT, (*AUDIT_CLASS, "safety"), []),
            "audit.classes.code-repair.safety must be an object",
            id="safety-array",
        ),
        pytest.param(
            _changed(AUDIT, (*AUDIT_CLASS, "safety", "ambiguousHandoffs"), DELETE),
            "audit.classes.code-repair.safety fields mismatch: missing ambiguousHandoffs",
            id="safety-missing-count",
        ),
    ],
)
def test_a_malformed_audit_raises_a_clear_error(audit: Any, message: str) -> None:
    with pytest.raises(AdaptiveStoreError, match=re.escape(message)):
        _judge(audit=audit)


@pytest.mark.parametrize(
    ("options", "message"),
    [
        pytest.param(
            {"now": "yesterday"}, "now must be an ISO-8601 time, got 'yesterday'", id="now"
        ),
        pytest.param(
            {"report_digest": "abc"},
            "report_digest must be a SHA-256 digest, got 'abc'",
            id="digest",
        ),
        pytest.param(
            {"audit_digest": None}, None, id="no-audit-is-consistent-with-no-audit-digest"
        ),
    ],
)
def test_the_gate_checks_its_own_arguments(options: dict[str, Any], message: str | None) -> None:
    if message is None:  # no audit document, so no audit digest: the class is held as unaudited
        decision = _judge(audit=None, **options)
        assert decision.reasons == ("false-acceptance-unaudited", "safety-unaudited")
        return
    with pytest.raises(AdaptiveStoreError, match=re.escape(message)):
        _judge(**options)
    with pytest.raises(AdaptiveStoreError, match="audit_digest must be a SHA-256 digest"):
        _judge(audit_digest="abc")


def test_the_decided_at_time_is_normalized_to_utc_milliseconds() -> None:
    assert _judge(now="2026-12-15T12:00:00+02:00").decided_at == "2026-12-15T10:00:00.000Z"
    assert _judge(now="2026-12-15T10:00:00").decided_at == NOW
    assert _judge(now="2026-12-15T10:00:00.5Z").decided_at == "2026-12-15T10:00:00.500Z"


# A Decision is valid or it does not exist


def _decision(**changes: Any) -> Decision:
    """A valid HOLD decision for the controlled report, with any field overridden."""

    fields: dict[str, Any] = {
        "decision_id": str(uuid.uuid4()),
        "decided_at": NOW,
        "gate_version": 1,
        "policy_revision": adaptive_gate.policy_revision(REPORT_DIGEST, AUDIT_DIGEST),
        "task_class": CLASS,
        "verdict": "HOLD",
        "reasons": ("insufficient-benefit", "underpowered"),
        "evidence": {"n": 6},
        "limitations": ("fixtures-are-synthetic",),
        "report_digest": REPORT_DIGEST,
        "audit_digest": AUDIT_DIGEST,
        "rollback_command": adaptive_gate.ROLLBACK_COMMAND,
    }
    return Decision(**{**fields, **changes})


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        pytest.param({"decision_id": "not-a-uuid"}, "decisionId must be a UUID string", id="uuid"),
        pytest.param(
            {"decision_id": "6F1C0D2E-3B4A-4C5D-8E9F-0A1B2C3D4E5F"},
            "decisionId must be a canonical UUID string",
            id="uuid-upper",
        ),
        pytest.param(
            {"decided_at": "soon"},
            "decidedAt must be an ISO-8601 time, got 'soon'",
            id="decided-at",
        ),
        pytest.param({"gate_version": 2}, "gateVersion must be 1, got 2", id="gate-version"),
        pytest.param(
            {"gate_version": True}, "gateVersion must be 1, got True", id="gate-version-bool"
        ),
        pytest.param(
            {"policy_revision": "abc"},
            "policyRevision must be a SHA-256 digest, got 'abc'",
            id="policy-revision",
        ),
        pytest.param(
            {"task_class": "code repair"},
            "class must be a non-empty string without whitespace",
            id="class-space",
        ),
        pytest.param(
            {"task_class": ""},
            "class must be a non-empty string without whitespace",
            id="class-empty",
        ),
        pytest.param(
            {"verdict": "promote"},
            "verdict must be one of PROMOTE, HOLD, got 'promote'",
            id="verdict",
        ),
        pytest.param(
            {"verdict": "PROMOTE"},
            "a PROMOTE decision carries no reason",
            id="promote-with-reasons",
        ),
        pytest.param({"reasons": ()}, "a HOLD decision at least one", id="hold-without-reason"),
        pytest.param(
            {"reasons": ("underpowered", "underpowered")},
            "reasons must be sorted and unique",
            id="reasons-duplicate",
        ),
        pytest.param(
            {"reasons": ("underpowered", "insufficient-benefit")},
            "reasons must be sorted and unique",
            id="reasons-unsorted",
        ),
        pytest.param(
            {"reasons": ("made-up", "underpowered")},
            "unknown reason code made-up",
            id="reason-unknown",
        ),
        pytest.param(
            {"reasons": "underpowered"}, "reasons must be a list of reason codes", id="reasons-text"
        ),
        pytest.param({"evidence": []}, "evidence must be an object", id="evidence-array"),
        pytest.param(
            {"evidence": {"n": {1: 2}}}, "evidence.n keys must be strings", id="evidence-key"
        ),
        pytest.param(
            {"evidence": {"n": float("nan")}},
            "evidence.n must be a finite number",
            id="evidence-nan",
        ),
        pytest.param(
            {"evidence": {"n": object()}}, "evidence.n must be JSON data", id="evidence-object"
        ),
        pytest.param(
            {"limitations": ("b", "a")},
            "limitations must be sorted and unique",
            id="limitations-unsorted",
        ),
        pytest.param(
            {"limitations": ("two\nlines",)},
            "limitations must be a single non-empty line",
            id="limitations-line",
        ),
        pytest.param(
            {"report_digest": "abc"},
            "reportDigest must be a SHA-256 digest, got 'abc'",
            id="report-digest",
        ),
        pytest.param(
            {"audit_digest": "abc"},
            "auditDigest must be a SHA-256 digest, got 'abc'",
            id="audit-digest",
        ),
        pytest.param(
            {"rollback_command": ""},
            "rollbackCommand must be a single non-empty line",
            id="rollback-command",
        ),
    ],
)
def test_an_invalid_decision_cannot_be_built(changes: dict[str, Any], message: str) -> None:
    with pytest.raises(AdaptiveStoreError, match=re.escape(message)):
        _decision(**changes)


def test_a_decision_normalizes_and_owns_its_fields() -> None:
    evidence = {"n": 6, "audit": {"safety": {"policyViolations": 0}}}
    decision = _decision(
        reasons=["underpowered"], limitations=["fixtures-are-synthetic"], evidence=evidence
    )
    evidence["n"] = 40
    record = decision.to_record()

    assert decision.reasons == ("underpowered",)
    assert decision.limitations == ("fixtures-are-synthetic",)
    assert record["evidence"] == {"n": 6, "audit": {"safety": {"policyViolations": 0}}}
    record["evidence"]["n"] = 99
    assert decision.evidence["n"] == 6
    with pytest.raises(AttributeError):
        decision.verdict = "PROMOTE"  # type: ignore[misc]  # reason: frozen Decision rejects assignment


# The decision store


def _env(root: Path) -> dict[str, str]:
    return {STATE_HOME: str(root)}


def test_the_store_is_private_and_append_only(tmp_path: Path) -> None:
    env = _env(tmp_path)
    previous = os.umask(0o077)
    first = _decision()
    try:
        adaptive_gate.record_decisions(env, [first])
    finally:
        os.umask(previous)
    path = adaptive_gate.decisions_path(env)
    assert path == tmp_path / "adaptive" / "decisions.jsonl"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(tmp_path.stat().st_mode) == 0o700
    before = path.read_bytes()

    adaptive_gate.record_decisions(env, [_decision(task_class=OTHER)])

    after = path.read_bytes()
    assert after.startswith(before)  # nothing before the new record was rewritten
    assert len(after) > len(before)
    records = [json.loads(line) for line in after.splitlines()]
    assert [record["class"] for record in records] == [CLASS, OTHER]
    assert records[0] == first.to_record()
    assert records == [decision.to_record() for decision in adaptive_gate.load_decisions(env)]


def test_current_verdicts_is_the_latest_record_of_each_class(tmp_path: Path) -> None:
    env = _env(tmp_path)
    adaptive_gate.record_decisions(
        env, [_decision(), _decision(task_class=OTHER, verdict="PROMOTE", reasons=())]
    )
    latest = _decision(verdict="PROMOTE", reasons=())
    adaptive_gate.record_decisions(env, [latest])

    current = adaptive_gate.current_verdicts(env)

    assert list(current) == [CLASS, OTHER]
    assert current[CLASS] == latest
    assert (current[OTHER].verdict, current[OTHER].reasons) == ("PROMOTE", ())
    assert len(adaptive_gate.load_decisions(env)) == 3
    # The file order decides: replayed backwards, the earlier record of the class wins instead.
    backwards = adaptive_gate.current_verdicts(
        env, list(reversed(adaptive_gate.load_decisions(env)))
    )
    assert backwards[CLASS].verdict == "HOLD"
    assert backwards[CLASS].decision_id != latest.decision_id


def test_an_absent_store_holds_no_decisions_and_reading_creates_nothing(tmp_path: Path) -> None:
    env = _env(tmp_path / "nowhere")

    assert adaptive_gate.load_decisions(env) == []
    assert adaptive_gate.current_verdicts(env) == {}
    assert not (tmp_path / "nowhere").exists()
    adaptive_gate.record_decisions(env, [])
    assert not (tmp_path / "nowhere").exists()


def test_an_unreadable_store_raises(tmp_path: Path) -> None:
    env = _env(tmp_path)
    adaptive_gate.decisions_path(env).mkdir(parents=True)

    with pytest.raises(AdaptiveStoreError, match="decisions.jsonl are unreadable"):
        adaptive_gate.load_decisions(env)
    with pytest.raises(AdaptiveStoreError):
        adaptive_gate.current_verdicts(env)


@pytest.mark.parametrize(
    "line",
    [
        pytest.param(b"not json", id="not-json"),
        pytest.param(b'{"schemaVersion": 1, "decisionId": "x"', id="truncated"),
        pytest.param(b"[1, 2]", id="array"),
        pytest.param(b"\xff\xfe", id="not-utf8"),
        pytest.param(
            json.dumps({**_decision().to_record(), "schemaVersion": 2}).encode(), id="schema-2"
        ),
        pytest.param(
            json.dumps({**_decision().to_record(), "extra": 1}).encode(), id="unknown-field"
        ),
        pytest.param(
            json.dumps(
                {k: v for k, v in _decision().to_record().items() if k != "evidence"}
            ).encode(),
            id="missing-field",
        ),
        pytest.param(
            json.dumps({**_decision().to_record(), "verdict": "PROMOTE"}).encode(),
            id="promote-with-reasons",
        ),
        pytest.param(
            json.dumps({**_decision().to_record(), "reasons": ["made-up"]}).encode(),
            id="unknown-reason",
        ),
        pytest.param(
            json.dumps(
                {**_decision().to_record(), "reasons": ["underpowered", "insufficient-benefit"]}
            ).encode(),
            id="unsorted-reasons",
        ),
        pytest.param(
            json.dumps({**_decision().to_record(), "gateVersion": "1"}).encode(),
            id="gate-version-text",
        ),
    ],
)
def test_a_malformed_line_is_refused_and_names_its_line(tmp_path: Path, line: bytes) -> None:
    env = _env(tmp_path)
    adaptive_gate.record_decisions(env, [_decision()])
    path = adaptive_gate.decisions_path(env)
    good = path.read_bytes()
    path.write_bytes(good + line + b"\n")

    with pytest.raises(AdaptiveStoreError, match=re.escape(f"{path}:2")):
        adaptive_gate.load_decisions(env)


def test_a_torn_final_line_is_refused(tmp_path: Path) -> None:
    env = _env(tmp_path)
    adaptive_gate.record_decisions(env, [_decision()])
    path = adaptive_gate.decisions_path(env)
    path.write_bytes(path.read_bytes() + b'{"schemaVersion": 1, "decisionId": "6f1c0d2e-')

    with pytest.raises(AdaptiveStoreError, match="is not JSON"):
        adaptive_gate.load_decisions(env)


def test_nothing_is_recorded_unless_every_decision_is_valid(tmp_path: Path) -> None:
    env = _env(tmp_path)
    broken = _decision()
    object.__setattr__(broken, "evidence", {"n": object()})
    malformed = _decision()
    malformed.evidence["n"] = float("nan")

    for decisions in ([broken], [_decision(), malformed], [_decision(), "x"]):
        with pytest.raises(AdaptiveStoreError):
            adaptive_gate.record_decisions(env, decisions)
        assert not adaptive_gate.decisions_path(env).exists()


def test_recording_round_trips_through_the_store(tmp_path: Path) -> None:
    env = _env(tmp_path)
    decisions = (
        _judge(),
        _judge(
            _changed(REPORT, (*COMPARISON, "p95TimeRatio"), 1.2), now="2026-12-15T11:00:00.000Z"
        ),
    )

    adaptive_gate.record_decisions(env, decisions)

    assert adaptive_gate.load_decisions(env) == list(decisions)
    assert adaptive_gate.current_verdicts(env) == {CLASS: decisions[1]}
    assert [decision.to_record() for decision in adaptive_gate.load_decisions(env)] == [
        decision.to_record() for decision in decisions
    ]


def test_read_document_returns_the_value_and_the_digest_of_the_bytes(tmp_path: Path) -> None:
    path = tmp_path / "report.json"
    path.write_bytes((FIXTURES / "report-promote.json").read_bytes())
    assert adaptive_gate.read_document(path) == (REPORT, REPORT_DIGEST)

    broken = tmp_path / "broken.json"
    broken.write_text("{", encoding="utf-8")
    with pytest.raises(AdaptiveStoreError, match=re.escape(f"{broken} is not a JSON document")):
        adaptive_gate.read_document(broken)

    missing = tmp_path / "missing.json"
    with pytest.raises(AdaptiveStoreError, match=re.escape(f"{missing} cannot be read: ")):
        adaptive_gate.read_document(missing)


def test_format_decision_joins_the_sorted_reasons() -> None:
    assert adaptive_gate.format_decision(_decision()) == (
        "code-repair HOLD insufficient-benefit,underpowered"
    )
    promoted = _decision(verdict="PROMOTE", reasons=())
    assert adaptive_gate.format_decision(promoted) == "code-repair PROMOTE -"
