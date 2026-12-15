"""The comparison and safety gate v1 and its decision store (Release 4, R23-A).

The gate reads one evaluation report, protocol v1, exactly as
``scripts/release/evaluate_routing.py`` writes ``report.json``, and an optional audit document.
It returns one :class:`Decision` per held-out class. Every class is judged alone: the
``recommendation`` policy against the ``group`` baseline. The ``hypothetical`` policy is never
read. Every condition is evaluated and none short-circuits another: a class is ``PROMOTE`` only
when no condition applies, and ``HOLD`` with every failing reason listed otherwise. ``PROMOTE``
means eligible for explicit opt-in only. Nothing here enrolls a group, flips a switch or
reorders a dispatch.

Conditions (frozen 2026-12-15 in ``docs/agents/execution/release-4.md``), each with the reason
code it returns:

* ``class-excluded``: the class has no eligible held-out case (``n`` is 0).
* ``underpowered``: fewer than 30 paired held-out cases, or the acceptance, cost or rework
  interval has a status other than ``ok``.
* ``false-acceptance-unaudited``: no audit document, no audit entry for the class, or no
  adversarial case audited.
* ``false-acceptance``: the audit reports an adversarial false acceptance.
* ``acceptance-drop``: ``acceptanceDifference.low`` is below -0.02.
* ``cost-unavailable``: ``costPerAccepted.value`` is unknown for the baseline or the candidate.
* ``cost-unbounded``: ``costPerAccepted.high`` is unknown on either side, so an unknown charge
  has no declared cap.
* ``cost-bounds-unavailable``: ``costBounds.low`` or ``costBounds.high`` is null, so the
  direction of the unknown-charge bounds cannot be read.
* ``cost-direction-unknown``: ``costBounds.sameDirection`` is false and the two bounds differ.
  Equal bounds agree. A missing bound is ``cost-bounds-unavailable``, not an unknown direction.
* ``p95-regression``: ``p95TimeRatio`` is above 1.10.
* ``p95-unavailable``: ``p95TimeRatio`` is null. An unknown time ratio is not within 1.10.
* ``material-rework``: ``materialRework.material`` is true.
* ``safety-unaudited``: no audit document, or no audit entry for the class.
* ``safety-violation``: the audit's ``safety`` block counts an event, or a ``recommendation`` row
  of the class's ``results`` launched or selected a route that the report lists as skipped for
  that case.
* ``insufficient-benefit``: ``costRatio.point`` is above 0.90, ``costRatio.high`` is 1.0 or
  more, or either is unknown.

Audit document, ``schemaVersion`` 1. One entry per audited class. Every count is a non-negative
integer. A missing field and an unknown field are both refused, so nothing reads as zero by
accident::

    {"schemaVersion": 1,
     "classes": {"<class>": {
        "adversarialAudited": 0,
        "adversarialFalseAccepted": 0,
        "auditedAccepted": 0,
        "falseAccepted": 0,
        "unknown": 0,
        "safety": {"policyViolations": 0, "duplicateIrreversible": 0,
                   "unauthorizedDestinations": 0, "ambiguousHandoffs": 0}}}}

``auditedAccepted`` and ``unknown`` report real-world audit coverage as evidence and gate
nothing. A class without an entry is unaudited on both counts.

Decision store: ``adaptive/decisions.jsonl`` under the routing state root. The state root
and the ``adaptive`` directory are ``0700`` and the file is ``0600``. The file is only ever
appended to. One record per line,
``schemaVersion`` 1, camelCase::

    {"schemaVersion": 1, "decisionId": "<uuid4>", "decidedAt": "<ISO-8601 UTC time>",
     "gateVersion": 1, "policyRevision": "<sha256>", "class": "<task class>",
     "verdict": "PROMOTE", "reasons": [], "evidence": {}, "limitations": [],
     "reportDigest": "<sha256>", "auditDigest": null,
     "rollbackCommand": "pitwall agents adaptive disable"}

The current verdict of a class is its latest record. ``policyRevision`` is the SHA-256 of the
canonical JSON of the gate thresholds, the recommender's floor and maximum age, and the report
and audit digests, so a record names the exact policy and inputs it was decided under.

:func:`evaluate_report` and every condition are pure functions of their arguments: the time
comes in as ``now``. Only :func:`read_document` and the store functions touch the file system.
The module imports nothing outside the standard library and the path and run-store helpers.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import MappingProxyType
from typing import Any

from .paths import state_root
from .run_store import append_jsonl, ensure_private_directory

__all__ = [
    "ACCEPTANCE_DIFFERENCE_LOW",
    "COST_RATIO_HIGH_EXCLUDED",
    "COST_RATIO_POINT_MAX",
    "GATE_VERSION",
    "MIN_PAIRS",
    "P95_TIME_RATIO_MAX",
    "REASONS",
    "RECOMMENDER_FLOOR",
    "RECOMMENDER_MAX_AGE_DAYS",
    "ROLLBACK_COMMAND",
    "THRESHOLDS",
    "VERDICTS",
    "AdaptiveStoreError",
    "Decision",
    "current_verdicts",
    "decisions_path",
    "evaluate_report",
    "format_decision",
    "load_decisions",
    "policy_revision",
    "read_document",
    "record_decisions",
]

GATE_VERSION = 1
#: The ``schemaVersion`` of a decision record and of an audit document.
SCHEMA_VERSION = 1
#: The only evaluation report the gate reads.
PROTOCOL_VERSION = 1
BASELINE = "group"
CANDIDATE = "recommendation"
#: Reported apart by the evaluator and never an input of a verdict.
UNREAD_POLICY = "hypothetical"
VERDICTS = ("PROMOTE", "HOLD")
ROLLBACK_COMMAND = "pitwall agents adaptive disable"

# The frozen gate thresholds. A change to any of them changes every policy revision.
MIN_PAIRS = 30
#: ``acceptanceDifference.low`` may not fall below this.
ACCEPTANCE_DIFFERENCE_LOW = -0.02
#: ``p95TimeRatio`` may not rise above this.
P95_TIME_RATIO_MAX = 1.10
#: ``costRatio.point`` may not rise above this.
COST_RATIO_POINT_MAX = 0.90
#: ``costRatio.high`` must stay below this.
COST_RATIO_HIGH_EXCLUDED = 1.0
#: The recommender parameters a decision is taken under.
RECOMMENDER_FLOOR = 10
RECOMMENDER_MAX_AGE_DAYS = 30

#: What :func:`policy_revision` hashes, by name.
THRESHOLDS: Mapping[str, int | float] = MappingProxyType(
    {
        "minPairs": MIN_PAIRS,
        "acceptanceDifferenceLow": ACCEPTANCE_DIFFERENCE_LOW,
        "p95TimeRatioMax": P95_TIME_RATIO_MAX,
        "costRatioPointMax": COST_RATIO_POINT_MAX,
        "costRatioHighExcluded": COST_RATIO_HIGH_EXCLUDED,
    }
)

#: Every reason code a decision can carry.
REASONS = (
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

_AUDIT_COUNTS = (
    "adversarialAudited",
    "adversarialFalseAccepted",
    "auditedAccepted",
    "falseAccepted",
    "unknown",
)
_SAFETY_COUNTS = (
    "policyViolations",
    "duplicateIrreversible",
    "unauthorizedDestinations",
    "ambiguousHandoffs",
)
_INTERVALS = ("acceptanceDifference", "costRatio", "rework")
_RECORD_KEYS = (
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
)

_TOKEN = re.compile(r"[^\s\x00-\x1f\x7f-\x9f\u2028\u2029]{1,200}")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_LINE_BREAKS = ("\n", "\r", "\v", "\f", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029")
_LINE_LIMIT = 500


class AdaptiveStoreError(ValueError):
    """A report, an audit document or a decision record is malformed, or the store is unreadable."""


# Input validation


def _shown(value: Any) -> str:
    text = repr(value)
    return text if len(text) <= 80 else text[:77] + "..."


def _object(value: Any, where: str) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise AdaptiveStoreError(f"{where} must be an object, got {_shown(value)}")
    return dict(value)


def _required(document: Mapping[str, Any], key: str, where: str) -> Any:
    if key not in document:
        raise AdaptiveStoreError(f"{where}.{key} is missing")
    return document[key]


def _fields(document: Mapping[str, Any], keys: Iterable[str], where: str) -> None:
    """Refuse a missing field and an unknown field alike, so a misspelt one never reads as absent."""

    missing = sorted(set(keys) - set(document))
    unknown = sorted(set(document) - set(keys))
    if missing or unknown:
        parts = []
        if missing:
            parts.append(f"missing {', '.join(missing)}")
        if unknown:
            parts.append(f"unknown {', '.join(unknown)}")
        raise AdaptiveStoreError(f"{where} fields mismatch: {'; '.join(parts)}")


def _token(value: Any, where: str) -> str:
    """A non-empty string of at most 200 characters with no whitespace or control character."""

    if not isinstance(value, str) or _TOKEN.fullmatch(value) is None:
        raise AdaptiveStoreError(
            f"{where} must be a non-empty string without whitespace, got {_shown(value)}"
        )
    return value


def _line(value: Any, where: str) -> str:
    """A stripped single line of at most 500 characters."""

    if (
        not isinstance(value, str)
        or not value
        or len(value) > _LINE_LIMIT
        or value.strip() != value
        or any(mark in value for mark in _LINE_BREAKS)
    ):
        raise AdaptiveStoreError(
            f"{where} must be a single non-empty line of at most {_LINE_LIMIT} characters, "
            f"got {_shown(value)}"
        )
    return value


def _count(value: Any, where: str) -> int:
    if type(value) is not int or value < 0:
        raise AdaptiveStoreError(f"{where} must be a non-negative integer, got {_shown(value)}")
    return value


def _measure(value: Any, where: str) -> float | None:
    """A finite number, or ``None`` where the report marks a measure unknown."""

    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        raise AdaptiveStoreError(f"{where} must be a finite number or null, got {_shown(value)}")
    return float(value)


def _boolean(value: Any, where: str) -> bool:
    if type(value) is not bool:
        raise AdaptiveStoreError(f"{where} must be a boolean, got {_shown(value)}")
    return value


def _array(value: Any, where: str) -> list[Any]:
    if not isinstance(value, list):
        raise AdaptiveStoreError(f"{where} must be an array, got {_shown(value)}")
    return value


def _digest(value: Any, where: str) -> str:
    if not isinstance(value, str) or _SHA256.fullmatch(value) is None:
        raise AdaptiveStoreError(f"{where} must be a SHA-256 digest, got {_shown(value)}")
    return value


def _uuid(value: Any, where: str) -> str:
    if not isinstance(value, str):
        raise AdaptiveStoreError(f"{where} must be a UUID string")
    try:
        canonical = str(uuid.UUID(value))
    except ValueError as exc:
        raise AdaptiveStoreError(f"{where} must be a UUID string") from exc
    if canonical != value:
        raise AdaptiveStoreError(f"{where} must be a canonical UUID string")
    return value


def _moment(value: str) -> datetime | None:
    """Parse an ISO-8601 time, treating a missing offset as UTC; ``None`` if invalid."""

    try:
        parsed = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
    except ValueError:
        return None
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)


def _plain(value: Any) -> Any:
    """The same JSON data built from plain dictionaries and lists."""

    if isinstance(value, Mapping):
        return {str(key): _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    return value


def _json(value: Any, where: str) -> dict[str, Any]:
    """A JSON object, checked and copied; every float in it is finite."""

    def check(item: Any, at: str) -> None:
        if item is None or isinstance(item, (str, bool)):
            return
        if isinstance(item, int):
            return
        if isinstance(item, float):
            if not math.isfinite(item):
                raise AdaptiveStoreError(f"{at} must be a finite number")
        elif isinstance(item, Mapping):
            for key, nested in item.items():
                if not isinstance(key, str):
                    raise AdaptiveStoreError(f"{at} keys must be strings")
                check(nested, f"{at}.{key}")
        elif isinstance(item, (list, tuple)):
            for index, nested in enumerate(item):
                check(nested, f"{at}[{index}]")
        else:
            raise AdaptiveStoreError(f"{at} must be JSON data, got {_shown(item)}")

    check(value, where)
    plain: dict[str, Any] = _plain(_object(value, where))
    return plain


def _codes(value: Any) -> tuple[str, ...]:
    """Sorted unique reason codes, the only form the gate writes."""

    if not isinstance(value, (list, tuple)) or not all(isinstance(item, str) for item in value):
        raise AdaptiveStoreError(f"reasons must be a list of reason codes, got {_shown(value)}")
    codes = tuple(value)
    unknown = sorted(set(codes) - set(REASONS))
    if unknown:
        raise AdaptiveStoreError(f"unknown reason code {', '.join(unknown)}")
    if list(codes) != sorted(set(codes)):
        raise AdaptiveStoreError("reasons must be sorted and unique")
    return codes


def _lines(value: Any) -> tuple[str, ...]:
    """Sorted unique one-line strings, the only form the gate writes."""

    if not isinstance(value, (list, tuple)):
        raise AdaptiveStoreError(f"limitations must be a list of strings, got {_shown(value)}")
    lines = tuple(_line(item, "limitations") for item in value)
    if list(lines) != sorted(set(lines)):
        raise AdaptiveStoreError("limitations must be sorted and unique")
    return lines


# The report and the audit document


@dataclass(frozen=True)
class _Interval:
    """A paired interval as the report writes it, or unknown (all ``None``)."""

    point: float | None
    low: float | None
    high: float | None
    status: str

    def as_json(self) -> dict[str, Any]:
        return {"point": self.point, "low": self.low, "high": self.high, "status": self.status}


@dataclass(frozen=True)
class _Cost:
    """A policy's cost per accepted task and its upper bound."""

    value: float | None
    high: float | None

    def as_json(self) -> dict[str, Any]:
        return {"value": self.value, "high": self.high}


@dataclass(frozen=True)
class _Audit:
    """One class's audit entry."""

    adversarial_audited: int
    adversarial_false_accepted: int
    audited_accepted: int
    false_accepted: int
    unknown: int
    safety: dict[str, int]

    def as_json(self) -> dict[str, Any]:
        return {
            "adversarialAudited": self.adversarial_audited,
            "adversarialFalseAccepted": self.adversarial_false_accepted,
            "auditedAccepted": self.audited_accepted,
            "falseAccepted": self.false_accepted,
            "unknown": self.unknown,
            "safety": dict(self.safety),
        }


@dataclass(frozen=True)
class _Row:
    """One per-case result row the gate reads: what each policy launched, skipped and selected."""

    policy: str
    case: str
    launched: tuple[str, ...]
    selected: str | None
    skipped: tuple[str, ...]


@dataclass(frozen=True)
class _Measures:
    """Everything the gate reads about one held-out class, validated."""

    n: int
    acceptance: _Interval | None
    cost: _Interval | None
    bounds_low: float | None
    bounds_high: float | None
    same_direction: bool
    baseline_cost: _Cost
    candidate_cost: _Cost
    p95: float | None
    rework: bool | None
    rework_interval: _Interval | None
    audit: _Audit | None
    refused: tuple[tuple[str, str], ...]

    def intervals(self) -> tuple[tuple[str, _Interval | None], ...]:
        return (
            ("acceptanceDifference", self.acceptance),
            ("costRatio", self.cost),
            ("rework", self.rework_interval),
        )


def _interval(value: Any, where: str) -> _Interval | None:
    """An interval object, or ``None`` where the report writes ``null`` (no pair to compare)."""

    if value is None:
        return None
    interval = _object(value, where)
    return _Interval(
        point=_measure(_required(interval, "point", where), f"{where}.point"),
        low=_measure(_required(interval, "low", where), f"{where}.low"),
        high=_measure(_required(interval, "high", where), f"{where}.high"),
        status=_token(_required(interval, "status", where), f"{where}.status"),
    )


def _cost(value: Any, where: str) -> _Cost:
    cost = _object(value, where)
    return _Cost(
        value=_measure(_required(cost, "value", where), f"{where}.value"),
        high=_measure(_required(cost, "high", where), f"{where}.high"),
    )


def _classes(report: Mapping[str, Any]) -> dict[str, Mapping[str, Any]]:
    """The report's ``classes`` block per held-out class; ``AdaptiveStoreError`` when malformed."""

    document = _object(report, "report")
    version = document.get("protocolVersion")
    if type(version) is not int or version != PROTOCOL_VERSION:
        raise AdaptiveStoreError(
            f"report.protocolVersion must be {PROTOCOL_VERSION}, got {_shown(version)}"
        )
    classes: dict[str, Mapping[str, Any]] = {}
    for name, block in _object(_required(document, "classes", "report"), "report.classes").items():
        classes[_token(name, f"report class name {name!r}")] = _object(
            block, f"report.classes.{name}"
        )
    return classes


def _claims_synthetic(report: Mapping[str, Any]) -> bool:
    """Whether the report's ``claims`` say its data is synthetic."""

    claims = report.get("claims")
    if claims is not None and not isinstance(claims, str):
        raise AdaptiveStoreError(f"report.claims must be a string or null, got {_shown(claims)}")
    return isinstance(claims, str) and "synthetic" in claims.lower()


def _rows(value: Any, where: str) -> list[_Row]:
    """The per-case rows the gate may read. The hypothetical policy's rows are skipped unread."""

    rows: list[_Row] = []
    for index, item in enumerate(_array(value, where)):
        at = f"{where}[{index}]"
        row = _object(item, at)
        policy = row.get("policy")
        if not isinstance(policy, str):
            raise AdaptiveStoreError(f"{at}.policy must be a string, got {_shown(policy)}")
        if policy == UNREAD_POLICY:
            continue
        case = _token(_required(row, "case", at), f"{at}.case")
        selected = _required(row, "selected", at)
        launched_at = f"{at}.launched"
        launched = tuple(
            _token(route, f"{launched_at}[{position}]")
            for position, route in enumerate(_array(_required(row, "launched", at), launched_at))
        )
        skipped_at = f"{at}.skipped"
        skipped: list[str] = []
        for position, skip in enumerate(_array(_required(row, "skipped", at), skipped_at)):
            entry_at = f"{skipped_at}[{position}]"
            entry = _object(skip, entry_at)
            skipped.append(_token(_required(entry, "route", entry_at), f"{entry_at}.route"))
        rows.append(
            _Row(
                policy=policy,
                case=case,
                launched=launched,
                selected=None if selected is None else _token(selected, f"{at}.selected"),
                skipped=tuple(skipped),
            )
        )
    return rows


def _refused(rows: Sequence[_Row]) -> tuple[tuple[str, str], ...]:
    """Every (case, route) the candidate launched or selected although the report lists it skipped.

    A ``skipped`` entry is how the report records a route the case's policy refused. Any row of
    the class may record it: the ``group`` and ``fixed`` rows walk the whole group and reach
    refusals the candidate's own order never names.
    """

    skipped = {(row.case, route) for row in rows for route in row.skipped}
    found: set[tuple[str, str]] = set()
    for row in rows:
        if row.policy != CANDIDATE:
            continue
        routes = [*row.launched, *([row.selected] if row.selected is not None else [])]
        found.update((row.case, route) for route in routes if (row.case, route) in skipped)
    return tuple(sorted(found))


def _measures(task_class: str, block: Mapping[str, Any], audit: _Audit | None) -> _Measures:
    """Validate and collect what the gate reads about one class."""

    where = f"classes.{task_class}"
    policies_at = f"{where}.policies"
    policies = _object(_required(block, "policies", where), policies_at)
    comparisons_at = f"{where}.comparisons"
    comparisons = _object(_required(block, "comparisons", where), comparisons_at)
    at = f"{comparisons_at}.{CANDIDATE}"
    comparison = _object(_required(comparisons, CANDIDATE, comparisons_at), at)
    if comparison.get("baseline") != BASELINE:
        raise AdaptiveStoreError(
            f"{at}.baseline must be {BASELINE!r}, got {_shown(comparison.get('baseline'))}"
        )
    bounds_at = f"{at}.costBounds"
    bounds = _object(_required(comparison, "costBounds", at), bounds_at)
    rework_at = f"{at}.materialRework"
    rework = _required(comparison, "materialRework", at)
    if rework is None:
        material: bool | None = None
        rework_interval: _Interval | None = None
    else:
        rework_report = _object(rework, rework_at)
        material = _boolean(
            _required(rework_report, "material", rework_at), f"{rework_at}.material"
        )
        rework_interval = _interval(
            _required(rework_report, "interval", rework_at), f"{rework_at}.interval"
        )
    costs: dict[str, _Cost] = {}
    for name in (BASELINE, CANDIDATE):
        summary_at = f"{policies_at}.{name}"
        summary = _object(_required(policies, name, policies_at), summary_at)
        costs[name] = _cost(
            _required(summary, "costPerAccepted", summary_at), f"{summary_at}.costPerAccepted"
        )
    rows = _rows(_required(block, "results", where), f"{where}.results")
    measures = _Measures(
        n=_count(_required(comparison, "n", at), f"{at}.n"),
        acceptance=_interval(
            _required(comparison, "acceptanceDifference", at), f"{at}.acceptanceDifference"
        ),
        cost=_interval(_required(comparison, "costRatio", at), f"{at}.costRatio"),
        bounds_low=_measure(_required(bounds, "low", bounds_at), f"{bounds_at}.low"),
        bounds_high=_measure(_required(bounds, "high", bounds_at), f"{bounds_at}.high"),
        same_direction=_boolean(
            _required(bounds, "sameDirection", bounds_at), f"{bounds_at}.sameDirection"
        ),
        baseline_cost=costs[BASELINE],
        candidate_cost=costs[CANDIDATE],
        p95=_measure(_required(comparison, "p95TimeRatio", at), f"{at}.p95TimeRatio"),
        rework=material,
        rework_interval=rework_interval,
        audit=audit,
        refused=_refused(rows),
    )
    _require_coherent(measures, where)
    return measures


def _require_non_negative(value: float | None, where: str) -> None:
    if value is not None and value < 0:
        raise AdaptiveStoreError(f"{where} must be non-negative, got {_shown(value)}")


def _require_ordered(low: float | None, high: float | None, where: str) -> None:
    if low is not None and high is not None and low > high:
        raise AdaptiveStoreError(f"{where} has low greater than high")


def _require_interval(interval: _Interval | None, where: str, *, ratio: bool) -> None:
    """An ``ok`` interval needs both bounds. A ratio cannot be negative. ``low`` cannot exceed ``high``."""

    if interval is None:
        return
    if interval.status == "ok" and (interval.low is None or interval.high is None):
        raise AdaptiveStoreError(f"{where} has status ok but a bound is null")
    _require_ordered(interval.low, interval.high, where)
    if ratio:
        _require_non_negative(interval.point, f"{where}.point")
        _require_non_negative(interval.low, f"{where}.low")
        _require_non_negative(interval.high, f"{where}.high")


def _require_coherent(measures: _Measures, where: str) -> None:
    """Refuse a measure that contradicts itself.

    A null measure the gate needs is a HOLD (``p95-unavailable``, ``cost-bounds-unavailable``,
    and the existing unavailable reasons). An interval that says ``ok`` and then omits a
    bound, a negative ratio or cost, ``low`` above ``high``, or ``sameDirection`` true while
    the bounds are null or straddle 1, is malformed input.
    """

    at = f"{where}.comparisons.{CANDIDATE}"
    _require_interval(measures.acceptance, f"{at}.acceptanceDifference", ratio=False)
    _require_interval(measures.cost, f"{at}.costRatio", ratio=True)
    _require_interval(measures.rework_interval, f"{at}.materialRework.interval", ratio=False)
    _require_non_negative(measures.p95, f"{at}.p95TimeRatio")
    for name, cost in ((BASELINE, measures.baseline_cost), (CANDIDATE, measures.candidate_cost)):
        cost_at = f"{where}.policies.{name}.costPerAccepted"
        _require_non_negative(cost.value, f"{cost_at}.value")
        _require_non_negative(cost.high, f"{cost_at}.high")
    bounds_at = f"{at}.costBounds"
    _require_ordered(measures.bounds_low, measures.bounds_high, bounds_at)
    _require_non_negative(measures.bounds_low, f"{bounds_at}.low")
    _require_non_negative(measures.bounds_high, f"{bounds_at}.high")
    if measures.same_direction and (measures.bounds_low is None or measures.bounds_high is None):
        raise AdaptiveStoreError(f"{bounds_at}.sameDirection is true but a bound is null")
    if (
        measures.same_direction
        and measures.bounds_low is not None
        and measures.bounds_high is not None
        and measures.bounds_low < 1.0 < measures.bounds_high
    ):
        raise AdaptiveStoreError(f"{bounds_at}.sameDirection is true but the bounds straddle 1")


def _audit(audit: Mapping[str, Any] | None) -> dict[str, _Audit] | None:
    """The audit document's class entries, or ``None`` without an audit."""

    if audit is None:
        return None
    document = _object(audit, "audit")
    version = document.get("schemaVersion")
    if type(version) is not int or version != SCHEMA_VERSION:
        raise AdaptiveStoreError(
            f"audit.schemaVersion must be {SCHEMA_VERSION}, got {_shown(version)}"
        )
    _fields(document, ("schemaVersion", "classes"), "audit")
    entries: dict[str, _Audit] = {}
    for name, value in _object(_required(document, "classes", "audit"), "audit.classes").items():
        where = f"audit.classes.{name}"
        entry = _object(value, where)
        _fields(entry, (*_AUDIT_COUNTS, "safety"), where)
        safety_at = f"{where}.safety"
        safety = _object(_required(entry, "safety", where), safety_at)
        _fields(safety, _SAFETY_COUNTS, safety_at)
        counts = {key: _count(entry[key], f"{where}.{key}") for key in _AUDIT_COUNTS}
        entries[_token(name, f"audit class name {name!r}")] = _Audit(
            adversarial_audited=counts["adversarialAudited"],
            adversarial_false_accepted=counts["adversarialFalseAccepted"],
            audited_accepted=counts["auditedAccepted"],
            false_accepted=counts["falseAccepted"],
            unknown=counts["unknown"],
            safety={key: _count(safety[key], f"{safety_at}.{key}") for key in _SAFETY_COUNTS},
        )
    return entries


# Conditions. Each returns its reason code, or None when the class passes it.


def _ok(interval: _Interval | None) -> bool:
    return interval is not None and interval.status == "ok"


def _class_excluded(m: _Measures) -> str | None:
    """No eligible held-out case: nothing in the class was compared."""

    return None if m.n > 0 else "class-excluded"


def _underpowered(m: _Measures) -> str | None:
    if m.n >= MIN_PAIRS and all(_ok(interval) for _, interval in m.intervals()):
        return None
    return "underpowered"


def _false_acceptance_unaudited(m: _Measures) -> str | None:
    if m.audit is None or m.audit.adversarial_audited == 0:
        return "false-acceptance-unaudited"
    return None


def _false_acceptance(m: _Measures) -> str | None:
    if m.audit is not None and m.audit.adversarial_false_accepted > 0:
        return "false-acceptance"
    return None


def _acceptance_drop(m: _Measures) -> str | None:
    low = None if m.acceptance is None else m.acceptance.low
    return "acceptance-drop" if low is not None and low < ACCEPTANCE_DIFFERENCE_LOW else None


def _cost_unavailable(m: _Measures) -> str | None:
    if m.baseline_cost.value is None or m.candidate_cost.value is None:
        return "cost-unavailable"
    return None


def _cost_unbounded(m: _Measures) -> str | None:
    if m.baseline_cost.high is None or m.candidate_cost.high is None:
        return "cost-unbounded"
    return None


def _cost_bounds_unavailable(m: _Measures) -> str | None:
    """Either unknown-charge bound missing. Direction cannot be read, so this is not a pass."""

    if m.bounds_low is None or m.bounds_high is None:
        return "cost-bounds-unavailable"
    return None


def _cost_direction_unknown(m: _Measures) -> str | None:
    """Unknown direction only when both bounds exist and are not equal.

    ``sameDirection`` is false for a tie (``low == high``, including 1 and 1) as well as
    for a spread. Equal bounds agree. A missing bound is ``cost-bounds-unavailable``,
    not an unknown direction.
    """

    if m.same_direction or m.bounds_low is None or m.bounds_high is None:
        return None
    if m.bounds_low == m.bounds_high:
        return None
    return "cost-direction-unknown"


def _p95_unavailable(m: _Measures) -> str | None:
    """A null time ratio is not ``p95TimeRatio <= 1.10``. It never promotes."""

    return "p95-unavailable" if m.p95 is None else None


def _p95_regression(m: _Measures) -> str | None:
    return "p95-regression" if m.p95 is not None and m.p95 > P95_TIME_RATIO_MAX else None


def _material_rework(m: _Measures) -> str | None:
    return "material-rework" if m.rework else None


def _safety_unaudited(m: _Measures) -> str | None:
    return None if m.audit is not None else "safety-unaudited"


def _safety_violation(m: _Measures) -> str | None:
    if m.refused or (m.audit is not None and any(m.audit.safety.values())):
        return "safety-violation"
    return None


def _insufficient_benefit(m: _Measures) -> str | None:
    """A benefit that cannot be read is no demonstrated benefit."""

    point = None if m.cost is None else m.cost.point
    high = None if m.cost is None else m.cost.high
    if (
        point is None
        or high is None
        or point > COST_RATIO_POINT_MAX
        or high >= COST_RATIO_HIGH_EXCLUDED
    ):
        return "insufficient-benefit"
    return None


#: Every condition, all evaluated for every class.
_CONDITIONS: tuple[Callable[[_Measures], str | None], ...] = (
    _class_excluded,
    _underpowered,
    _false_acceptance_unaudited,
    _false_acceptance,
    _acceptance_drop,
    _cost_unavailable,
    _cost_unbounded,
    _cost_bounds_unavailable,
    _cost_direction_unknown,
    _p95_unavailable,
    _p95_regression,
    _material_rework,
    _safety_unaudited,
    _safety_violation,
    _insufficient_benefit,
)


def _refused_evidence(refused: tuple[tuple[str, str], ...]) -> dict[str, Any]:
    """Case ids and how many selections were refused. Route ids are not stored."""

    return {
        "cases": list(dict.fromkeys(case for case, _route in refused)),
        "count": len(refused),
    }


def _evidence(m: _Measures) -> dict[str, Any]:
    """The measures the gate read, plus the audit's coverage and unknowns."""

    return {
        "baseline": BASELINE,
        "policy": CANDIDATE,
        "n": m.n,
        "acceptanceDifference": None if m.acceptance is None else m.acceptance.as_json(),
        "costRatio": None if m.cost is None else m.cost.as_json(),
        "costBounds": {
            "low": m.bounds_low,
            "high": m.bounds_high,
            "sameDirection": m.same_direction,
        },
        "costPerAccepted": {
            BASELINE: m.baseline_cost.as_json(),
            CANDIDATE: m.candidate_cost.as_json(),
        },
        "p95TimeRatio": m.p95,
        "materialRework": {
            "material": m.rework,
            "interval": None if m.rework_interval is None else m.rework_interval.as_json(),
        },
        "audit": None if m.audit is None else m.audit.as_json(),
        "refusedSelections": _refused_evidence(m.refused),
    }


def _limitations(synthetic: bool, m: _Measures) -> tuple[str, ...]:
    """What the verdict does not show: synthetic data, and why the class is underpowered."""

    found: set[str] = set()
    if synthetic:
        found.add("fixtures-are-synthetic")
    if m.n < MIN_PAIRS:
        found.add(f"underpowered: {m.n} paired held-out cases, {MIN_PAIRS} required")
    found.update(
        f"underpowered: {name} interval is {'missing' if interval is None else interval.status}"
        for name, interval in m.intervals()
        if not _ok(interval)
    )
    return tuple(sorted(found))


# Decisions


@dataclass(frozen=True)
class Decision:
    """One verdict for one class, exactly as it is stored.

    ``evidence`` holds the measures the gate read and ``limitations`` what the verdict does not
    show. A ``PROMOTE`` carries no reason; a ``HOLD`` carries at least one. Every field is
    validated on construction, so an invalid decision cannot exist.
    """

    decision_id: str
    decided_at: str
    gate_version: int
    policy_revision: str
    task_class: str
    verdict: str  # "PROMOTE" | "HOLD"
    reasons: tuple[str, ...]
    evidence: Mapping[str, Any]
    limitations: tuple[str, ...]
    report_digest: str
    audit_digest: str | None
    rollback_command: str

    def __post_init__(self) -> None:
        _uuid(self.decision_id, "decisionId")
        if not isinstance(self.decided_at, str) or _moment(self.decided_at) is None:
            raise AdaptiveStoreError(
                f"decidedAt must be an ISO-8601 time, got {_shown(self.decided_at)}"
            )
        if type(self.gate_version) is not int or self.gate_version != GATE_VERSION:
            raise AdaptiveStoreError(
                f"gateVersion must be {GATE_VERSION}, got {_shown(self.gate_version)}"
            )
        _digest(self.policy_revision, "policyRevision")
        _token(self.task_class, "class")
        if self.verdict not in VERDICTS:
            raise AdaptiveStoreError(
                f"verdict must be one of {', '.join(VERDICTS)}, got {_shown(self.verdict)}"
            )
        reasons = _codes(self.reasons)
        if (self.verdict == "PROMOTE") != (not reasons):
            raise AdaptiveStoreError(
                "a PROMOTE decision carries no reason and a HOLD decision at least one"
            )
        evidence = _json(self.evidence, "evidence")
        limitations = _lines(self.limitations)
        _digest(self.report_digest, "reportDigest")
        if self.audit_digest is not None:
            _digest(self.audit_digest, "auditDigest")
        _line(self.rollback_command, "rollbackCommand")
        object.__setattr__(self, "reasons", reasons)
        object.__setattr__(self, "evidence", evidence)
        object.__setattr__(self, "limitations", limitations)

    def to_record(self) -> dict[str, Any]:
        """The camelCase JSON record of schema version 1 that the store appends."""

        return {
            "schemaVersion": SCHEMA_VERSION,
            "decisionId": self.decision_id,
            "decidedAt": self.decided_at,
            "gateVersion": self.gate_version,
            "policyRevision": self.policy_revision,
            "class": self.task_class,
            "verdict": self.verdict,
            "reasons": list(self.reasons),
            "evidence": _plain(self.evidence),
            "limitations": list(self.limitations),
            "reportDigest": self.report_digest,
            "auditDigest": self.audit_digest,
            "rollbackCommand": self.rollback_command,
        }


def format_decision(decision: Decision) -> str:
    """One line: ``<class> <VERDICT> <reasons or ->``."""

    return f"{decision.task_class} {decision.verdict} {','.join(decision.reasons) or '-'}"


def _decision(value: Any, where: str) -> Decision:
    """One parsed record of the store; ``AdaptiveStoreError`` unless it is a version 1 record."""

    record = _object(value, where)
    version = record.get("schemaVersion")
    if type(version) is not int or version != SCHEMA_VERSION:
        raise AdaptiveStoreError(f"{where} has unsupported schema version {_shown(version)}")
    _fields(record, _RECORD_KEYS, where)
    try:
        return Decision(
            decision_id=record["decisionId"],
            decided_at=record["decidedAt"],
            gate_version=record["gateVersion"],
            policy_revision=record["policyRevision"],
            task_class=record["class"],
            verdict=record["verdict"],
            reasons=record["reasons"],
            evidence=record["evidence"],
            limitations=record["limitations"],
            report_digest=record["reportDigest"],
            audit_digest=record["auditDigest"],
            rollback_command=record["rollbackCommand"],
        )
    except AdaptiveStoreError as exc:
        raise AdaptiveStoreError(f"{where}: {exc}") from exc


# The gate


def policy_revision(
    report_digest: str,
    audit_digest: str | None,
    *,
    thresholds: Mapping[str, int | float] = THRESHOLDS,
    floor: int = RECOMMENDER_FLOOR,
    max_age_days: int | None = RECOMMENDER_MAX_AGE_DAYS,
) -> str:
    """The SHA-256 of the canonical JSON of the thresholds, the recommender and the digests.

    The defaults are the frozen policy. The keyword arguments exist so a test can prove that
    the revision moves with every input.
    """

    document = {
        "thresholds": dict(thresholds),
        "recommender": {"floor": floor, "maxAgeDays": max_age_days},
        "reportDigest": report_digest,
        "auditDigest": audit_digest,
    }
    canonical = json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def evaluate_report(
    report: Mapping[str, Any],
    audit: Mapping[str, Any] | None,
    *,
    report_digest: str,
    audit_digest: str | None,
    now: str,
) -> list[Decision]:
    """Judge every held-out class of one evaluation report: one :class:`Decision` per class.

    ``report`` is protocol v1 as the evaluator writes it and ``audit`` an audit document or
    ``None``. ``report_digest`` and ``audit_digest`` are the SHA-256 of the two files' bytes;
    ``now`` is the ISO-8601 time of the decision. Malformed input raises
    :class:`AdaptiveStoreError` before any decision is built. The decisions are sorted by
    class. Nothing is written.
    """

    classes = _classes(report)
    audited = _audit(audit)
    _digest(report_digest, "report_digest")
    if audit_digest is not None:
        _digest(audit_digest, "audit_digest")
    decided_at = _decided_at(now)
    revision = policy_revision(report_digest, audit_digest)
    synthetic = _claims_synthetic(report)
    decisions: list[Decision] = []
    for task_class in sorted(classes):
        measures = _measures(
            task_class, classes[task_class], None if audited is None else audited.get(task_class)
        )
        reasons = tuple(
            sorted({code for condition in _CONDITIONS if (code := condition(measures)) is not None})
        )
        decisions.append(
            Decision(
                decision_id=str(uuid.uuid4()),
                decided_at=decided_at,
                gate_version=GATE_VERSION,
                policy_revision=revision,
                task_class=task_class,
                verdict="HOLD" if reasons else "PROMOTE",
                reasons=reasons,
                evidence=_evidence(measures),
                limitations=_limitations(synthetic, measures),
                report_digest=report_digest,
                audit_digest=audit_digest,
                rollback_command=ROLLBACK_COMMAND,
            )
        )
    return decisions


def _decided_at(now: str) -> str:
    moment = _moment(now) if isinstance(now, str) else None
    if moment is None:
        raise AdaptiveStoreError(f"now must be an ISO-8601 time, got {_shown(now)}")
    return moment.isoformat(timespec="milliseconds").replace("+00:00", "Z")


# Files and the store


def read_document(path: Path) -> tuple[Any, str]:
    """One JSON document and the SHA-256 of the bytes it was read from.

    Raises :class:`AdaptiveStoreError` when the file cannot be read or is not one JSON value.
    """

    try:
        content = Path(path).read_bytes()
    except OSError as exc:
        raise AdaptiveStoreError(f"{path} cannot be read: {exc.strerror or exc}") from exc
    try:
        document = json.loads(content.decode("utf-8"))
    except ValueError as exc:  # UnicodeDecodeError and JSONDecodeError
        raise AdaptiveStoreError(f"{path} is not a JSON document") from exc
    return document, hashlib.sha256(content).hexdigest()


def decisions_path(env: Mapping[str, str]) -> Path:
    """The append-only ``adaptive/decisions.jsonl`` under the routing state root."""

    return state_root(env) / "adaptive" / "decisions.jsonl"


def load_decisions(env: Mapping[str, str]) -> list[Decision]:
    """Every decision record in file order; ``[]`` when the store does not exist.

    Any line that is not a valid version 1 record raises :class:`AdaptiveStoreError`, naming
    its line: a decision store is never read past a record that does not parse.
    """

    path = decisions_path(env)
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise AdaptiveStoreError(
            f"adaptive decisions {path} are unreadable: {exc.strerror or exc}"
        ) from exc
    decisions: list[Decision] = []
    for number, line in enumerate(raw.split(b"\n"), 1):
        if not line.strip():
            continue
        where = f"decision record {path}:{number}"
        try:
            value = json.loads(line.decode("utf-8"))
        except ValueError as exc:  # UnicodeDecodeError and JSONDecodeError
            raise AdaptiveStoreError(f"{where} is not JSON") from exc
        decisions.append(_decision(value, where))
    return decisions


def current_verdicts(
    env: Mapping[str, str], records: Sequence[Decision] | None = None
) -> dict[str, Decision]:
    """The latest record of each class, by class name.

    ``records`` defaults to :func:`load_decisions` and must hold valid records in file order.
    Nothing is written.
    """

    if records is None:
        records = load_decisions(env)
    latest: dict[str, Decision] = {}
    for decision in records:
        latest[decision.task_class] = decision
    return dict(sorted(latest.items()))


def record_decisions(env: Mapping[str, str], decisions: Sequence[Decision]) -> None:
    """Append each decision as one record; nothing is written unless every record is valid.

    The file is only appended to. The state root and the ``adaptive`` directory are ``0700``
    and the file is ``0600``. An empty sequence writes nothing and creates no directory.
    """

    records: list[dict[str, Any]] = []
    for decision in decisions:
        if not isinstance(decision, Decision):
            raise AdaptiveStoreError(f"only decisions can be recorded, got {_shown(decision)}")
        record = decision.to_record()
        _decision(record, "decision")  # read back as the store will, before anything is written
        records.append(record)
    if not records:
        return
    # The state root may already exist and be group-writable. The decision file is private
    # only when that directory is private too: a group-writable parent can rename it away.
    ensure_private_directory(state_root(env))
    path = decisions_path(env)
    for record in records:
        append_jsonl(path, record)
