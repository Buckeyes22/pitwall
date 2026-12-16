"""Opt-in adaptive member order (R23-B): the switch, the cohort and every refusal.

Dispatch proofs use the fake harness and an isolated home. Nothing here contacts a
provider. A group with no adaptive table is compared through the observation
fingerprint harness: the labelled-best member must not launch.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import types
import uuid
from collections.abc import Iterator, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from pitwall.agents import (
    adaptive,
    cli,
    profiles,
    profiles_resolve,
    recommend,
    result,
    route_explain,
)
from pitwall.agents.paths import state_root
from pitwall.agents.profiles_resolve import TASK_CLASS_ENV_VAR
from pitwall.agents.recommend import Observation
from pitwall.agents.registry import load_registry
from tests.agents.shim_test_support import ShimSandbox
from tests.agents.test_dispatch_rests import git_repository
from tests.agents.test_failure import F1_CODEX
from tests.agents.test_observation_mode import (
    GROUP,
    MEMBERS,
    MODEL,
    POLICY,
    PROMPT,
    _both,
    _harness,
    _label,
    _marker,
    _ranked_store,
    _rest_last,
    _routes,
    _run,
    _tree_digest,
)
from tests.agents.test_route_explain import (
    _base_env,
    _forbid_exec_and_network,
    _write_toml_profiles,
)

CLASS = "code-repair"
HARNESS = "qwen"
KEYS = (
    "applied",
    "reason",
    "decisionId",
    "policyRevision",
    "cohortPercent",
    "configuredOrder",
    "appliedOrder",
    "recommenderReasons",
)


def _bucket(group_id: str) -> int:
    """The contract cohort: ``int(sha256(group_id)[:8], 16) % 100``."""

    return int(hashlib.sha256(group_id.encode("utf-8")).hexdigest()[:8], 16) % 100


def _uuid_in_bucket(bucket: int) -> str:
    number = 0
    while True:
        candidate = str(uuid.UUID(int=number))
        if _bucket(candidate) == bucket:
            return candidate
        number += 1


# Bucket 0 and 19 are inside a 20% cohort; 20 is the first outside it.
# Bucket 9 is the last inside the default 10% cohort; 10 is the first outside it.
INSIDE_20 = _uuid_in_bucket(0)
EDGE_IN_20 = _uuid_in_bucket(19)
OUTSIDE_20 = _uuid_in_bucket(20)
EDGE_IN_10 = _uuid_in_bucket(9)
OUTSIDE_10 = _uuid_in_bucket(10)


class _Verdict:
    def __init__(
        self,
        verdict: str,
        task_class: str = CLASS,
        decision_id: str = "dec-1",
        policy_revision: str = "rev-1",
    ) -> None:
        self.decision_id = decision_id
        self.policy_revision = policy_revision
        self.task_class = task_class
        self.verdict = verdict


def _env(tmp_path: Path, **extra: str) -> dict[str, str]:
    return {
        "HOME": str(tmp_path / "home"),
        "PITWALL_AGENTS_STATE_HOME": str(tmp_path / "state"),
        TASK_CLASS_ENV_VAR: CLASS,
        **extra,
    }


def _promote(
    monkeypatch: pytest.MonkeyPatch, verdicts: Mapping[str, _Verdict] | None = None
) -> None:
    chosen = {CLASS: _Verdict("PROMOTE")} if verdicts is None else verdicts
    monkeypatch.setattr(adaptive, "_current_verdicts", lambda _env: chosen)


def _task(name: str = CLASS, source: str = "env") -> recommend.TaskClass:
    return recommend.TaskClass(name, source)


def _opted(*classes: str, cohort: int | None = 20) -> dict[str, Any]:
    table: dict[str, Any] = {"classes": list(classes or (CLASS,))}
    if cohort is not None:
        table["cohortPercent"] = cohort
    return table


def _rows(
    route: str,
    count: int,
    *,
    cost: float | None = 0.01,
    harness: str = HARNESS,
    model: str = MODEL,
    recorded_at: str = "2026-12-15T00:00:00Z",
    accepted: bool = True,
    task_class: str = CLASS,
) -> list[Observation]:
    return [
        Observation(
            task_class=task_class,
            route=route,
            harness=harness,
            model=model,
            accepted=accepted,
            first_attempt=accepted,
            cost_usd=cost,
            elapsed_ms=1000 + index,
            recorded_at=recorded_at,
        )
        for index in range(count)
    ]


def _ranked(*routes: str, **costs: float) -> list[Observation]:
    """Ten fresh accepted rows per route. ``costs`` overrides a route's charge."""

    table = {MEMBERS[0]: 0.02, MEMBERS[1]: 0.01, MEMBERS[2]: 0.001, **costs}
    rows: list[Observation] = []
    for route in routes:
        rows.extend(_rows(route, 10, cost=table[route]))
    return rows


def _identities(
    routes: Sequence[str], harness: str = HARNESS, model: str = MODEL
) -> dict[str, tuple[str | None, str | None]]:
    return dict.fromkeys(routes, (harness, model))


def _decide(
    env: Mapping[str, str],
    *,
    group_id: str = INSIDE_20,
    members: Sequence[str] = MEMBERS,
    eligible: Sequence[str] | None = None,
    table: Mapping[str, Any] | None = None,
    opted: bool = True,
    task: recommend.TaskClass | None = None,
    observations: Sequence[Observation] | None = None,
    identities: Mapping[str, tuple[str | None, str | None]] | None = None,
    load: bool = False,
) -> dict[str, Any]:
    if not opted:
        config: Mapping[str, Any] | None = None
    elif table is None:
        config = _opted()
    else:
        config = table
    return adaptive.decide_order(
        group=GROUP,
        group_id=group_id,
        members=members,
        eligible=list(MEMBERS if eligible is None else eligible),
        adaptive_config=config,
        task_class=_task() if task is None else task,
        env=env,
        observations=None
        if load
        else (list(observations) if observations is not None else _ranked(*MEMBERS)),
        identities=_identities(members) if identities is None else identities,
    )


def _refused(record: Mapping[str, Any], reason: str) -> None:
    assert tuple(record) == KEYS or set(record) == set(KEYS)
    assert record["applied"] is False
    assert record["reason"] == reason
    assert record["appliedOrder"] == record["configuredOrder"] == list(MEMBERS)


def _switch_on(env: Mapping[str, str]) -> None:
    adaptive.set_switch(env, "on", now="2026-12-15T00:00:00Z")


@pytest.fixture
def sandbox() -> Iterator[ShimSandbox]:
    value = ShimSandbox()
    try:
        yield value
    finally:
        value.cleanup()


def _document(groups: dict[str, Any]) -> dict[str, Any]:
    return {
        "schemaVersion": 1,
        "defaults": {"harness": "opencode", "endpointHarness": "qwen"},
        "models": {
            name: {"model": name, "harness": "opencode"} for name in ("alpha", "beta", "gamma")
        },
        "groups": groups,
    }


def _validate(groups: dict[str, Any]) -> dict[str, Any]:
    return profiles.validate_profiles(_document(groups), registry=load_registry())


# --- The switch and the status document ------------------------------------------------------


def test_missing_corrupt_and_unreadable_switch_files_are_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _env(tmp_path)
    assert adaptive.switch_state(env) == "off"
    assert not adaptive.switch_path(env).exists()
    assert not adaptive.switch_path(env).parent.exists()

    adaptive.set_switch(env, "on", now="2026-12-15T00:00:00Z")
    path = adaptive.switch_path(env)
    assert path.stat().st_mode & 0o777 == 0o600
    assert path.parent.stat().st_mode & 0o777 == 0o700
    assert adaptive.switch_state(env) == "on"
    for text in ("{", "[]", json.dumps({"state": "maybe"}), json.dumps(["on"])):
        path.write_text(text, encoding="utf-8")
        assert adaptive.switch_state(env) == "off"

    target = tmp_path / "real.json"
    target.write_text(json.dumps({"schemaVersion": 1, "state": "on"}), encoding="utf-8")
    path.unlink()
    path.symlink_to(target)
    assert adaptive.switch_state(env) == "off"

    path.unlink()
    path.write_text(json.dumps({"state": "on"}), encoding="utf-8")

    def _denied(self: Path, *args: object, **kwargs: object) -> str:
        del self, args, kwargs
        raise OSError("denied")

    monkeypatch.setattr(Path, "read_text", _denied)
    assert adaptive.switch_state(env) == "off"


def test_set_switch_rejects_any_other_state_and_stores_the_clock(tmp_path: Path) -> None:
    env = _env(tmp_path)
    document = adaptive.set_switch(env, "off", now="2026-12-15T01:02:03Z")
    assert document == {
        "schemaVersion": 1,
        "state": "off",
        "updatedAt": "2026-12-15T01:02:03Z",
    }
    assert adaptive.switch_state(env) == "off"
    with pytest.raises(ValueError, match="on"):
        adaptive.set_switch(env, "maybe")


def test_status_document_lists_opted_in_groups_and_verdicts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _env(tmp_path)
    _switch_on(env)
    _promote(
        monkeypatch,
        {
            CLASS: _Verdict("PROMOTE", decision_id="dec-a", policy_revision="pol-a"),
            "extraction": _Verdict("HOLD", "extraction", "dec-b", "pol-b"),
            "skipped": _Verdict("MAYBE", "skipped"),
        },
    )
    # A verdict whose class does not match its key is not reported.
    document = adaptive.status_document(
        env,
        {
            "groups": {
                "zeta": {
                    "members": ["a", "b"],
                    "adaptive": {"classes": ["tool-use", "extraction"]},
                },
                "alpha": {
                    "members": ["a", "b"],
                    "adaptive": {"classes": [CLASS], "cohortPercent": 4},
                },
                "plain": {"members": ["a", "b"]},
                "broken": {"members": ["a", "b"], "adaptive": "no"},
            }
        },
    )
    assert document["switch"] == "on"
    assert document["override"] is False
    assert document["groups"] == [
        {"group": "alpha", "classes": [CLASS], "cohortPercent": 4},
        {"group": "zeta", "classes": ["tool-use", "extraction"], "cohortPercent": 10},
    ]
    assert document["verdicts"] == {
        CLASS: {"decisionId": "dec-a", "verdict": "PROMOTE", "policyRevision": "pol-a"},
        "extraction": {"decisionId": "dec-b", "verdict": "HOLD", "policyRevision": "pol-b"},
    }
    overridden = adaptive.status_document({**env, adaptive.SWITCH_ENV_VAR: "off"}, {"groups": {}})
    assert overridden["override"] is True
    assert overridden["switch"] == "on"


def test_recommender_window_equals_the_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The floor and maximum age passed to the recommender are the gate's constants.

    ``adaptive`` does not import the gate at module level; the values are read when
    a dispatch ranks.
    """

    from pitwall.agents import adaptive_gate

    captured: dict[str, int | None] = {}
    real = recommend.ObservationRecommender

    class _Capture(real):
        def __init__(
            self,
            floor: int = 10,
            max_age_days: int | None = 30,
            now: str = "2026-12-14T00:00:00Z",
        ) -> None:
            captured["floor"] = floor
            captured["max_age_days"] = max_age_days
            super().__init__(floor=floor, max_age_days=max_age_days, now=now)

    monkeypatch.setattr(recommend, "ObservationRecommender", _Capture)
    # Not the historical 10 and 30. A private copy of those numbers would still pass.
    monkeypatch.setattr(adaptive_gate, "RECOMMENDER_FLOOR", 7)
    monkeypatch.setattr(adaptive_gate, "RECOMMENDER_MAX_AGE_DAYS", 11)
    env = _env(tmp_path)
    _switch_on(env)
    _promote(monkeypatch)
    decided = _decide(env)
    assert decided["reason"] == "applied"
    assert captured == {
        "floor": adaptive_gate.RECOMMENDER_FLOOR,
        "max_age_days": adaptive_gate.RECOMMENDER_MAX_AGE_DAYS,
    }
    assert captured == {"floor": 7, "max_age_days": 11}
    assert adaptive._recommender_window() == (
        adaptive_gate.RECOMMENDER_FLOOR,
        adaptive_gate.RECOMMENDER_MAX_AGE_DAYS,
    )


def test_a_missing_or_raising_gate_store_is_no_promotion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _env(tmp_path)
    _switch_on(env)
    monkeypatch.setitem(sys.modules, "pitwall.agents.adaptive_gate", None)
    assert adaptive._current_verdicts(env) == {}
    _refused(_decide(env), "no-promotion")

    module = types.ModuleType("pitwall.agents.adaptive_gate")

    def _down(_env: Mapping[str, str]) -> dict[str, object]:
        raise RuntimeError("store down")

    module.current_verdicts = _down
    monkeypatch.setitem(sys.modules, "pitwall.agents.adaptive_gate", module)
    assert adaptive._current_verdicts(env) == {}
    _refused(_decide(env), "no-promotion")
    assert _decide(env)["decisionId"] is None


# --- Reason order -----------------------------------------------------------------------------


def test_env_off_is_override_before_the_switch_and_before_a_missing_table(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _env(tmp_path, **{adaptive.SWITCH_ENV_VAR: "off"})
    _switch_on(env)
    _promote(monkeypatch)
    _refused(_decide(env), "override")
    assert _decide(env)["cohortPercent"] == 20
    # No table: the env override still wins, and a switch that is merely on does not opt the group in.
    bare = _decide(env, opted=False)
    _refused(bare, "override")
    assert bare["cohortPercent"] is None
    plain = _env(tmp_path / "plain")
    _switch_on(plain)
    _refused(_decide(plain, opted=False), "not-opted-in")


def test_a_missing_switch_on_an_opted_in_group_is_switch_off_before_the_class(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _env(tmp_path)
    _promote(monkeypatch)
    record = _decide(env, table=_opted("extraction"))
    _refused(record, "switch-off")
    assert record["cohortPercent"] == 20
    assert not adaptive.switch_path(env).exists()
    # The class is not the one that failed: the switch was off first.
    _switch_on(env)
    _refused(_decide(env, table=_opted("extraction")), "not-opted-in")


def test_an_unknown_or_default_task_class_matches_only_a_real_opt_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _env(tmp_path)
    _switch_on(env)
    _promote(monkeypatch, {"other": _Verdict("PROMOTE", "other")})
    _refused(_decide(env, table=_opted("other"), task=_task("other", "invalid")), "not-opted-in")
    # default ``other`` is a real class, so a PROMOTE is past not-opted-in. No rows, so it abstains.
    # invalid ``other`` never gets that far, even when the table lists ``other``.
    held = _decide(env, table=_opted("other"), task=_task("other", "default"), observations=[])
    assert held["reason"] == "abstained"


def test_hold_and_a_mismatched_promote_are_no_promotion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _env(tmp_path)
    _switch_on(env)
    _promote(monkeypatch, {CLASS: _Verdict("HOLD", decision_id="held", policy_revision="pol-h")})
    held = _decide(env)
    _refused(held, "no-promotion")
    assert (held["decisionId"], held["policyRevision"], held["cohortPercent"]) == (
        "held",
        "pol-h",
        20,
    )

    _promote(
        monkeypatch, {"extraction": _Verdict("PROMOTE", "extraction", "other-id", "other-pol")}
    )
    mismatched = _decide(env)
    _refused(mismatched, "no-promotion")
    assert mismatched["decisionId"] is None
    assert mismatched["policyRevision"] is None


def test_cohort_boundary_uses_the_configured_percent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _env(tmp_path)
    _switch_on(env)
    _promote(monkeypatch)
    outside = _decide(env, group_id=OUTSIDE_20)
    _refused(outside, "outside-cohort")
    assert (outside["decisionId"], outside["policyRevision"]) == ("dec-1", "rev-1")
    assert _bucket(EDGE_IN_20) == 19
    applied = _decide(env, group_id=EDGE_IN_20)
    assert applied["applied"] is True
    assert applied["reason"] == "applied"
    assert applied["appliedOrder"] == [MEMBERS[2], MEMBERS[1], MEMBERS[0]]
    assert "ranked-by-cost-per-accepted" in applied["recommenderReasons"]

    # Omitting the percent uses 10. Bucket 9 is inside; bucket 10 is not.
    inside_default = _decide(env, group_id=EDGE_IN_10, table=_opted(cohort=None))
    assert inside_default["applied"] is True
    assert inside_default["cohortPercent"] == 10
    outside_default = _decide(env, group_id=OUTSIDE_10, table=_opted(cohort=None))
    _refused(outside_default, "outside-cohort")
    assert outside_default["cohortPercent"] == 10


def test_sparse_and_stale_labels_abstain(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = _env(tmp_path)
    _switch_on(env)
    _promote(monkeypatch)
    sparse_rows = (
        _rows(MEMBERS[0], 9, cost=0.02)
        + _rows(MEMBERS[1], 10, cost=0.01)
        + _rows(MEMBERS[2], 10, cost=0.001)
    )
    sparse = _decide(env, observations=sparse_rows)
    _refused(sparse, "abstained")
    assert "sparse-evidence" in sparse["recommenderReasons"]

    stale_rows = _ranked(*MEMBERS)
    old = "2020-01-01T00:00:00Z"
    stale_rows = [Observation(**{**row.__dict__, "recorded_at": old}) for row in stale_rows]
    stale = _decide(env, observations=stale_rows)
    _refused(stale, "abstained")
    assert "stale-evidence" in stale["recommenderReasons"]


def test_the_recommender_clock_is_the_observation_clock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Rows that are fresh for the injected clock and stale for the recommender's default clock."""

    env = _env(tmp_path)
    _switch_on(env)
    _promote(monkeypatch)
    monkeypatch.setattr(recommend, "_clock", lambda _now: "2026-11-20T00:00:00.000Z")
    rows = _rows(MEMBERS[0], 10, cost=0.02, recorded_at="2026-11-01T00:00:00Z")
    rows += _rows(MEMBERS[1], 10, cost=0.01, recorded_at="2026-11-01T00:00:00Z")
    rows += _rows(MEMBERS[2], 10, cost=0.001, recorded_at="2026-11-01T00:00:00Z")
    record = _decide(env, observations=rows)
    assert record["applied"] is True
    assert record["appliedOrder"][0] == MEMBERS[2]


def test_an_unknown_price_does_not_apply_a_cost_ranking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _env(tmp_path)
    _switch_on(env)
    _promote(monkeypatch)
    rows = (
        _rows(MEMBERS[0], 10, cost=0.02)
        + _rows(MEMBERS[1], 10, cost=0.01)
        + _rows(MEMBERS[2], 10, cost=None)
    )
    record = _decide(env, observations=rows)
    _refused(record, "abstained")
    assert "unknown-price" in record["recommenderReasons"]
    # Bounded charges still rank, and the cheapest eligible member goes first.
    bounded = _decide(env, observations=_ranked(*MEMBERS))
    assert bounded["applied"] is True
    assert bounded["appliedOrder"] == [MEMBERS[2], MEMBERS[1], MEMBERS[0]]


def test_only_eligible_members_are_reordered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _env(tmp_path)
    _switch_on(env)
    _promote(monkeypatch)
    record = _decide(env, eligible=[MEMBERS[0], MEMBERS[1]])
    assert record["applied"] is True
    # middle is cheaper than first; the ineligible last member stays at the end.
    assert record["appliedOrder"] == [MEMBERS[1], MEMBERS[0], MEMBERS[2]]


def test_missing_or_changed_identity_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _env(tmp_path)
    _switch_on(env)
    _promote(monkeypatch)
    rows = _ranked(*MEMBERS)
    missing = _decide(env, observations=rows, identities={})
    _refused(missing, "identity-drift")
    assert "ranked-by-cost-per-accepted" in missing["recommenderReasons"]

    changed_model = _decide(
        env, observations=rows, identities=_identities(MEMBERS, model="other-model")
    )
    _refused(changed_model, "identity-drift")
    changed_harness = _decide(
        env, observations=rows, identities=_identities(MEMBERS, harness="codex")
    )
    _refused(changed_harness, "identity-drift")

    # An ineligible member's identity is not consulted.
    identities = _identities([MEMBERS[0], MEMBERS[1]])
    kept = _decide(env, eligible=[MEMBERS[0], MEMBERS[1]], observations=rows, identities=identities)
    assert kept["applied"] is True
    assert kept["appliedOrder"] == [MEMBERS[1], MEMBERS[0], MEMBERS[2]]


def test_labels_of_stopped_runs_never_enable_adaptation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _env(tmp_path)
    root = state_root(env)
    _switch_on(env)
    _promote(monkeypatch)
    stamp = datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    for _ in range(10):
        _label(env, _run(root, spec=MEMBERS[0], cost=0.05), recorded_at=stamp)
        stopped = _run(root, spec=MEMBERS[2], cost=0.001)
        evidence = json.loads((stopped / result.EVIDENCE_FILE).read_text(encoding="utf-8"))
        evidence["control"] = "stopped"
        (stopped / result.EVIDENCE_FILE).write_text(
            json.dumps(evidence, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        _label(env, stopped, recorded_at=stamp)
    record = _decide(env, eligible=[MEMBERS[0], MEMBERS[2]], load=True, observations=None)
    _refused(record, "abstained")
    assert "sparse-evidence" in record["recommenderReasons"]
    # Counted, those stopped rows would have put the cheap member first.
    assert record["appliedOrder"][0] == MEMBERS[0]


# --- Profile validation -----------------------------------------------------------------------


def test_validation_accepts_an_adaptive_table_and_rejects_a_bad_one() -> None:
    kept = _validate({"g": {"members": ["beta", "alpha"]}})
    assert kept["groups"] == {"g": {"members": ["beta", "alpha"]}}

    normalized = _validate(
        {"g": {"members": ["beta", "alpha"], "adaptive": {"classes": ["tool-use", CLASS]}}}
    )
    assert normalized["groups"]["g"]["adaptive"] == {
        "classes": ["tool-use", CLASS],
        "cohortPercent": 10,
    }
    rendered = profiles.profiles_toml.render(normalized)
    assert (
        profiles.validate_profiles(profiles.profiles_toml.parse(rendered), registry=load_registry())
        == normalized
    )

    explicit = _validate(
        {
            "g": {
                "members": ["alpha", "beta"],
                "adaptive": {"classes": [CLASS], "cohortPercent": 1},
            }
        }
    )
    assert explicit["groups"]["g"]["adaptive"]["cohortPercent"] == 1
    top = _validate(
        {"g": {"members": ["alpha", "beta"], "adaptive": {"classes": [CLASS], "cohortPercent": 20}}}
    )
    assert top["groups"]["g"]["adaptive"]["cohortPercent"] == 20

    def rejected(groups: dict[str, Any], message: str) -> None:
        with pytest.raises(profiles.ProfilesError, match=message):
            _validate(groups)

    rejected({"g": {"members": ["alpha", "beta"], "note": True}}, "unknown key 'note'")
    rejected(
        {"g": {"members": ["alpha", "beta"], "adaptive": {"classes": [CLASS], "note": True}}},
        "unknown key 'note'",
    )
    rejected({"g": {"members": ["alpha", "beta"], "adaptive": []}}, "adaptive must be an object")
    rejected({"g": {"members": ["alpha", "beta"], "adaptive": {"classes": []}}}, "one or more")
    rejected(
        {"g": {"members": ["alpha", "beta"], "adaptive": {"classes": [CLASS, CLASS]}}},
        "must be unique",
    )
    rejected(
        {"g": {"members": ["alpha", "beta"], "adaptive": {"classes": ["nope"]}}},
        "unknown task class 'nope'",
    )
    for cohort in (0, 21, True, 1.5, "10"):
        rejected(
            {
                "g": {
                    "members": ["alpha", "beta"],
                    "adaptive": {"classes": [CLASS], "cohortPercent": cohort},
                }
            },
            "cohortPercent must be an integer from 1 to 20",
        )


# --- Dispatch ---------------------------------------------------------------------------------


def _write_group(
    sandbox: ShimSandbox,
    *,
    cohort: int = 20,
    classes: Sequence[str] = (CLASS,),
    member_env: Mapping[str, Mapping[str, str]] | None = None,
    adaptive_table: bool = True,
) -> Path:
    routes = _routes(sandbox.root)
    if adaptive_table:
        table: dict[str, Any] = {"classes": list(classes), "cohortPercent": cohort}
        routes["groups"][GROUP]["adaptive"] = table
    if member_env:
        for name, updates in member_env.items():
            routes["models"][name]["env"].update(dict(updates))
    sandbox.write_routes(routes)
    return _harness(sandbox)


def _group_env(sandbox: ShimSandbox, group_id: str, **extra: str) -> dict[str, str]:
    return sandbox.environment(
        ROUTE_LOCAL_KEY="sk-local",
        PITWALL_AGENTS_TASK_CLASS=CLASS,
        PITWALL_AGENTS_DISPATCH_ID=group_id,
        **extra,
    )


def _dispatch(
    sandbox: ShimSandbox,
    env: Mapping[str, str],
    *args: str,
    cwd: Path | None = None,
    monkeypatch: pytest.MonkeyPatch | None = None,
) -> int:
    if cwd is not None and monkeypatch is not None:
        monkeypatch.chdir(cwd)
    return profiles_resolve.dispatch_profile(
        [GROUP, str(sandbox.prompt(PROMPT)), *args], environ=dict(env)
    )


def _group_decision(env: Mapping[str, str], group_id: str) -> dict[str, Any]:
    return json.loads(
        profiles_resolve.group_decision_path(env, group_id).read_text(encoding="utf-8")
    )


def test_a_group_without_the_table_keeps_the_observation_fingerprint() -> None:
    off, on = _both(policy=POLICY, seed=_ranked_store)

    assert off.fingerprint == on.fingerprint
    record = off.fingerprint["group"]["decision"]["adaptive"]
    assert record["reason"] == "not-opted-in"
    assert record["applied"] is False
    assert record["appliedOrder"] == record["configuredOrder"] == MEMBERS
    assert off.fingerprint["markers"] == {"obs-first": True, "obs-middle": False, "obs-last": False}
    assert all(not str(path).startswith("adaptive/") for path in off.fingerprint["state_files"])


def test_an_ineligible_member_is_not_moved_ahead_or_launched(
    sandbox: ShimSandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    call_log = _write_group(sandbox)
    env = _group_env(sandbox, INSIDE_20)
    _rest_last(env, state_root(env))
    _switch_on(env)
    _promote(monkeypatch)

    assert _dispatch(sandbox, env) == 0
    decision = _group_decision(env, INSIDE_20)
    record = decision["adaptive"]
    assert record["applied"] is True
    assert record["reason"] == "applied"
    assert record["appliedOrder"] == [MEMBERS[1], MEMBERS[0], MEMBERS[2]]
    assert decision["chosen"]["route"] == MEMBERS[1]
    assert decision["chosen"]["position"] == 1
    assert {name: _marker(sandbox.root, name).exists() for name in MEMBERS} == {
        MEMBERS[0]: False,
        MEMBERS[1]: True,
        MEMBERS[2]: False,
    }
    assert call_log.read_text(encoding="utf-8").splitlines() == [
        f"-m {MODEL} --output-format json --prompt {PROMPT.strip()}"
    ]


def test_failover_uses_the_applied_order_then_attempts_the_resting_member(
    sandbox: ShimSandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_group(
        sandbox,
        member_env={name: {"FAKE_STDOUT": F1_CODEX, "FAKE_EXIT": "1"} for name in MEMBERS[:2]},
    )
    env = _group_env(sandbox, INSIDE_20)
    _rest_last(env, state_root(env))
    _switch_on(env)
    _promote(monkeypatch)
    repository = git_repository(sandbox)
    base = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repository, text=True).strip()
    env["PITWALL_AGENTS_REPLAY_BASE"] = base

    code = _dispatch(
        sandbox,
        env,
        "--routing-task-mode=read",
        "--routing-workspace=isolated",
        f"--routing-base={base}",
        cwd=repository,
        monkeypatch=monkeypatch,
    )

    assert code == 0
    decision = _group_decision(env, INSIDE_20)
    assert decision["adaptive"]["appliedOrder"] == [MEMBERS[1], MEMBERS[0], MEMBERS[2]]
    assert [item["route"] for item in decision["members"]] == [MEMBERS[1], MEMBERS[0], MEMBERS[2]]
    first, second, last = decision["members"]
    assert first["outcome"] != "usable" and second["outcome"] != "usable"
    assert last["rest"] is not None and last["skipReasons"] == []
    assert decision["chosen"]["route"] == MEMBERS[2]
    assert decision["chosen"]["position"] == 3
    assert {name: _marker(sandbox.root, name).exists() for name in MEMBERS} == {
        MEMBERS[0]: True,
        MEMBERS[1]: True,
        MEMBERS[2]: True,
    }


def test_an_ambiguous_failure_does_not_hand_over_under_the_applied_order(
    sandbox: ShimSandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    call_log = _write_group(
        sandbox,
        member_env={MEMBERS[2]: {"FAKE_STDOUT": F1_CODEX, "FAKE_EXIT": "1"}},
    )
    env = _group_env(sandbox, INSIDE_20)
    _ranked_store(env, state_root(env))
    _switch_on(env)
    _promote(monkeypatch)

    assert _dispatch(sandbox, env, "--routing-workspace=shared") == 1
    decision = _group_decision(env, INSIDE_20)
    assert decision["adaptive"]["reason"] == "applied"
    assert decision["adaptive"]["appliedOrder"][0] == MEMBERS[2]
    assert decision["chosen"] is None
    assert [item["route"] for item in decision["members"]] == [MEMBERS[2]]
    assert {name: _marker(sandbox.root, name).exists() for name in MEMBERS} == {
        MEMBERS[0]: False,
        MEMBERS[1]: False,
        MEMBERS[2]: True,
    }
    assert len(call_log.read_text(encoding="utf-8").splitlines()) == 1


def test_adaptation_launches_exactly_one_provider(
    sandbox: ShimSandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    call_log = _write_group(sandbox)
    env = _group_env(sandbox, INSIDE_20)
    _ranked_store(env, state_root(env))
    _switch_on(env)
    _promote(monkeypatch)
    seeded = {path.name for path in (state_root(env) / "runs").iterdir()}

    assert _dispatch(sandbox, env) == 0
    decision = _group_decision(env, INSIDE_20)
    assert decision["adaptive"]["applied"] is True
    assert decision["chosen"]["route"] == MEMBERS[2]
    assert decision["chosen"]["position"] == 1
    launched = {path.name for path in (state_root(env) / "runs").iterdir()} - seeded
    assert len(launched) == 1
    assert len(call_log.read_text(encoding="utf-8").splitlines()) == 1
    assert {name: _marker(sandbox.root, name).exists() for name in MEMBERS}[MEMBERS[2]] is True
    assert _marker(sandbox.root, MEMBERS[0]).exists() is False


def test_a_failing_adaptation_leaves_configured_order(
    sandbox: ShimSandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _boom(**_kwargs: object) -> dict[str, Any]:
        raise RuntimeError("adapt failed")

    monkeypatch.setattr(adaptive, "decide_order", _boom)
    _write_group(sandbox)
    env = _group_env(sandbox, INSIDE_20)
    _ranked_store(env, state_root(env))
    _switch_on(env)

    assert _dispatch(sandbox, env) == 0
    decision = _group_decision(env, INSIDE_20)
    record = decision["adaptive"]
    assert record["applied"] is False
    assert record["reason"] == "error"
    assert record["appliedOrder"] == record["configuredOrder"] == MEMBERS
    assert record["recommenderReasons"] == []
    assert decision["chosen"]["route"] == MEMBERS[0]
    assert _marker(sandbox.root, MEMBERS[0]).exists() is True
    assert _marker(sandbox.root, MEMBERS[2]).exists() is False


def test_account_names_and_credentials_are_redacted(
    sandbox: ShimSandbox, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    account = "acct-corp-42"
    secret = "sk-adaptive-secret-value"
    other = "local-ok"
    routes = {
        "schemaVersion": 1,
        "defaults": {"harness": "opencode", "endpointHarness": "qwen"},
        "endpoints": {
            "ep-a": {"baseUrl": "http://127.0.0.1:8011/v1", "apiKeyEnv": "ROUTE_LOCAL_KEY"},
            "ep-b": {"baseUrl": "http://127.0.0.1:8012/v1", "apiKeyEnv": "ROUTE_LOCAL_KEY"},
        },
        "models": {
            account: {
                "model": MODEL,
                "harness": HARNESS,
                "endpoint": "ep-a",
                "account": account,
                "env": {"FAKE_PID_FILE": str(sandbox.root / "account.marker")},
            },
            other: {
                "model": MODEL,
                "harness": HARNESS,
                "endpoint": "ep-b",
                "env": {"FAKE_PID_FILE": str(sandbox.root / "other.marker")},
            },
        },
        "groups": {
            "g": {
                "members": [other, account],
                "adaptive": {"classes": [CLASS], "cohortPercent": 20},
            }
        },
    }
    sandbox.write_routes(routes)
    sandbox.install_harness("qwen")
    env = sandbox.environment(
        ROUTE_LOCAL_KEY=secret,
        PITWALL_AGENTS_TASK_CLASS=CLASS,
        PITWALL_AGENTS_DISPATCH_ID=INSIDE_20,
    )
    root = state_root(env)
    stamp = datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    for _ in range(10):
        _label(env, _run(root, spec=other, cost=0.02), recorded_at=stamp)
        _label(env, _run(root, spec=account, cost=0.001), recorded_at=stamp)
    _switch_on(env)
    _promote(monkeypatch)
    before = _tree_digest(tmp_path)

    registry = load_registry()
    config = profiles.load_profiles(env, registry=registry)
    trace = route_explain.explain("g", env=env, config=config, registry=registry, home=sandbox.home)
    explained = profiles_resolve.explain_adaptive(
        "g", env=env, config=config, trace=trace, group_id=INSIDE_20
    )
    rendered = profiles_resolve.render_adaptive_text(explained)
    assert _tree_digest(tmp_path) == before
    assert explained["applied"] is True
    assert explained["appliedOrder"][0] == "[REDACTED_ACCOUNT]"
    assert account not in json.dumps(explained)
    assert secret not in json.dumps(explained)
    assert account not in rendered
    assert secret not in rendered

    code = profiles_resolve.dispatch_profile(["g", str(sandbox.prompt(PROMPT))], environ=env)
    assert code == 0
    text = profiles_resolve.group_decision_path(env, INSIDE_20).read_text(encoding="utf-8")
    assert account not in text
    assert secret not in text
    document = json.loads(text)
    assert document["adaptive"]["appliedOrder"][0] == "[REDACTED_ACCOUNT]"
    assert document["chosen"]["route"] == "[REDACTED_ACCOUNT]"


def test_explain_matches_the_decision_and_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _forbid_exec_and_network(monkeypatch)
    env = _base_env(tmp_path, PITWALL_AGENTS_TASK_CLASS=CLASS)
    routes = _routes(tmp_path)
    routes["groups"][GROUP]["adaptive"] = {"classes": [CLASS], "cohortPercent": 20}
    _write_toml_profiles(tmp_path, env, routes)
    _ranked_store(env, state_root(env))
    _switch_on(env)
    _promote(monkeypatch)
    monkeypatch.setattr(os, "environ", env)
    registry = load_registry()
    config = profiles.load_profiles(env, registry=registry)
    trace = route_explain.explain(
        GROUP, env=env, config=config, registry=registry, home=Path(env["HOME"])
    )
    before = _tree_digest(tmp_path)

    record = profiles_resolve.explain_adaptive(
        GROUP, env=env, config=config, trace=trace, group_id=INSIDE_20
    )
    text = profiles_resolve.render_adaptive_text(record)

    assert _tree_digest(tmp_path) == before
    assert list(state_root(env).glob("groups/*.decision.json")) == []
    assert record["applied"] is True
    assert record["appliedOrder"] == [MEMBERS[2], MEMBERS[1], MEMBERS[0]]
    assert "reason=applied" in text
    assert MEMBERS[2] in text
    direct = _decide(env, group_id=INSIDE_20, load=True)
    assert direct["reason"] == record["reason"]
    assert direct["appliedOrder"] == record["appliedOrder"]
    outside = profiles_resolve.explain_adaptive(
        GROUP, env=env, config=config, trace=trace, group_id=OUTSIDE_20
    )
    assert outside["reason"] == "outside-cohort"
    assert outside["appliedOrder"] == MEMBERS

    assert cli.main(["profiles", "resolve", GROUP, "--explain", "--json"]) == 0
    assert list(state_root(env).glob("groups/*.decision.json")) == []
