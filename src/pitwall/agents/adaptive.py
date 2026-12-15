"""Opt-in adaptive member order (R23-B): the switch, the cohort and the refusal record.

Configured order is the default and the fallback for every refusal. Nothing here
launches a provider, writes a run, or touches reservations, outcome labels or the
ledger. The gate store is read only through :func:`_current_verdicts`.
"""

from __future__ import annotations

import hashlib
import importlib
import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from .paths import state_root
from .run_store import atomic_write_json, utc_now

SWITCH_ENV_VAR = "PITWALL_AGENTS_ADAPTIVE"
"""Set to ``off`` to force configured order for one invocation."""

_SWITCH_STATES = frozenset({"on", "off"})
_VERDICTS = frozenset({"PROMOTE", "HOLD"})

__all__ = [
    "SWITCH_ENV_VAR",
    "decide_order",
    "set_switch",
    "status_document",
    "switch_path",
    "switch_state",
]


def switch_path(env: Mapping[str, str]) -> Path:
    """``<state_root>/adaptive/switch.json``. Reading it creates nothing."""

    return state_root(env) / "adaptive" / "switch.json"


def switch_state(env: Mapping[str, str]) -> str:
    """``on`` or ``off``. A missing, unreadable or corrupt file is ``off``."""

    path = switch_path(env)
    try:
        if path.is_symlink() or not path.is_file():
            return "off"
        document = json.loads(path.read_text(encoding="utf-8"))
    except OSError, ValueError:
        return "off"
    if not isinstance(document, dict):
        return "off"
    state = document.get("state")
    if state not in _SWITCH_STATES:
        return "off"
    return str(state)


def set_switch(env: Mapping[str, str], state: str, *, now: str | None = None) -> dict[str, Any]:
    """Write the switch atomically, mode 0600, in a directory of mode 0700.

    The write replaces only the switch file. Runs, group results, pending
    decisions, reservations, outcome labels and the ledger are not touched.
    """

    if state not in _SWITCH_STATES:
        raise ValueError(f"switch state must be 'on' or 'off', got {state!r}")
    document: dict[str, Any] = {
        "schemaVersion": 1,
        "state": state,
        "updatedAt": now if isinstance(now, str) and now else utc_now(),
    }
    atomic_write_json(switch_path(env), document)
    return document


def _recommender_window() -> tuple[int, int]:
    """The gate's recommender floor and maximum age. The gate is not imported at module level."""

    gate = importlib.import_module("pitwall.agents.adaptive_gate")
    floor = getattr(gate, "RECOMMENDER_FLOOR", None)
    max_age = getattr(gate, "RECOMMENDER_MAX_AGE_DAYS", None)
    if type(floor) is not int or type(max_age) is not int:
        raise RuntimeError("recommender window is not a pair of integers")
    return floor, max_age


def _decisions_error(env: Mapping[str, str]) -> str | None:
    """Why the decision store could not be read, or ``None`` when it could, including when empty."""

    try:
        gate = importlib.import_module("pitwall.agents.adaptive_gate")
        load = getattr(gate, "load_decisions", None)
        if not callable(load):
            return "decision store cannot be read"
        load(env)
    except Exception as exc:  # reason: status reports a store failure instead of hiding it
        text = str(exc).strip()
        return text or exc.__class__.__name__
    return None


def store_has_promotion(env: Mapping[str, str]) -> bool:
    """True when a current verdict is ``PROMOTE``. An unreadable store is not.

    This reads the decision store and nothing else. ``enable`` uses it for the note.
    """

    for decision in _current_verdicts(env).values():
        _task_class, verdict, _decision_id, _policy_revision = _decision_fields(decision)
        if verdict == "PROMOTE":
            return True
    return False


def _current_verdicts(env: Mapping[str, str]) -> Mapping[str, object]:
    """The gate's current verdict per class, or nothing when the store cannot be read.

    ImportError, a store error and any other exception are no promotion. The
    import is inside the function so a dispatch that never asks does not load it.
    """

    try:
        gate = importlib.import_module("pitwall.agents.adaptive_gate")
        current = getattr(gate, "current_verdicts", None)
        if not callable(current):
            return {}
        verdicts = current(env)
    except Exception:  # reason: a missing gate, a store error, or any other failure is no promotion
        return {}
    if not isinstance(verdicts, Mapping):
        return {}
    return verdicts


def _text(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _decision_fields(decision: object) -> tuple[str | None, str | None, str | None, str | None]:
    """``(task_class, verdict, decision_id, policy_revision)`` when the object has them."""

    task_class = _text(getattr(decision, "task_class", None))
    verdict = _text(getattr(decision, "verdict", None))
    decision_id = _text(getattr(decision, "decision_id", None))
    policy_revision = _text(getattr(decision, "policy_revision", None))
    if verdict not in _VERDICTS or task_class is None:
        return None, None, None, None
    return task_class, verdict, decision_id, policy_revision


def _opt_in(
    adaptive_config: Mapping[str, Any] | None, task_class: Any
) -> tuple[bool, int | None, bool]:
    """``(table present, cohort percent, task class is one the group opted into)``.

    A missing table is not a cohort. A table whose class list or cohort cannot
    be read did not opt in. An unknown task-class name (source ``invalid``) does
    not match, including the fallback name ``other``.
    """

    if not isinstance(adaptive_config, Mapping):
        return False, None, False
    classes = adaptive_config.get("classes")
    if (
        not isinstance(classes, list)
        or not classes
        or not all(isinstance(item, str) and item for item in classes)
        or len(set(classes)) != len(classes)
    ):
        return True, None, False
    cohort = adaptive_config.get("cohortPercent", 10)
    if isinstance(cohort, bool) or not isinstance(cohort, int) or not 1 <= cohort <= 20:
        return True, None, False
    source = getattr(task_class, "source", None)
    name = getattr(task_class, "name", None)
    matched = isinstance(name, str) and source != "invalid" and name in classes
    return True, cohort, matched


def _cohort_bucket(group_id: str) -> int:
    """``int(sha256(group_id)[:8], 16) % 100``. The same id always lands in one bucket."""

    digest = hashlib.sha256(group_id.encode("utf-8")).hexdigest()
    return int(digest[:8], 16) % 100


def _record(
    configured: Sequence[str],
    *,
    applied: bool,
    reason: str,
    decision_id: str | None = None,
    policy_revision: str | None = None,
    cohort: int | None = None,
    order: Sequence[str] | None = None,
    reasons: Sequence[str] = (),
) -> dict[str, Any]:
    applied_order = list(configured if order is None else order)
    return {
        "applied": applied,
        "reason": reason,
        "decisionId": decision_id,
        "policyRevision": policy_revision,
        "cohortPercent": cohort,
        "configuredOrder": list(configured),
        "appliedOrder": applied_order,
        "recommenderReasons": list(reasons),
    }


def _evidence_identity(
    route: str, task_class: str, observations: Sequence[Any]
) -> tuple[str, str] | None:
    """The harness and model of the route's latest row of this class, or none."""

    from . import recommend

    indexed = [
        (index, row)
        for index, row in enumerate(observations)
        if row.task_class == task_class and row.route == route
    ]
    if not indexed:
        return None
    _index, latest = max(
        indexed,
        key=lambda item: (recommend._moment(item[1].recorded_at, "recorded_at"), item[0]),
    )
    harness = latest.harness if isinstance(latest.harness, str) and latest.harness else None
    model = latest.model if isinstance(latest.model, str) and latest.model else None
    if harness is None or model is None:
        return None
    return harness, model


def _identity_drift(
    eligible: Sequence[str],
    identities: Mapping[str, tuple[str | None, str | None]],
    observations: Sequence[Any],
    task_class: str,
) -> bool:
    """True when any eligible member's evidence identity is missing or not current."""

    for member in eligible:
        current = identities.get(member)
        if current is None or not current[0] or not current[1]:
            return True
        evidence = _evidence_identity(member, task_class, observations)
        if evidence is None or evidence != (current[0], current[1]):
            return True
    return False


def _applied_order(
    configured: Sequence[str], eligible: Sequence[str], ranked: Sequence[str]
) -> list[str]:
    """Eligible members in the recommender's order, then the others in configured order."""

    allowed = set(eligible)
    order = [member for member in ranked if member in allowed]
    seen = set(order)
    for member in eligible:
        if member not in seen:
            order.append(member)
            seen.add(member)
    order.extend(member for member in configured if member not in allowed)
    return order


def decide_order(
    *,
    group: str,
    group_id: str,
    members: Sequence[str],
    eligible: Sequence[str],
    adaptive_config: Mapping[str, Any] | None,
    task_class: Any,
    env: Mapping[str, str],
    observations: Sequence[Any] | None = None,
    identities: Mapping[str, tuple[str | None, str | None]],
) -> dict[str, Any]:
    """The adaptive record for one group dispatch. Reads the switch, the verdicts and labels.

    ``observations`` skips the store when the caller already has them. Otherwise
    the outcome labels are loaded with observation mode's clock. The recommender
    uses the gate's floor and maximum age (:func:`_recommender_window`). Only eligible members
    are reordered. ``applied`` is false, and ``appliedOrder`` is
    ``configuredOrder``, for every reason but ``applied``.

    A group with no adaptive table records ``not-opted-in`` without reading the
    switch file, so a default dispatch names that reason.
    ``PITWALL_AGENTS_ADAPTIVE=off`` is ``override`` even then. Once a table is
    present the first failing reason wins: ``override``, ``switch-off``,
    ``not-opted-in``, ``no-promotion``, ``outside-cohort``, ``abstained``,
    ``identity-drift``.
    """

    del group  # the record is about the order; the caller already named the group
    configured = [str(member) for member in members]
    eligible_list = [str(member) for member in eligible if str(member) in set(configured)]
    present, cohort, class_ok = _opt_in(adaptive_config, task_class)
    # No table: the group is not in the mechanism. Do not call that a switch-off.
    if not present:
        if env.get(SWITCH_ENV_VAR) == "off":
            return _record(configured, applied=False, reason="override")
        return _record(configured, applied=False, reason="not-opted-in")
    if env.get(SWITCH_ENV_VAR) == "off":
        return _record(configured, applied=False, reason="override", cohort=cohort)
    if switch_state(env) != "on":
        return _record(configured, applied=False, reason="switch-off", cohort=cohort)
    if not class_ok or cohort is None or task_class is None:
        return _record(configured, applied=False, reason="not-opted-in", cohort=cohort)

    verdicts = _current_verdicts(env)
    raw = verdicts.get(str(task_class.name)) if isinstance(verdicts, Mapping) else None
    decision_class, verdict, decision_id, policy_revision = (
        _decision_fields(raw) if raw is not None else (None, None, None, None)
    )
    if verdict != "PROMOTE" or decision_class != task_class.name:
        held_id = decision_id if decision_class == task_class.name else None
        held_revision = policy_revision if decision_class == task_class.name else None
        return _record(
            configured,
            applied=False,
            reason="no-promotion",
            decision_id=held_id,
            policy_revision=held_revision,
            cohort=cohort,
        )
    if _cohort_bucket(group_id) >= cohort:
        return _record(
            configured,
            applied=False,
            reason="outside-cohort",
            decision_id=decision_id,
            policy_revision=policy_revision,
            cohort=cohort,
        )

    from . import recommend

    clock = recommend._clock(None)
    rows = (
        list(observations)
        if observations is not None
        else recommend.load_observations(env, now=clock)
    )
    floor, max_age_days = _recommender_window()
    result = recommend.ObservationRecommender(
        floor=floor, max_age_days=max_age_days, now=clock
    ).order(task_class.name, eligible_list, rows)
    if result.abstained:
        return _record(
            configured,
            applied=False,
            reason="abstained",
            decision_id=decision_id,
            policy_revision=policy_revision,
            cohort=cohort,
            reasons=result.reasons,
        )
    if _identity_drift(eligible_list, identities, rows, task_class.name):
        return _record(
            configured,
            applied=False,
            reason="identity-drift",
            decision_id=decision_id,
            policy_revision=policy_revision,
            cohort=cohort,
            reasons=result.reasons,
        )
    return _record(
        configured,
        applied=True,
        reason="applied",
        decision_id=decision_id,
        policy_revision=policy_revision,
        cohort=cohort,
        order=_applied_order(configured, eligible_list, result.order),
        reasons=result.reasons,
    )


def status_document(env: Mapping[str, str], config: Mapping[str, Any]) -> dict[str, Any]:
    """Switch, env override, opted-in groups, and the current verdict of each class."""

    groups: list[dict[str, Any]] = []
    raw_groups = config.get("groups") if isinstance(config, Mapping) else None
    if isinstance(raw_groups, Mapping):
        for name in sorted(raw_groups):
            block = raw_groups[name]
            if not isinstance(block, Mapping) or not isinstance(block.get("adaptive"), Mapping):
                continue
            table = block["adaptive"]
            _present, cohort, _matched = _opt_in(table, None)
            classes = table.get("classes")
            groups.append(
                {
                    "group": str(name),
                    "classes": [str(item) for item in classes] if isinstance(classes, list) else [],
                    "cohortPercent": cohort,
                }
            )
    decisions_error = _decisions_error(env)
    verdicts: dict[str, dict[str, str | None]] = {}
    if decisions_error is None:
        for key, decision in _current_verdicts(env).items():
            task_class, verdict, decision_id, policy_revision = _decision_fields(decision)
            if verdict is None or task_class != key:
                continue
            verdicts[str(key)] = {
                "decisionId": decision_id,
                "verdict": verdict,
                "policyRevision": policy_revision,
            }
    return {
        "switch": switch_state(env),
        "override": env.get(SWITCH_ENV_VAR) == "off",
        "groups": groups,
        "verdicts": verdicts,
        "decisionsError": decisions_error,
    }
