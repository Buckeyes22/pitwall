"""Observation mode records the recommender's choice and never changes routing (R22-B).

The dispatch proofs run the same route group, or the same one route, twice: in fresh
sandboxes, with identical routes, prompt, policy and outcome labels, once with observation
mode off and once on. Everything routing wrote is then compared once ids, times, durations and
process identities are taken out. The record tests build an outcome store by hand and read it
in process.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, NoReturn

import pytest

from pitwall.agents import (
    cli,
    outcome_labels,
    profiles_resolve,
    recommend,
    rests,
    result,
    route_explain,
)
from pitwall.agents.failure import Failure
from pitwall.agents.paths import state_root
from pitwall.agents.profiles_resolve import OBSERVE_ENV_VAR, TASK_CLASS_ENV_VAR
from pitwall.agents.recommend import Observation, ObservationRecommender
from tests.agents.shim_test_support import FIXTURE, ShimSandbox
from tests.agents.test_outcome_labels import _workflow_task
from tests.agents.test_route_explain import (
    _base_env,
    _forbid_exec_and_network,
    _write_toml_profiles,
)

NOW = "2026-12-14T00:00:00Z"
#: The same instant as the label store records it.
STAMP = "2026-12-14T00:00:00.000Z"
SIX_WEEKS_AGO = "2026-11-01T00:00:00Z"
GROUP = "obs-group"
MEMBERS = ["obs-first", "obs-middle", "obs-last"]
MODEL = "qwen3-coder"
RANKED = "ranked-by-cost-per-accepted"
PROMPT = "observation mode proof\n"
POLICY = {"schemaVersion": 1, "maxAttempts": 3}
ENV: dict[str, str] = {"PITWALL_AGENTS_STATE_HOME": "/unused"}
#: The observation record's keys, in order: the recommender's comparison, then what routing did.
KEYS = [
    "schemaVersion",
    "mode",
    "hypothetical",
    "taskClass",
    "taskClassSource",
    "configuredOrder",
    "eligible",
    "proposedOrder",
    "abstained",
    "reasons",
    "floor",
    "maxAgeDays",
    "excluded",
    "candidates",
    "availability",
    "chosen",
    "wouldDiffer",
    "note",
]
ADDED_KEYS = {
    "mode",
    "hypothetical",
    "taskClassSource",
    "eligible",
    "availability",
    "chosen",
    "wouldDiffer",
}
CANDIDATE_KEYS = [
    "route",
    "n",
    "stale",
    "identityChanged",
    "accepted",
    "firstAttemptAccepted",
    "firstAttemptRate",
    "firstAttemptWilson",
    "costPerAcceptedUsd",
    "unknownPrice",
    "medianElapsedMs",
]
_ABSENT = object()


# --- An outcome store built by hand ----------------------------------------------------------


def _env(tmp_path: Path, **extra: str) -> dict[str, str]:
    return {
        "HOME": str(tmp_path / "home"),
        "PITWALL_AGENTS_STATE_HOME": str(tmp_path / "state"),
        **extra,
    }


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _json(document: Any) -> bytes:
    return (json.dumps(document, indent=2, sort_keys=True) + "\n").encode("utf-8")


def _run(
    root: Path,
    *,
    spec: str | None = "route-a",
    cost: float | None = 0.01,
    usage: bool = True,
    wall_ms: int = 1000,
    reported_model: str | None = MODEL,
    workflow_id: str | None = None,
    task_id: str | None = None,
) -> Path:
    """One finished run directory with the files the dispatcher writes, and a charge.

    ``usage`` says whether the run reports one at all; ``cost`` is the charge it reports, and
    ``None`` is a charge nobody knows. The run is written whole, so the label store keeps
    trusting it.
    """

    dispatch_id = str(uuid.uuid4())
    run = root / "runs" / dispatch_id
    run.mkdir(parents=True)
    stdout = f"final answer {dispatch_id}\n".encode()
    name, _, harness = (spec or "").partition("@")
    document: dict[str, Any] = {
        "schemaVersion": 1,
        "dispatchId": dispatch_id,
        "workflowId": workflow_id,
        "taskId": task_id,
        "provider": harness or "qwen",
        "model": "resolved/" + MODEL,
        "requestedModel": MODEL,
        "effort": None,
        "arguments": ["exec"],
        "providerVersion": "1.0.0",
        "status": "succeeded",
        "outcome": "ok",
        "createdAt": "2026-12-01T00:00:00.000Z",
        "startedAt": "2026-12-01T00:00:01.000Z",
        "finishedAt": "2026-12-01T00:00:02.000Z",
        "wallMs": wall_ms,
        "exitCode": 0,
        "signal": None,
        "timeout": {"seconds": None, "expired": False},
        "sentinel": {"emitted": True, "exit": 0},
        "workspace": {"mode": "shared", "path": "/tmp/repo"},
        "output": {
            "stdout": {"bytes": len(stdout), "sha256": _sha256(stdout)},
            "stderr": {"bytes": 0, "sha256": _sha256(b"")},
        },
        "artifacts": {},
        "integration": {"status": "not_applied", "appliedAt": None, "target": None},
    }
    if spec is not None:
        document["route"] = {
            "spec": spec,
            "name": name,
            "harness": harness or "qwen",
            "model": MODEL,
            "endpointHost": None,
        }
    if usage:
        document["usage"] = {
            "inputTokens": 10,
            "outputTokens": 5,
            "cacheReadTokens": None,
            "cacheWriteTokens": None,
            "reasoningTokens": None,
            "totalTokens": 15,
            "costUsd": cost,
            "complete": True,
            "source": "fixture",
        }
    (run / "result.json").write_bytes(_json(document))
    (run / result.EVIDENCE_FILE).write_bytes(
        _json(
            {
                "schemaVersion": 2,
                "policyVersion": result.POLICY_VERSION,
                "dispatchId": dispatch_id,
                "resultDigest": result.result_digest(document),
                "answerDigest": _sha256(stdout),
                "reportedModel": reported_model,
                "childExit": 0,
                "strictIdentity": False,
                "response": "valid",
                "identity": "match" if reported_model else "unknown",
                "control": "completed",
                "persistence": "appended",
                "expected": "answer",
            }
        )
    )
    (run / "completion.json").write_bytes(_json(result.completion(run, 0)))
    (run / "stdout.log").write_bytes(stdout)
    return run


def _label(
    env: dict[str, str],
    run: Path,
    *,
    verdict: str = "accepted",
    source: str = "human",
    task_class: str = "code-repair",
    recorded_at: str = STAMP,
    reverse: bool = False,
) -> None:
    outcome_labels.record_label(
        env,
        run.name,
        verdict=verdict,
        source=source,
        task_class=task_class,
        reason="wrong answer" if verdict == "rejected" else None,
        now=recorded_at,
    )
    if reverse:
        outcome_labels.record_reversal(env, run.name, reason="rollback", now=recorded_at)


def _loaded(env: Mapping[str, str], *, now: str = NOW) -> list[Observation]:
    """The store's observations in a stable order, because the current view sorts by dispatch id."""

    def key(row: Observation) -> tuple[Any, ...]:
        return (
            row.route,
            row.accepted,
            row.first_attempt,
            -1.0 if row.cost_usd is None else row.cost_usd,
            row.elapsed_ms,
            row.recorded_at,
        )

    return sorted(recommend.load_observations(env, now=now), key=key)


def _seen(
    route: str,
    index: int = 0,
    *,
    accepted: bool = True,
    cost: float | None = 0.01,
    recorded_at: str = NOW,
) -> Observation:
    """One observation of ``code-repair``: fresh, accepted, ``100`` ms per index."""

    return Observation(
        task_class="code-repair",
        route=route,
        harness="qwen",
        model=MODEL,
        accepted=accepted,
        first_attempt=accepted,
        cost_usd=cost,
        elapsed_ms=100 * (index + 1),
        recorded_at=recorded_at,
    )


def _history(
    route: str,
    count: int = 10,
    *,
    accepted: int | None = None,
    cost: float | None = 0.01,
    recorded_at: str = NOW,
) -> list[Observation]:
    """``count`` rows of one route; the first ``accepted`` of them are accepted (default: all)."""

    passing = count if accepted is None else accepted
    return [
        _seen(route, index, accepted=index < passing, cost=cost, recorded_at=recorded_at)
        for index in range(count)
    ]


def _ranked_evidence() -> list[Observation]:
    """``a`` costs 0.04 per accepted attempt, ``b`` 0.02 and ``c`` 0.001."""

    return [
        *_history("a", accepted=5, cost=0.02),
        *_history("b", accepted=5, cost=0.01),
        *_history("c", cost=0.001),
    ]


def _observe(
    monkeypatch: pytest.MonkeyPatch,
    evidence: Sequence[Observation],
    *,
    configured: Sequence[str] = ("a", "b", "c"),
    eligible: Sequence[str] = ("a", "b", "c"),
    chosen: str | None = "a",
    task_class: recommend.TaskClass | None = None,
    availability: Mapping[str, Sequence[str]] | None = None,
    names: Mapping[str, str] | None = None,
    now: str = NOW,
) -> dict[str, Any]:
    """``observe`` over given evidence, with the store replaced by ``evidence``."""

    clocks: list[str | None] = []

    def load(env: Mapping[str, str], *, now: str | None = None) -> list[Observation]:
        clocks.append(now)
        return list(evidence)

    monkeypatch.setattr(recommend, "load_observations", load)
    record = recommend.observe(
        ENV,
        configured=list(configured),
        eligible=list(eligible),
        chosen=chosen,
        task_class=task_class or recommend.TaskClass("code-repair", "env"),
        now=now,
        availability=availability,
        names=names,
    )
    # The evidence is read with the one clock the caller gave.
    assert clocks == [now]
    return record


def _tree(root: Path) -> list[tuple[str, int, int, int]]:
    """Every entry under ``root`` with its mode, size and modification time."""

    if not root.exists():
        return []
    return sorted(
        (
            path.relative_to(root).as_posix(),
            path.lstat().st_mode,
            path.lstat().st_size,
            path.lstat().st_mtime_ns,
        )
        for path in root.rglob("*")
    )


def _tree_digest(root: Path) -> str:
    """What ``load_observations`` must leave alone: every path, mode, size, time and byte."""

    digest = hashlib.sha256()
    for relative, mode, _size, mtime_ns in _tree(root):
        digest.update(f"{relative}\0{mode:o}\0{mtime_ns}\0".encode())
        path = root / relative
        if path.is_file():
            digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


# --- Reading the store -----------------------------------------------------------------------


def test_a_verified_label_is_an_accepted_observation_joined_with_its_run(tmp_path: Path) -> None:
    env = _env(tmp_path)
    run = _run(state_root(env), spec="route-a", cost=0.0125, wall_ms=820)
    _label(env, run, task_class="extraction")

    assert recommend.load_observations(env, now=NOW) == [
        Observation(
            task_class="extraction",
            route="route-a",
            harness="qwen",
            model=MODEL,
            accepted=True,
            first_attempt=True,
            cost_usd=0.0125,
            elapsed_ms=820,
            recorded_at=STAMP,
        )
    ]


def test_rejected_and_reversed_labels_are_not_accepted_and_other_labels_are_no_evidence(
    tmp_path: Path,
) -> None:
    env = _env(tmp_path)
    root = state_root(env)
    accepted = _run(root, cost=0.01, wall_ms=100)
    rejected = _run(root, cost=0.02, wall_ms=200)
    undone = _run(root, cost=0.03, wall_ms=300)
    unresolved = _run(root)
    self_reported = _run(root)
    tampered = _run(root)
    pruned = _run(root)
    _label(env, accepted)
    _label(env, rejected, verdict="rejected")
    _label(env, undone, reverse=True)
    _label(env, unresolved, verdict="unresolved")
    _label(env, self_reported, source="self-report")
    _label(env, tampered)
    (tampered / "stdout.log").write_bytes(b"edited after the label\n")
    _label(env, pruned, verdict="rejected")
    shutil.rmtree(pruned)  # a rejection stands without its run; its charge is then unknown

    rows = _loaded(env)
    assert [(row.accepted, row.cost_usd, row.elapsed_ms) for row in rows] == [
        (False, None, 0),
        (False, 0.02, 200),
        (False, 0.03, 300),
        (True, 0.01, 100),
    ]
    assert {row.recorded_at for row in rows} == {STAMP}
    # The three labels that are no evidence stayed in the store and never became observations.
    assert len(outcome_labels.current_view(env)["labels"]) == 7


def test_an_unknown_charge_stays_unknown_and_abstains(tmp_path: Path) -> None:
    env = _env(tmp_path)
    root = state_root(env)
    no_usage = _run(root, usage=False)
    null_charge = _run(root, cost=None)
    _label(env, no_usage)
    _label(env, null_charge)

    assert [row.cost_usd for row in _loaded(env)] == [None, None]
    record = recommend.observe(
        env,
        configured=["route-a", "route-b"],
        eligible=["route-a", "route-b"],
        chosen="route-a",
        task_class=recommend.TaskClass("code-repair", "env"),
        now=NOW,
    )
    assert record["abstained"] is True
    assert "unknown-price" in record["reasons"]
    assert record["candidates"][0]["costPerAcceptedUsd"] is None


def test_a_dispatch_without_a_route_is_its_requested_model_at_its_harness(tmp_path: Path) -> None:
    env = _env(tmp_path)
    root = state_root(env)
    bare = _run(root, spec=None, reported_model=None)
    _label(env, bare, verdict="rejected")  # an unknown identity can only be rejected
    routed = _run(root, spec="fast@codex")
    _label(env, routed)
    aliased = _run(root, spec="route-a", reported_model="qwen3-coder-alias")
    _label(env, aliased)

    assert [(row.route, row.harness, row.model) for row in _loaded(env)] == [
        ("fast@codex", "codex", MODEL),
        (f"{MODEL}@qwen", "qwen", MODEL),  # no route and no reported model: the requested one
        ("route-a", "qwen", "qwen3-coder-alias"),  # the model the provider reported
    ]


def test_only_a_standalone_dispatch_or_a_first_attempt_is_a_first_attempt(tmp_path: Path) -> None:
    env = _env(tmp_path)
    root = state_root(env)
    standalone = _run(root)
    first = _run(root, workflow_id="wf-one", task_id="t1")
    earlier = _run(root, workflow_id="wf-two", task_id="t2")
    second = _run(root, workflow_id="wf-two", task_id="t2")
    _workflow_task(root, "wf-one", "t1", [first])
    _workflow_task(root, "wf-two", "t2", [earlier, second])
    _label(env, standalone)
    _label(env, first)
    _label(env, earlier, verdict="rejected")
    _label(env, second)

    # A task counts once, through its highest attempt, so ``earlier`` is no observation.
    assert [(row.first_attempt, row.accepted) for row in _loaded(env)] == [
        (False, True),
        (True, True),
        (True, True),
    ]


def test_a_missing_store_is_empty_and_no_directory_is_created(tmp_path: Path) -> None:
    env = _env(tmp_path)
    assert not state_root(env).exists()

    assert recommend.load_observations(env, now=NOW) == []

    assert not state_root(env).exists()


def test_reading_the_evidence_writes_nothing(tmp_path: Path) -> None:
    env = _env(tmp_path, PITWALL_AGENTS_TASK_CLASS="code-repair")
    root = state_root(env)
    for index in range(10):
        _label(env, _run(root, spec="route-a", cost=0.001, wall_ms=100 * (index + 1)))
        _label(
            env,
            _run(root, spec="route-b", cost=0.02),
            verdict="accepted" if index < 5 else "rejected",
        )
    before = _tree_digest(root)
    assert before  # the store and its twenty runs are there to be left alone

    rows = recommend.load_observations(env, now=NOW)
    record = recommend.observe(
        env,
        configured=["route-b", "route-a"],
        eligible=["route-b", "route-a"],
        chosen="route-b",
        task_class=profiles_resolve.observation_task_class(env),
        now=NOW,
    )

    assert _tree_digest(root) == before
    assert len(rows) == 20
    # The class comes from the environment, and the cheaper route is proposed first.
    assert (record["taskClass"], record["taskClassSource"]) == ("code-repair", "env")
    assert (record["proposedOrder"], record["chosen"], record["wouldDiffer"]) == (
        ["route-a", "route-b"],
        "route-b",
        True,
    )


@pytest.mark.parametrize("now", ["yesterday", "", "2026-13-01T00:00:00Z"])
def test_an_unreadable_clock_is_refused_before_the_store_is_read(tmp_path: Path, now: str) -> None:
    env = _env(tmp_path)
    # An unreadable store raises its own error, so a bad clock has to be refused before it.
    (state_root(env) / "outcomes" / "labels.jsonl").mkdir(parents=True)

    with pytest.raises(ValueError, match="now must be an ISO-8601 time"):
        recommend.load_observations(env, now=now)
    with pytest.raises(ValueError, match="now must be an ISO-8601 time"):
        recommend.observe(
            env,
            configured=["route-a"],
            eligible=["route-a"],
            chosen=None,
            task_class=recommend.TaskClass("code-repair", "env"),
            now=now,
        )


@pytest.mark.parametrize(
    ("now", "stale"),
    [
        ("2027-01-13T00:00:00Z", False),  # exactly thirty days later is still fresh
        ("2027-01-13T01:00:00+01:00", False),  # the same instant with an offset
        (datetime(2027, 1, 13, tzinfo=UTC), False),
        (datetime(2027, 1, 13), False),  # a clock without a zone reads as UTC
        ("2027-01-14T00:00:00Z", True),  # thirty-one days later
        ("2027-01-14T01:00:00+01:00", True),
        (datetime(2027, 1, 14), True),
    ],
)
def test_the_clock_is_read_as_utc_and_reaches_the_recommender(
    tmp_path: Path, now: str | datetime, stale: bool
) -> None:
    env = _env(tmp_path)
    for _ in range(10):
        _label(env, _run(state_root(env), spec="route-a"))
    record = recommend.observe(
        env,
        configured=["route-a", "route-b"],
        eligible=["route-a", "route-b"],
        chosen="route-a",
        task_class=recommend.TaskClass("code-repair", "env"),
        now=now,
    )

    assert ("stale-evidence" in record["reasons"]) is stale


# --- The record ------------------------------------------------------------------------------


def test_the_record_is_the_explained_comparison_and_what_routing_did(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    record = _observe(monkeypatch, _ranked_evidence())
    explained = ObservationRecommender(now=NOW).explain(
        "code-repair", ["a", "b", "c"], _ranked_evidence()
    )

    # Exactly the recommender's keys and the seven added ones: nothing projects a result.
    assert list(record) == KEYS
    assert set(record) == set(explained) | ADDED_KEYS
    assert {key: record[key] for key in explained if key != "candidates"} == {
        key: explained[key] for key in explained if key != "candidates"
    }
    assert record["candidates"] == explained["candidates"]
    assert [list(candidate) for candidate in record["candidates"]] == [CANDIDATE_KEYS] * 3
    assert (record["mode"], record["hypothetical"]) == ("observe", True)
    assert (record["taskClass"], record["taskClassSource"]) == ("code-repair", "env")
    assert (record["eligible"], record["proposedOrder"], record["chosen"]) == (
        ["a", "b", "c"],
        ["c", "b", "a"],
        "a",
    )
    assert (record["reasons"], record["wouldDiffer"], record["note"]) == (
        [RANKED],
        True,
        "observation only: routing is unchanged",
    )
    assert record["availability"] == {"a": [], "b": [], "c": []}
    assert [
        (
            item["route"],
            item["n"],
            item["accepted"],
            item["costPerAcceptedUsd"],
            item["medianElapsedMs"],
        )
        for item in record["candidates"]
    ] == [("a", 10, 5, 0.04, 300), ("b", 10, 5, 0.02, 300), ("c", 10, 10, 0.001, 500)]
    # The record is JSON as it is, with no NaN or infinity to round away.
    assert json.loads(json.dumps(record, allow_nan=False)) == record


@pytest.mark.parametrize(
    ("evidence", "eligible", "reason"),
    [
        (_ranked_evidence()[:10], ["a"], "single-candidate"),
        (
            [*_history("a"), *_history("b", count=9), *_history("c")],
            ["a", "b", "c"],
            "sparse-evidence",
        ),
        (
            [*_history("a", recorded_at=SIX_WEEKS_AGO), *_history("b"), *_history("c")],
            ["a", "b", "c"],
            "stale-evidence",
        ),
        (
            [*_history("a"), *_history("b")[:9], _seen("b", 9, cost=None), *_history("c")],
            ["a", "b", "c"],
            "unknown-price",
        ),
        (
            [*_history("a", accepted=0), *_history("b"), *_history("c")],
            ["a", "b", "c"],
            "no-acceptance",
        ),
    ],
)
def test_an_abstention_reports_its_reason_and_leaves_the_eligible_order(
    monkeypatch: pytest.MonkeyPatch,
    evidence: list[Observation],
    eligible: list[str],
    reason: str,
) -> None:
    record = _observe(monkeypatch, evidence, eligible=eligible, chosen=eligible[0])

    assert record["abstained"] is True
    assert reason in record["reasons"]
    assert record["proposedOrder"] == record["eligible"] == record["configuredOrder"] == eligible
    assert record["wouldDiffer"] is False


def test_would_differ_compares_the_first_proposed_route_with_the_one_that_ran(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    evidence = _ranked_evidence()
    assert _observe(monkeypatch, evidence, chosen="c")["wouldDiffer"] is False
    # Nothing ran, or nothing is eligible: there is no choice to differ from.
    assert _observe(monkeypatch, evidence, chosen=None)["wouldDiffer"] is False
    assert _observe(monkeypatch, evidence, eligible=[], chosen="a")["wouldDiffer"] is False
    assert _observe(monkeypatch, evidence, chosen="b")["wouldDiffer"] is True
    # An abstention leaves the configured order, so a failover to the second member still
    # differs from the order's first route.
    sparse = [*_history("a", accepted=5, cost=0.02)[:9], *_history("b"), *_history("c")]
    record = _observe(monkeypatch, sparse, chosen="b")
    assert (record["abstained"], record["proposedOrder"], record["wouldDiffer"]) == (
        True,
        ["a", "b", "c"],
        True,
    )


def test_a_route_outside_eligible_is_never_proposed_however_good_its_evidence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # ``limited`` is the cheapest route by far. Account pressure is availability, not quality:
    # hard eligibility removed it, so it is counted and never named.
    evidence = [*_history("limited", cost=0.0001), *_ranked_evidence()]
    record = _observe(
        monkeypatch,
        evidence,
        eligible=["b", "c"],
        chosen="b",
        availability={"a": ["policy.route_not_allowed"], "limited": ["rest"]},
    )

    assert "limited" not in json.dumps(record)
    assert (record["eligible"], record["proposedOrder"]) == (["b", "c"], ["c", "b"])
    assert [item["route"] for item in record["candidates"]] == ["b", "c"]
    # The routes that stayed out keep their reasons, and their evidence is only counted.
    assert record["availability"] == {"a": ["policy.route_not_allowed"], "b": [], "c": []}
    assert record["excluded"] == 20


def test_eligible_follows_the_configured_order_and_cannot_name_an_unconfigured_route(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    record = _observe(
        monkeypatch, _ranked_evidence(), eligible=["c", "limited", "a", "a"], chosen="a"
    )

    assert (record["eligible"], record["proposedOrder"]) == (["a", "c"], ["c", "a"])
    assert "limited" not in json.dumps(record)
    assert record["availability"] == {"a": [], "b": ["ineligible"], "c": []}


def test_availability_keeps_a_limit_a_rest_and_a_refusal_apart_from_quality(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    evidence = [*_ranked_evidence(), *_history("d", cost=0.0001), *_history("e", cost=0.0001)]
    record = _observe(
        monkeypatch,
        evidence,
        configured=["a", "b", "c", "d", "e"],
        eligible=["a", "b"],
        chosen="a",
        availability={"c": ["policy.route_not_allowed"], "d": ["rest"]},
    )

    assert record["availability"] == {
        "a": [],
        "b": [],
        "c": ["policy.route_not_allowed"],
        "d": ["rest"],
        "e": ["ineligible"],
    }
    # The two eligible routes are ranked on their own evidence; nothing cheaper leaks in.
    # The three routes that stayed out contribute thirty rows that are no evidence here.
    assert (record["eligible"], record["proposedOrder"], record["excluded"]) == (
        ["a", "b"],
        ["b", "a"],
        30,
    )


def test_routes_are_recorded_under_the_names_the_trace_gives_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    evidence = [
        *_history("acct-private-1", accepted=5, cost=0.02),
        *_history("plain", accepted=5, cost=0.01),
        *_history("refused", cost=0.001),
    ]
    record = _observe(
        monkeypatch,
        evidence,
        configured=["acct-private-1", "refused", "plain"],
        eligible=["acct-private-1", "plain"],
        chosen="acct-private-1",
        availability={"refused": ["policy.route_not_allowed"]},
        names={"acct-private-1": "[REDACTED_ACCOUNT]"},
    )

    assert "acct-private-1" not in json.dumps(record)
    assert record["eligible"] == ["[REDACTED_ACCOUNT]", "plain"]
    assert record["proposedOrder"] == ["plain", "[REDACTED_ACCOUNT]"]
    assert record["chosen"] == "[REDACTED_ACCOUNT]"
    assert record["wouldDiffer"] is True  # compared as identities, not as names
    assert [item["route"] for item in record["candidates"]] == ["[REDACTED_ACCOUNT]", "plain"]
    assert record["availability"] == {
        "[REDACTED_ACCOUNT]": [],
        "refused": ["policy.route_not_allowed"],
        "plain": [],
    }


@pytest.mark.parametrize(
    ("value", "argument", "expected"),
    [
        (None, None, ("other", "default")),
        ("", None, ("other", "default")),
        ("code-repair", None, ("code-repair", "env")),
        ("not-a-class", None, ("other", "invalid")),
        ("code-repair", "extraction", ("extraction", "cli")),
        ("code-repair", "not-a-class", ("other", "invalid")),
        (None, "other", ("other", "cli")),
    ],
)
def test_the_task_class_comes_from_the_command_line_then_the_environment(
    value: str | None, argument: str | None, expected: tuple[str, str]
) -> None:
    assert recommend.task_class_from(value, argument=argument) == recommend.TaskClass(*expected)


def test_every_task_class_of_the_label_store_is_accepted_and_nothing_else_is() -> None:
    classes = [recommend.task_class_from(name).name for name in outcome_labels.TASK_CLASSES]
    assert classes == list(outcome_labels.TASK_CLASSES)
    assert recommend.task_class_from("Code-Repair").name == "other"  # a class name is exact
    assert recommend.TASK_CLASS_SOURCES == ("env", "cli", "default", "invalid")


def test_the_task_class_selects_the_evidence_and_its_source_is_recorded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    evidence = _ranked_evidence()
    default = _observe(monkeypatch, evidence, task_class=recommend.TaskClass("other", "default"))
    # Evidence of another class is no evidence for this one.
    assert (default["taskClass"], default["taskClassSource"], default["excluded"]) == (
        "other",
        "default",
        30,
    )
    assert (default["abstained"], default["proposedOrder"]) == (True, ["a", "b", "c"])
    assert [item["n"] for item in default["candidates"]] == [0, 0, 0]
    named = _observe(monkeypatch, evidence, task_class=recommend.TaskClass("code-repair", "cli"))
    assert (named["taskClass"], named["taskClassSource"], named["excluded"]) == (
        "code-repair",
        "cli",
        0,
    )
    assert named["proposedOrder"] == ["c", "b", "a"]


def test_observe_never_calls_order(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(self: ObservationRecommender, *args: object, **kwargs: object) -> None:
        raise AssertionError("order() must not run on a dispatch path")

    monkeypatch.setattr(ObservationRecommender, "order", refuse)
    record = _observe(monkeypatch, _ranked_evidence())

    assert record["proposedOrder"] == ["c", "b", "a"]


# --- The trace adapter -----------------------------------------------------------------------


def _trace(*candidates: dict[str, Any]) -> dict[str, Any]:
    return {
        "candidates": [
            {"position": position, **item} for position, item in enumerate(candidates, 1)
        ]
    }


def test_observe_trace_takes_eligibility_and_availability_from_the_trace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    trace = _trace(
        {"route": "a", "eligible": True, "skipReasons": []},
        {"route": "acct-private-1", "eligible": False, "skipReasons": ["policy.route_not_allowed"]},
        {"route": "c", "eligible": True, "skipReasons": []},
    )
    evidence = [
        *_history("acct-private-1", cost=0.0001),
        *_history("a", accepted=5, cost=0.02),
        *_history("c", accepted=5, cost=0.01),
    ]
    monkeypatch.setattr(recommend, "load_observations", lambda env, *, now=None: list(evidence))
    record = recommend.observe_trace(
        ENV,
        trace=trace,
        specs=["a", "acct-private-1", "c"],
        chosen="a",
        task_class=recommend.TaskClass("code-repair", "env"),
        now=NOW,
    )

    # The refused member has by far the best evidence and is only counted.
    assert (record["eligible"], record["proposedOrder"]) == (["a", "c"], ["c", "a"])
    assert record["availability"] == {
        "a": [],
        "acct-private-1": ["policy.route_not_allowed"],
        "c": [],
    }
    assert record["excluded"] == 10
    assert (record["chosen"], record["wouldDiffer"]) == ("a", True)


@pytest.mark.parametrize(
    ("trace", "specs"),
    [
        (_trace({"route": "a", "eligible": True, "skipReasons": []}), ["a", "b"]),
        (
            _trace(
                {"route": "a", "eligible": True, "skipReasons": []},
                {"route": "a", "eligible": True, "skipReasons": []},
            ),
            ["a", "a"],
        ),
        ({"candidates": [{"route": "a", "eligible": True, "skipReasons": []}]}, ["a"]),
    ],
)
def test_observe_trace_refuses_a_trace_that_does_not_describe_the_routes(
    trace: dict[str, Any], specs: list[str]
) -> None:
    with pytest.raises(ValueError, match="trace"):
        recommend.observe_trace(
            ENV,
            trace=trace,
            specs=specs,
            chosen=None,
            task_class=recommend.TaskClass("code-repair", "env"),
            now=NOW,
        )


# --- The unchanged-routing proof -------------------------------------------------------------


def _routes(root: Path) -> dict[str, Any]:
    """Three routes on as many loopback endpoints, in the order the group tries them.

    Each writes a marker when it runs, so the test can tell which members launched. The
    markers live in ``root/markers``, the directory the fake harness writes its pid into.
    """

    (root / "markers").mkdir(parents=True, exist_ok=True)
    endpoints = {
        f"ep-{member}": {
            "baseUrl": f"http://127.0.0.1:{8001 + index}/v1",
            "apiKeyEnv": "ROUTE_LOCAL_KEY",
        }
        for index, member in enumerate(MEMBERS)
    }
    models = {
        member: {
            "model": MODEL,
            "harness": "qwen",
            "endpoint": f"ep-{member}",
            "env": {"FAKE_PID_FILE": str(_marker(root, member))},
        }
        for member in MEMBERS
    }
    return {
        "schemaVersion": 1,
        "defaults": {"harness": "opencode", "endpointHarness": "qwen"},
        "endpoints": endpoints,
        "models": models,
        "groups": {GROUP: {"members": MEMBERS}},
    }


def _marker(root: Path, member: str) -> Path:
    return root / "markers" / f"{member}.marker"


def _harness(sandbox: ShimSandbox) -> Path:
    """The fake harness behind a call log: one line of argv per provider invocation."""

    call_log = sandbox.root / "calls.log"
    harness = sandbox.bin / "qwen"
    harness.write_text(
        "#!/bin/sh\n"
        f'printf \'%s\\n\' "$*" >> "{call_log}"\n'
        f'exec "{sys.executable}" "{FIXTURE}" "$@"\n',
        encoding="utf-8",
    )
    harness.chmod(0o755)
    return call_log


def _stamp(days: int = 0) -> str:
    """``days`` before the clock the dispatch under test reads."""

    moment = datetime.now(UTC) - timedelta(days=days)
    return moment.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _ranked_store(env: dict[str, str], root: Path, *, days: int = 0, last_rows: int = 10) -> None:
    """Labels that favour the last member, which is the cheapest per accepted attempt."""

    stamp = _stamp(days)
    for index in range(10):
        _label(
            env,
            _run(root, spec="obs-first", cost=0.02),
            verdict="accepted" if index < 5 else "rejected",
            recorded_at=stamp,
        )
        _label(
            env,
            _run(root, spec="obs-middle", cost=0.01),
            verdict="accepted" if index < 5 else "rejected",
            recorded_at=stamp,
        )
    for _ in range(last_rows):
        _label(env, _run(root, spec="obs-last", cost=0.001), recorded_at=stamp)


def _rest_last(env: dict[str, str], root: Path) -> None:
    """The same labels, and the best member resting on its endpoint."""

    _ranked_store(env, root)
    subject = rests.subject_for(
        harness="qwen", model=MODEL, endpoint="ep-obs-last", env=env, home=Path(env["HOME"])
    )
    now = datetime.now(UTC)
    rests.record_failure(
        env,
        subject,
        Failure("rate", now + timedelta(minutes=20), "rate limited"),
        now=now,
        dispatch_id=str(uuid.uuid4()),
        harness="qwen",
        route=None,
    )


_UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_TIMESTAMP = re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})?")
#: What two runs of the same dispatch always differ in and what says nothing about routing:
#: the ids they were given, when they ran, how long they took and which process ran them.
_VOLATILE = frozenset(
    {
        "dispatchId",
        "dispatch_id",
        "groupId",
        "eventId",
        "id",
        "pid",
        "pgid",
        "pidStartIdentity",
        "session",
        "supervisor",
        "harnessProcess",
        "snapshotDigest",
        "createdAt",
        "startedAt",
        "finishedAt",
        "settledAt",
        "pausedAt",
        "timestamp",
        "ts",
        "acceptedAt",
        "setAt",
        "wallMs",
        "wall_ms",
        "wall_s",
        "endToEndMs",
        "otherMs",
        "phasesMs",
        "resources",
    }
)


def _stable(value: Any, root: Path) -> Any:
    """A document with the sandbox's paths, ids, digests and times replaced by their kinds."""

    if isinstance(value, dict):
        return {key: _stable(item, root) for key, item in value.items() if key not in _VOLATILE}
    if isinstance(value, list):
        return [_stable(item, root) for item in value]
    if isinstance(value, str):
        text = value.replace(str(root), "<ROOT>")
        for pattern, token in ((_UUID, "<UUID>"), (_SHA256, "<SHA256>"), (_TIMESTAMP, "<TIME>")):
            text = pattern.sub(token, text)
        return text
    return value


def _read(path: Path) -> Any:
    return json.loads(path.read_bytes())


def _lines(path: Path) -> list[Any]:
    if not path.is_file():
        return []
    return [
        json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()
    ]


@dataclass
class _Dispatch:
    """One route-shim invocation and what it wrote, read before its sandbox was removed."""

    exit: int
    #: Everything routing wrote, with the observation records left out.
    fingerprint: dict[str, Any]
    #: The group decision document's record, or ``_ABSENT``.
    observation: Any
    #: Each run's own decision record, or ``_ABSENT`` for each.
    observations: list[Any]


def _fingerprint(
    sandbox: ShimSandbox,
    env: dict[str, str],
    *,
    route: str,
    group: bool,
    completed: subprocess.CompletedProcess[bytes],
    calls: list[str],
) -> tuple[dict[str, Any], Any, list[Any]]:
    root = state_root(env)
    here = sandbox.root
    dispatch_id = env["PITWALL_AGENTS_DISPATCH_ID"]
    # The runs of this invocation are the ones that carry a decision record; the seeded
    # labels' runs do not.
    runs = sorted(
        (path for path in (root / "runs").iterdir() if (path / "decision.json").is_file()),
        key=lambda path: _read(path / "result.json")["createdAt"],
    )
    decisions = [_read(run / "decision.json") for run in runs]
    observations = [decision.pop("observation", _ABSENT) for decision in decisions]
    results = [_read(run / "result.json") for run in runs]
    if group:
        group_result = _read(root / "groups" / f"{dispatch_id}.json")
        group_decision = _read(profiles_resolve.group_decision_path(env, dispatch_id))
        observation = group_decision.pop("observation", _ABSENT)
        documents: dict[str, Any] | None = {
            "decision": _stable(group_decision, here),
            "result": _stable(group_result, here),
        }
        attempts = [[item["position"], item["route"]] for item in group_result["attempts"]]
        skipped = [
            [item["position"], item["route"], item["kind"]] for item in group_result["skipped"]
        ]
    else:
        observation = _ABSENT
        documents = None
        attempts, skipped = [[1, route]], []
    fingerprint: dict[str, Any] = {
        "exit": completed.returncode,
        "stdout": completed.stdout.decode(),
        "stderr": _stable(completed.stderr.decode(), here),
        "calls": [_stable(call, here) for call in calls],
        "markers": {member: _marker(here, member).exists() for member in MEMBERS},
        "attempts": attempts,
        "skipped": skipped,
        "chosen": None if documents is None else documents["decision"]["chosen"],
        "run_files": sorted(tuple(sorted(path.name for path in run.iterdir())) for run in runs),
        "outputs": [document["output"] for document in results],  # the exact digests
        "results": [_stable(document, here) for document in results],
        "decisions": [_stable(decision, here) for decision in decisions],
        "run_records": [
            {
                name: _stable(_read(run / name), here)
                for name in ("run.json", "control.json", "request.json")
            }
            for run in runs
        ],
        "events": [_stable(_lines(run / "events.jsonl"), here) for run in runs]
        + [_stable(_lines(root / "events.jsonl"), here)],
        "group": documents,
        "ledger": [_stable(row, here) for row in sandbox.ledger_records()],
        "reservations": sorted(
            json.dumps(_stable(_read(path), here), sort_keys=True)
            for path in sorted((root / "policy").glob("*.json"))
        ),
        "state_files": sorted(
            _stable(path.relative_to(root).as_posix(), here) for path in root.rglob("*")
        ),
    }
    return fingerprint, observation, observations


def _dispatch(
    sandbox: ShimSandbox,
    *,
    observe: bool,
    policy: dict[str, Any],
    seed: Callable[[dict[str, str], Path], None],
    route: str = GROUP,
    task_class: str | None = "code-repair",
) -> _Dispatch:
    sandbox.write_routes(_routes(sandbox.root))
    call_log = _harness(sandbox)
    policy_path = sandbox.root / "policy.json"
    policy_path.write_text(json.dumps(policy), encoding="utf-8")
    named = {} if task_class is None else {TASK_CLASS_ENV_VAR: task_class}
    env = sandbox.environment(ROUTE_LOCAL_KEY="sk-local", **named)
    seed(env, state_root(env))
    if observe:
        env[OBSERVE_ENV_VAR] = "1"
    env["PITWALL_AGENTS_DISPATCH_ID"] = str(uuid.uuid4())
    prompt = sandbox.prompt(PROMPT)
    completed = sandbox.run_route([route, str(prompt), f"--routing-policy={policy_path}"], env=env)
    assert completed.returncode == 0, completed.stderr.decode(errors="replace")
    fingerprint, observation, observations = _fingerprint(
        sandbox,
        env,
        route=route,
        group=route == GROUP,
        completed=completed,
        calls=call_log.read_text(encoding="utf-8").splitlines(),
    )
    return _Dispatch(completed.returncode, fingerprint, observation, observations)


def _both(
    *,
    policy: dict[str, Any],
    seed: Callable[[dict[str, str], Path], None],
    route: str = GROUP,
    task_class: str | None = "code-repair",
) -> tuple[_Dispatch, _Dispatch]:
    """The same dispatch with observation mode off and on, each in a fresh sandbox."""

    dispatches: list[_Dispatch] = []
    sandboxes: list[ShimSandbox] = []
    try:
        for observe in (False, True):
            sandbox = ShimSandbox()
            sandboxes.append(sandbox)
            dispatches.append(
                _dispatch(
                    sandbox,
                    observe=observe,
                    policy=policy,
                    seed=seed,
                    route=route,
                    task_class=task_class,
                )
            )
    finally:
        for sandbox in reversed(sandboxes):
            sandbox.cleanup()
    return dispatches[0], dispatches[1]


def test_observation_mode_records_the_recommended_member_and_routing_does_the_same_work() -> None:
    off, on = _both(policy=POLICY, seed=_ranked_store)

    # Routing did the same work and wrote the same records, observation aside.
    assert off.fingerprint == on.fingerprint
    assert off.observation is _ABSENT and off.observations == [_ABSENT]
    assert on.exit == 0
    assert on.fingerprint["calls"] == [f"-m {MODEL} --output-format json --prompt {PROMPT.strip()}"]
    assert on.fingerprint["markers"] == {"obs-first": True, "obs-middle": False, "obs-last": False}
    assert on.fingerprint["attempts"] == [[1, "obs-first"]]
    assert on.fingerprint["chosen"] == {
        "route": "obs-first",
        "harness": "qwen",
        "model": MODEL,
        "position": 1,
    }
    assert on.fingerprint["reservations"]  # the policy scope, its reservation and its budget

    # The record names the last member first, beside the member that ran.
    observation = on.observation
    # It is read back from a JSON file, whose writer sorts its keys.
    assert set(observation) == set(KEYS)
    assert (observation["abstained"], observation["reasons"]) == (False, [RANKED])
    assert observation["proposedOrder"][0] == "obs-last"
    assert observation["proposedOrder"] == ["obs-last", "obs-middle", "obs-first"]
    assert observation["eligible"] == observation["configuredOrder"] == MEMBERS
    assert (observation["chosen"], observation["wouldDiffer"]) == ("obs-first", True)
    assert (observation["mode"], observation["hypothetical"]) == ("observe", True)
    assert (observation["taskClass"], observation["taskClassSource"]) == ("code-repair", "env")
    assert observation["availability"] == {member: [] for member in MEMBERS}
    assert [
        (item["route"], item["n"], item["accepted"], item["costPerAcceptedUsd"])
        for item in observation["candidates"]
    ] == [("obs-first", 10, 5, 0.04), ("obs-middle", 10, 5, 0.02), ("obs-last", 10, 10, 0.001)]
    # A group member's own decision record carries the one-candidate view of its route.
    (member,) = on.observations
    assert (member["abstained"], member["reasons"]) == (True, ["single-candidate"])
    assert (member["eligible"], member["proposedOrder"], member["chosen"]) == (
        ["obs-first"],
        ["obs-first"],
        "obs-first",
    )
    assert member["wouldDiffer"] is False


def test_a_single_route_dispatch_abstains_on_one_candidate_and_does_the_same_work() -> None:
    off, on = _both(policy=POLICY, seed=_ranked_store, route=MEMBERS[0])

    assert off.fingerprint == on.fingerprint
    assert off.observation is _ABSENT and off.observations == [_ABSENT]
    assert on.fingerprint["group"] is None
    (observation,) = on.observations
    # The record is read back from a JSON file, whose writer sorts its keys.
    assert set(observation) == set(KEYS)
    assert (observation["abstained"], observation["reasons"]) == (True, ["single-candidate"])
    assert (observation["eligible"], observation["proposedOrder"], observation["chosen"]) == (
        ["obs-first"],
        ["obs-first"],
        "obs-first",
    )
    assert (observation["wouldDiffer"], observation["availability"]) == (False, {"obs-first": []})
    # However good its evidence, one route is never ranked.
    first = observation["candidates"][0]
    assert (first["route"], first["n"], first["accepted"], first["costPerAcceptedUsd"]) == (
        "obs-first",
        10,
        5,
        0.04,
    )


def test_sparse_evidence_leaves_the_configured_order() -> None:
    off, on = _both(policy=POLICY, seed=lambda env, root: _ranked_store(env, root, last_rows=9))

    assert off.fingerprint == on.fingerprint
    observation = on.observation
    assert (observation["abstained"], observation["reasons"]) == (True, ["sparse-evidence"])
    assert observation["proposedOrder"] == observation["eligible"] == MEMBERS
    assert (observation["chosen"], observation["wouldDiffer"]) == ("obs-first", False)
    assert [item["n"] for item in observation["candidates"]] == [10, 10, 9]


def test_stale_evidence_leaves_the_configured_order() -> None:
    off, on = _both(policy=POLICY, seed=lambda env, root: _ranked_store(env, root, days=40))

    assert off.fingerprint == on.fingerprint
    observation = on.observation
    assert observation["abstained"] is True
    assert "stale-evidence" in observation["reasons"]
    assert observation["proposedOrder"] == observation["eligible"] == MEMBERS
    assert [(item["n"], item["stale"]) for item in observation["candidates"]] == [
        (0, 10),
        (0, 10),
        (0, 10),
    ]


def test_an_unknown_task_class_falls_back_to_other_and_is_recorded_as_invalid() -> None:
    off, on = _both(policy=POLICY, seed=_ranked_store, task_class="not-a-class")

    assert off.fingerprint == on.fingerprint
    observation = on.observation
    assert (observation["taskClass"], observation["taskClassSource"]) == ("other", "invalid")
    # Evidence of another class is no evidence here, so the configured order stands.
    assert observation["abstained"] is True
    assert observation["proposedOrder"] == MEMBERS
    assert [item["n"] for item in observation["candidates"]] == [0, 0, 0]
    assert observation["excluded"] == 30


def test_the_best_labelled_member_a_policy_refuses_is_never_recommended() -> None:
    policy = {"schemaVersion": 1, "maxAttempts": 3, "routes": ["obs-first", "obs-middle"]}
    off, on = _both(policy=policy, seed=_ranked_store)

    assert off.fingerprint == on.fingerprint
    # The group stops at the member that answered, so the refused one is never tried; the
    # trace is what says it was refused.
    assert on.fingerprint["skipped"] == []
    observation = on.observation
    assert observation["eligible"] == ["obs-first", "obs-middle"]
    assert observation["proposedOrder"] == ["obs-middle", "obs-first"]
    assert [item["route"] for item in observation["candidates"]] == ["obs-first", "obs-middle"]
    # It is named once, as unavailable, and its evidence is only counted.
    assert observation["availability"] == {
        "obs-first": [],
        "obs-middle": [],
        "obs-last": ["policy.route_not_allowed"],
    }
    assert observation["excluded"] == 10
    assert (observation["abstained"], observation["chosen"], observation["wouldDiffer"]) == (
        False,
        "obs-first",
        True,
    )


def test_the_best_labelled_member_at_rest_can_be_recommended() -> None:
    off, on = _both(policy=POLICY, seed=_rest_last)

    assert off.fingerprint == on.fingerprint
    # The group stops at the member that answered, so the resting one is never tried; the
    # trace is what says it was resting.
    assert on.fingerprint["skipped"] == []
    observation = on.observation
    assert observation["eligible"] == ["obs-first", "obs-middle", "obs-last"]
    assert observation["proposedOrder"] == ["obs-last", "obs-middle", "obs-first"]
    assert observation["availability"]["obs-last"] == []
    assert [item["route"] for item in observation["candidates"]] == [
        "obs-first",
        "obs-middle",
        "obs-last",
    ]


def test_a_dispatch_without_the_mode_loads_neither_the_recommender_nor_the_evaluation() -> None:
    sandbox = ShimSandbox()
    try:
        sandbox.write_routes(_routes(sandbox.root))
        _harness(sandbox)
        prompt = sandbox.prompt(PROMPT)

        def loaded(observe: bool) -> set[str]:
            env = sandbox.environment(
                ROUTE_LOCAL_KEY="sk-local",
                PITWALL_AGENTS_DISPATCH_ID=str(uuid.uuid4()),
            )
            if observe:
                env[OBSERVE_ENV_VAR] = "1"
            completed = subprocess.run(
                [
                    sys.executable,
                    "-X",
                    "importtime",
                    "-m",
                    "pitwall.agents",
                    "_shim",
                    "route",
                    GROUP,
                    str(prompt),
                ],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            assert completed.returncode == 0, completed.stderr[-600:]
            return {
                line.rsplit("|", 1)[1].strip()
                for line in completed.stderr.splitlines()
                if line.startswith("import time:") and "|" in line
            }

        off, on = loaded(False), loaded(True)
        # The trace was read, and it is the group path's own.
        assert {"pitwall.agents.profiles_resolve", "pitwall.agents.route_explain"} <= off
        assert off.isdisjoint({"pitwall.agents.recommend", "pitwall.agents.evaluation"})
        # With the mode on the recommender and the label store load; the evaluation never does.
        assert {"pitwall.agents.recommend", "pitwall.agents.outcome_labels"} <= on
        assert "pitwall.agents.evaluation" not in on
    finally:
        sandbox.cleanup()


# --- `profiles resolve --explain --observe` --------------------------------------------------


def _explain_setup(tmp_path: Path) -> tuple[dict[str, str], Path]:
    """Profiles with the group, and a label store that favours the last member."""

    env = _base_env(tmp_path, PITWALL_AGENTS_TASK_CLASS="code-repair")
    _write_toml_profiles(tmp_path, env, _routes(tmp_path))
    _ranked_store(env, state_root(env))
    return env, tmp_path / "snapshot.json"


def _snapshot(env: dict[str, str], path: Path) -> None:
    registry, config, home = cli._routes_context()
    route_explain.dump_snapshot(
        route_explain.availability_snapshot(os.environ, config, registry=registry, home=home), path
    )


def _reference(spec: str, snapshot_path: Path) -> tuple[dict[str, Any], str]:
    """What ``profiles resolve --explain`` printed before observation mode existed."""

    registry, config, home = cli._routes_context()
    snapshot = route_explain.load_snapshot(snapshot_path)
    trace = route_explain.explain(
        spec,
        env=os.environ,
        config=config,
        now=snapshot.now,
        policy=None,
        availability=snapshot,
        registry=registry,
        home=home,
    )
    return trace, route_explain.render_explain_text(trace)


def _explain(
    capsys: pytest.CaptureFixture[str], spec: str, snapshot_path: Path, *flags: str
) -> str:
    assert (
        cli.main(
            ["profiles", "resolve", spec, "--explain", "--snapshot", str(snapshot_path), *flags]
        )
        == 0
    )
    return capsys.readouterr().out


def test_explain_without_observe_prints_what_it_printed_before(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _forbid_exec_and_network(monkeypatch)
    env, snapshot_path = _explain_setup(tmp_path)
    monkeypatch.setattr(os, "environ", env)
    _snapshot(env, snapshot_path)
    trace, text = _reference(GROUP, snapshot_path)
    before = _tree_digest(tmp_path)

    assert _explain(capsys, GROUP, snapshot_path) == text
    assert (
        _explain(capsys, GROUP, snapshot_path, "--json")
        == json.dumps(trace, indent=2, sort_keys=True) + "\n"
    )
    assert _tree_digest(tmp_path) == before


def test_explain_with_observe_appends_the_observation_to_the_same_output(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _forbid_exec_and_network(monkeypatch)
    env, snapshot_path = _explain_setup(tmp_path)
    monkeypatch.setattr(os, "environ", env)
    _snapshot(env, snapshot_path)
    trace, text = _reference(GROUP, snapshot_path)
    before = _tree_digest(tmp_path)

    observed = _explain(capsys, GROUP, snapshot_path, "--observe")

    # The explain output comes first and byte for byte; the observation follows it.
    assert observed.startswith(text)
    assert observed != text
    payload = json.loads(_explain(capsys, GROUP, snapshot_path, "--observe", "--json"))
    assert set(payload) == set(trace) | {"observation"}
    assert {key: payload[key] for key in trace} == trace
    observation = payload["observation"]
    # The record is read back from JSON, whose writer sorts its keys.
    assert set(observation) == set(KEYS)
    assert observed == text + profiles_resolve.render_observation_text(observation)
    assert (observation["proposedOrder"], observation["chosen"], observation["wouldDiffer"]) == (
        ["obs-last", "obs-middle", "obs-first"],
        "obs-first",
        True,
    )
    assert (observation["taskClass"], observation["taskClassSource"]) == ("code-repair", "env")
    assert "hypothetical, routing is unchanged" in observed
    assert _tree_digest(tmp_path) == before


def test_observe_takes_its_task_class_from_the_flag_then_the_environment(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _forbid_exec_and_network(monkeypatch)
    env, snapshot_path = _explain_setup(tmp_path)
    for _ in range(10):
        _label(env, _run(state_root(env), spec="obs-middle", cost=0.001), task_class="extraction")
    monkeypatch.setattr(os, "environ", env)
    _snapshot(env, snapshot_path)

    def observation(*flags: str) -> dict[str, Any]:
        return json.loads(_explain(capsys, GROUP, snapshot_path, "--observe", "--json", *flags))[
            "observation"
        ]

    from_env = observation()
    assert (from_env["taskClass"], from_env["taskClassSource"]) == ("code-repair", "env")
    assert from_env["proposedOrder"] == ["obs-last", "obs-middle", "obs-first"]
    # The flag wins, and reads the evidence of its own class: one route has any there, so
    # the comparison abstains and the configured order stands.
    flagged = observation("--task-class", "extraction")
    assert (flagged["taskClass"], flagged["taskClassSource"]) == ("extraction", "cli")
    assert flagged["proposedOrder"] == MEMBERS
    assert [item["n"] for item in flagged["candidates"]] == [0, 10, 0]
    # With neither, the class is ``other`` and there is no evidence for it.
    monkeypatch.delenv(TASK_CLASS_ENV_VAR)
    fallback = observation()
    assert (fallback["taskClass"], fallback["taskClassSource"]) == ("other", "default")
    assert fallback["abstained"] is True


def test_observe_reads_an_invalid_task_class_from_the_environment_as_other(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _forbid_exec_and_network(monkeypatch)
    env, snapshot_path = _explain_setup(tmp_path)
    monkeypatch.setattr(os, "environ", {**env, TASK_CLASS_ENV_VAR: "not-a-class"})
    _snapshot(env, snapshot_path)

    observation = json.loads(_explain(capsys, GROUP, snapshot_path, "--observe", "--json"))[
        "observation"
    ]

    assert (observation["taskClass"], observation["taskClassSource"]) == ("other", "invalid")
    assert observation["proposedOrder"] == MEMBERS


def test_observe_explains_one_route_and_an_unresolvable_name_without_launching_anything(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _forbid_exec_and_network(monkeypatch)
    env, snapshot_path = _explain_setup(tmp_path)
    monkeypatch.setattr(os, "environ", env)
    _snapshot(env, snapshot_path)

    route = json.loads(_explain(capsys, MEMBERS[-1], snapshot_path, "--observe", "--json"))
    assert route["kind"] == "route"
    # The record is read back from JSON, whose writer sorts its keys.
    assert set(route["observation"]) == set(KEYS)
    assert route["observation"]["eligible"] == ["obs-last"]
    assert (route["observation"]["chosen"], route["observation"]["wouldDiffer"]) == (
        "obs-last",
        False,
    )
    assert route["observation"]["candidates"][0]["costPerAcceptedUsd"] == 0.001
    assert "single-candidate" in route["observation"]["reasons"]

    unknown = json.loads(_explain(capsys, "no-such-model", snapshot_path, "--observe", "--json"))
    assert (unknown["kind"], unknown["observation"]["eligible"]) == ("harness", [])
    assert (unknown["observation"]["chosen"], unknown["observation"]["proposedOrder"]) == (None, [])
    assert unknown["observation"]["availability"] == {"no-such-model": ["unresolvable"]}


def test_observe_and_task_class_require_explain_and_each_other(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _forbid_exec_and_network(monkeypatch)
    env, _ = _explain_setup(tmp_path)
    monkeypatch.setattr(os, "environ", env)

    assert cli.main(["profiles", "resolve", MEMBERS[0], "--observe"]) == 64
    assert "--observe requires --explain" in capsys.readouterr().err
    assert cli.main(["profiles", "resolve", MEMBERS[0], "--task-class", "extraction"]) == 64
    assert "--task-class requires --explain" in capsys.readouterr().err
    # The class is a choice, as it is for `outcomes label --class`: an unknown one is a usage error.
    with pytest.raises(SystemExit) as raised:
        cli.main(
            ["profiles", "resolve", MEMBERS[0], "--explain", "--observe", "--task-class", "bogus"]
        )
    assert raised.value.code == 2
    assert "invalid choice" in capsys.readouterr().err


def _explain_setup_unreadable(tmp_path: Path) -> tuple[dict[str, str], Path]:
    """Profiles with the group, and a label store that cannot be read.

    The store is a directory, so reading it fails: the observation cannot be built, and the
    explain output has to stand on its own.
    """

    env = _base_env(tmp_path, PITWALL_AGENTS_TASK_CLASS="code-repair")
    _write_toml_profiles(tmp_path, env, _routes(tmp_path))
    (state_root(env) / "outcomes" / "labels.jsonl").mkdir(parents=True)
    return env, tmp_path / "snapshot.json"


def test_an_unreadable_store_leaves_the_trace_and_the_exit_status(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _forbid_exec_and_network(monkeypatch)
    env, snapshot_path = _explain_setup_unreadable(tmp_path)
    monkeypatch.setattr(os, "environ", env)
    _snapshot(env, snapshot_path)
    _trace, text = _reference(GROUP, snapshot_path)

    plain_status = cli.main(
        ["profiles", "resolve", GROUP, "--explain", "--snapshot", str(snapshot_path)]
    )
    plain = capsys.readouterr()
    assert plain.out == text
    assert plain.err == ""

    observed_status = cli.main(
        [
            "profiles",
            "resolve",
            GROUP,
            "--explain",
            "--observe",
            "--snapshot",
            str(snapshot_path),
        ]
    )
    observed = capsys.readouterr()

    # The trace is printed exactly as without observation mode, and the exit status is the
    # one the command has without it.
    assert observed_status == plain_status == 0
    assert observed.err == ""
    assert observed.out.startswith(text)
    line = observed.out[len(text) :]
    assert line.startswith("observation: unavailable (")
    assert line.endswith(")\n")
    assert "unreadable" in line


def test_an_unreadable_store_leaves_the_json_trace_and_the_exit_status(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _forbid_exec_and_network(monkeypatch)
    env, snapshot_path = _explain_setup_unreadable(tmp_path)
    monkeypatch.setattr(os, "environ", env)
    _snapshot(env, snapshot_path)
    trace, _text = _reference(GROUP, snapshot_path)

    plain_status = cli.main(
        ["profiles", "resolve", GROUP, "--explain", "--json", "--snapshot", str(snapshot_path)]
    )
    plain = capsys.readouterr()
    assert plain.err == ""
    assert json.loads(plain.out) == trace
    assert "observation" not in json.loads(plain.out)

    observed_status = cli.main(
        [
            "profiles",
            "resolve",
            GROUP,
            "--explain",
            "--observe",
            "--json",
            "--snapshot",
            str(snapshot_path),
        ]
    )
    observed = capsys.readouterr()

    assert observed_status == plain_status == 0
    assert observed.err == ""
    payload = json.loads(observed.out)
    # The trace is the trace it is without observation mode; the observation says it is not
    # there.
    assert {key: payload[key] for key in trace} == trace
    assert list(payload["observation"]) == ["unavailable"]
    assert "unreadable" in payload["observation"]["unavailable"]


def test_a_failure_without_a_message_is_reported_by_its_exception_class(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _forbid_exec_and_network(monkeypatch)
    env, snapshot_path = _explain_setup(tmp_path)
    monkeypatch.setattr(os, "environ", env)
    _snapshot(env, snapshot_path)
    trace, text = _reference(GROUP, snapshot_path)

    def fail(*_args: Any, **_kwargs: Any) -> NoReturn:
        raise RuntimeError()

    # The observation builder fails without a message, as an error from another library can.
    monkeypatch.setattr(profiles_resolve, "explain_observation", fail)

    observed_status = cli.main(
        ["profiles", "resolve", GROUP, "--explain", "--observe", "--snapshot", str(snapshot_path)]
    )
    observed = capsys.readouterr()

    # The trace and the exit status stand; the class name stands in for the missing message,
    # so the line does not end in an empty pair of parentheses.
    assert observed_status == 0
    assert observed.err == ""
    assert observed.out == text + "observation: unavailable (RuntimeError)\n"
    payload = json.loads(_explain(capsys, GROUP, snapshot_path, "--observe", "--json"))
    assert {key: payload[key] for key in trace} == trace
    assert payload["observation"] == {"unavailable": "RuntimeError"}


def test_the_observation_section_is_a_compact_table(monkeypatch: pytest.MonkeyPatch) -> None:
    ranked = _observe(
        monkeypatch,
        _ranked_evidence(),
        eligible=["a", "b"],
        availability={"c": ["policy.route_not_allowed"]},
    )
    abstained = _observe(monkeypatch, [], eligible=[], chosen=None)
    assert abstained["abstained"] is True

    assert profiles_resolve.render_observation_text(ranked) == (
        "observation: hypothetical, routing is unchanged (mode=observe, taskClass=code-repair, source=env)\n"
        "  proposed: b, a (ranked-by-cost-per-accepted)\n"
        "  chosen: a; wouldDiffer: yes\n"
        "  availability: a: -; b: -; c: policy.route_not_allowed\n"
        "  route  n   accepted  cost/accepted usd  median ms\n"
        "  a      10  5         0.04               300\n"
        "  b      10  5         0.02               300\n"
    )
    assert profiles_resolve.render_observation_text(abstained) == (
        "observation: hypothetical, routing is unchanged (mode=observe, taskClass=code-repair, source=env)\n"
        "  proposed: - (abstained: single-candidate)\n"
        "  chosen: -; wouldDiffer: no\n"
        "  availability: a: ineligible; b: ineligible; c: ineligible\n"
    )


def _keys(value: Any) -> set[str]:
    """Every key of a nested document."""

    if isinstance(value, dict):
        return set(value) | set().union(*(_keys(item) for item in value.values()))
    if isinstance(value, list):
        return set().union(*(_keys(item) for item in value)) if value else set()
    return set()


def test_the_record_holds_nothing_but_measurements_identities_and_labels(tmp_path: Path) -> None:
    """Every key of the record and of a candidate is one a reader can look up: none projects
    an acceptance, a cost or a saving that was not observed."""

    env = _env(tmp_path)
    root = state_root(env)
    _label(env, _run(root, spec="cheap", cost=0.001))
    _label(env, _run(root, spec="dear", cost=0.02))
    record = recommend.observe(
        env,
        configured=["dear", "cheap"],
        eligible=["dear", "cheap"],
        chosen="dear",
        task_class=recommend.TaskClass("code-repair", "env"),
        now=NOW,
    )

    assert _keys(record) - set(record["availability"]) == set(KEYS) | set(CANDIDATE_KEYS)
    assert _keys(record["availability"]) == {"dear", "cheap"}
