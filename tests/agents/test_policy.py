"""Unit and concurrency tests for pitwall.agents.policy (R18-A)."""

from __future__ import annotations

import hashlib
import json
import multiprocessing
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from pitwall.agents.policy import (
    Decision,
    PolicyError,
    PolicyScope,
    Reservation,
    RouteFacts,
    load_policy,
    parse_policy,
    route_facts,
    scope_key,
)
from pitwall.agents.profiles import EndpointReference
from pitwall.agents.token_usage import TokenUsage

FORBIDDEN_HEAVY_MODULES = (
    "fastapi",
    "uvicorn",
    "asyncpg",
    "redis",
    "arq",
    "textual",
    "runpod",
    "mcp",
    "prometheus_client",
)


def _fake_resolved(
    *,
    name: str = "local-qwen",
    harness: str = "opencode",
    model: str = "qwen3-coder",
    endpoint_host: str | None = None,
    entry: dict[str, Any] | None = None,
) -> Any:
    return SimpleNamespace(
        name=name,
        harness=harness,
        model=model,
        endpoint_host=endpoint_host,
        entry=entry or {"model": model},
    )


def _spawn_reserve_worker(
    env: dict[str, str],
    key: str,
    policy_doc: dict[str, Any],
    start_barrier: Any,
    hold_barrier: Any,
    dispatch_id: str,
    attempt: int,
    now_ts: float,
    queue: Any,
) -> None:
    policy = parse_policy(policy_doc)
    scope = PolicyScope(env, key).open(policy)
    facts = RouteFacts(harness="opencode", route="r1", model="m1", local=True)
    start_barrier.wait(timeout=15)
    outcome = scope.reserve(
        facts,
        dispatch_id=dispatch_id,
        attempt=attempt,
        pid=os.getpid(),
        now=now_ts,
    )
    if isinstance(outcome, Reservation):
        queue.put(("reserved", outcome.id, None))
    else:
        queue.put(("refused", None, outcome.code))
    # Stay alive until all peers have finished reserving so concurrency checks see live pids.
    hold_barrier.wait(timeout=15)


def test_policy_import_weight_loads_no_heavy_modules() -> None:
    code = (
        "import importlib, json, sys\n"
        "importlib.import_module('pitwall.agents.policy')\n"
        f"print(json.dumps(sorted(m for m in {FORBIDDEN_HEAVY_MODULES!r} if m in sys.modules)))\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    )
    assert json.loads(result.stdout) == []


def test_parse_policy_valid_minimal_and_full_and_digest_stability(tmp_path: Path) -> None:
    minimal = parse_policy({"schemaVersion": 1})
    assert minimal.schema_version == 1
    assert minimal.providers is None
    assert minimal.routes is None
    assert minimal.locality == "any"
    assert minimal.max_attempts is None
    assert minimal.max_elapsed_ms is None
    assert minimal.max_concurrency is None
    assert minimal.tokens is None
    assert minimal.spend_usd is None
    assert minimal.to_dict() == {"schemaVersion": 1}
    assert minimal.digest == hashlib.sha256(b'{"schemaVersion":1}').hexdigest()

    doc_a = {
        "schemaVersion": 1,
        "providers": ["codex", "opencode"],
        "routes": ["local-qwen", "fallback"],
        "locality": "local-only",
        "maxAttempts": 3,
        "maxElapsedMs": 60_000,
        "maxConcurrency": 2,
        "tokens": {"limit": 5000, "mode": "advisory"},
        "spendUsd": {"limit": 2.5, "mode": "advisory"},
    }
    doc_b = {
        "spendUsd": {"mode": "advisory", "limit": 2.5},
        "tokens": {"mode": "advisory", "limit": 5000},
        "maxConcurrency": 2,
        "maxElapsedMs": 60_000,
        "maxAttempts": 3,
        "locality": "local-only",
        "routes": ["local-qwen", "fallback"],
        "providers": ["codex", "opencode"],
        "schemaVersion": 1,
    }
    policy_a = parse_policy(doc_a)
    policy_b = parse_policy(doc_b)
    assert policy_a.digest == policy_b.digest
    assert policy_a.providers == ("codex", "opencode")
    assert policy_a.routes == ("local-qwen", "fallback")
    assert policy_a.locality == "local-only"
    assert policy_a.tokens is not None and policy_a.tokens.limit == 5000
    assert policy_a.spend_usd is not None and policy_a.spend_usd.limit == 2.5

    policy_file = tmp_path / "policy.json"
    policy_file.write_text(json.dumps(doc_b), encoding="utf-8")
    loaded = load_policy(policy_file)
    assert loaded.digest == policy_a.digest


@pytest.mark.parametrize(
    "bad_doc",
    [
        [],
        "not-an-object",
        {},
        {"schemaVersion": 2},
        {"schemaVersion": True},
        {"schemaVersion": "1"},
        {"schemaVersion": 1, "unknownKey": 123},
        {"schemaVersion": 1, "providers": []},
        {"schemaVersion": 1, "providers": ["codex", ""]},
        {"schemaVersion": 1, "providers": "codex"},
        {"schemaVersion": 1, "routes": []},
        {"schemaVersion": 1, "routes": ["  "]},
        {"schemaVersion": 1, "locality": "remote"},
        {"schemaVersion": 1, "locality": None},
        {"schemaVersion": 1, "maxAttempts": 0},
        {"schemaVersion": 1, "maxAttempts": -1},
        {"schemaVersion": 1, "maxAttempts": True},
        {"schemaVersion": 1, "maxAttempts": 1.0},
        {"schemaVersion": 1, "maxElapsedMs": 0},
        {"schemaVersion": 1, "maxElapsedMs": False},
        {"schemaVersion": 1, "maxConcurrency": 0},
        {"schemaVersion": 1, "maxConcurrency": True},
        {"schemaVersion": 1, "tokens": {"limit": 100}},
        {"schemaVersion": 1, "tokens": {"mode": "advisory"}},
        {"schemaVersion": 1, "tokens": {"limit": 100.5, "mode": "advisory"}},
        {"schemaVersion": 1, "tokens": {"limit": True, "mode": "advisory"}},
        {"schemaVersion": 1, "tokens": {"limit": 0, "mode": "advisory"}},
        {"schemaVersion": 1, "tokens": {"limit": 10, "mode": "soft"}},
        {"schemaVersion": 1, "tokens": {"limit": 10, "mode": "advisory", "extra": 1}},
        {"schemaVersion": 1, "spendUsd": {"limit": 0, "mode": "advisory"}},
        {"schemaVersion": 1, "spendUsd": {"limit": -1.0, "mode": "advisory"}},
        {"schemaVersion": 1, "spendUsd": {"limit": True, "mode": "advisory"}},
        {"schemaVersion": 1, "spendUsd": {"limit": float("nan"), "mode": "advisory"}},
        {"schemaVersion": 1, "spendUsd": {"limit": float("inf"), "mode": "advisory"}},
        {"schemaVersion": 1, "spendUsd": {"limit": float("-inf"), "mode": "advisory"}},
        {"schemaVersion": 1, "spendUsd": {"limit": 1.0, "mode": "hard", "extra": 1}},
    ],
)
def test_parse_policy_rejects_invalid_documents(bad_doc: Any) -> None:
    with pytest.raises(PolicyError):
        parse_policy(bad_doc)


def test_load_policy_rejects_nan_and_missing_file(tmp_path: Path) -> None:
    nan_file = tmp_path / "nan.json"
    nan_file.write_text(
        '{"schemaVersion": 1, "spendUsd": {"limit": NaN, "mode": "advisory"}}',
        encoding="utf-8",
    )
    with pytest.raises(PolicyError):
        load_policy(nan_file)

    with pytest.raises(PolicyError):
        load_policy(tmp_path / "does-not-exist.json")


def test_scope_key_precedence_and_path_safety() -> None:
    assert (
        scope_key(
            workflow_id="wf-1",
            task_id="t-1",
            queue_id="q-1",
            queue_task_id="qt-1",
            group_id="g-1",
            dispatch_id="d-1",
        )
        == "workflow/wf-1/t-1"
    )
    assert (
        scope_key(
            queue_id="q-1",
            queue_task_id="qt-1",
            group_id="g-1",
            dispatch_id="d-1",
        )
        == "queue/q-1/qt-1"
    )
    assert scope_key(group_id="g-1", dispatch_id="d-1") == "group/g-1"
    assert scope_key(dispatch_id="d-1") == "dispatch/d-1"

    for bad in ("a/b", "a\\b", "..", ".", "", "   ", "bad\x00id"):
        with pytest.raises(PolicyError):
            scope_key(dispatch_id=bad)

    with pytest.raises(PolicyError):
        scope_key(workflow_id="wf-only")
    with pytest.raises(PolicyError):
        scope_key(queue_id="q-only")
    with pytest.raises(PolicyError):
        scope_key()


def test_route_facts_locality_and_ceilings() -> None:
    none_facts = route_facts(None, "codex", "gpt-5")
    assert none_facts.local is None
    assert none_facts.route is None
    assert none_facts.per_attempt_token_ceiling is None
    assert none_facts.per_attempt_spend_ceiling is None

    no_endpoint = route_facts(_fake_resolved(entry={"model": "gpt-5"}), "codex", "gpt-5")
    assert no_endpoint.local is None

    local_seat_no_endpoint = route_facts(
        _fake_resolved(entry={"model": "qwen3", "seat": "local"}), "opencode", "qwen3"
    )
    assert local_seat_no_endpoint.local is None

    for url in (
        "http://127.0.0.1:8000/v1",
        "http://127.25.0.1:8000/v1",
        "http://[::1]:11434/v1",
        "http://localhost:11434/v1",
        "http://10.1.2.3:8000/v1",
        "http://172.16.0.10:8000/v1",
        "http://192.168.10.20:8000/v1",
        "http://[fd12:3456::1]:8000/v1",
        "http://169.254.1.10:8000/v1",
        "http://[fe80::1]:8000/v1",
    ):
        facts = route_facts(
            _fake_resolved(entry={"model": "m", "endpoint": {"baseUrl": url}}),
            "opencode",
            "m",
        )
        assert facts.local is True, url

    local_seat_with_ep = route_facts(
        _fake_resolved(
            endpoint_host="gpu-box.lan:8000",
            entry={
                "model": "qwen3",
                "seat": "local",
                "endpoint": {"baseUrl": "http://gpu-box.lan:8000/v1"},
            },
        ),
        "opencode",
        "qwen3",
    )
    assert local_seat_with_ep.local is True

    hosted = route_facts(
        _fake_resolved(
            endpoint_host="api.example.com",
            entry={"model": "qwen3", "endpoint": {"baseUrl": "https://api.example.com/v1"}},
        ),
        "opencode",
        "qwen3",
    )
    assert hosted.local is False

    ms_endpoint = EndpointReference(
        "ms-payg",
        {"kind": "model-studio", "plan": "pay-as-you-go", "region": "intl", "apiKeyEnv": "KEY"},
    )
    ms_facts = route_facts(
        _fake_resolved(
            entry={"model": "qwen3-coder", "seat": "local", "endpoint": ms_endpoint},
        ),
        "opencode",
        "qwen3-coder",
    )
    assert ms_facts.local is False

    pitwall_remote = route_facts(
        _fake_resolved(
            endpoint_host="pod.runpod.io",
            entry={
                "model": "qwen3",
                "seat": "local",
                "origin": {"kind": "pitwall", "capability": "llm.qwen", "url": "https://pw.local"},
                "endpoint": {"baseUrl": "https://pod.runpod.io/v1"},
            },
        ),
        "opencode",
        "qwen3",
    )
    assert pitwall_remote.local is False


def test_local_only_and_explicit_route_cannot_bypass_provider_or_locality(tmp_path: Path) -> None:
    env = {"PITWALL_AGENTS_STATE_HOME": str(tmp_path)}
    policy = parse_policy(
        {
            "schemaVersion": 1,
            "providers": ["opencode"],
            "routes": ["local-codex", "hosted-opencode", "local-opencode"],
            "locality": "local-only",
        }
    )
    scope = PolicyScope(env, scope_key(dispatch_id="d1")).open(policy)
    now = datetime(2026, 12, 13, 12, 0, tzinfo=UTC)

    bad_provider = RouteFacts(harness="codex", route="local-codex", model="gpt-5", local=True)
    d1 = scope.check(bad_provider, now=now)
    assert d1.allowed is False
    assert d1.code == "policy.provider_not_allowed"

    hosted = RouteFacts(harness="opencode", route="hosted-opencode", model="qwen3", local=False)
    d2 = scope.check(hosted, now=now)
    assert d2.allowed is False
    assert d2.code == "policy.locality"

    unknown_local = RouteFacts(
        harness="opencode", route="local-opencode", model="qwen3", local=None
    )
    d3 = scope.check(unknown_local, now=now)
    assert d3.allowed is False
    assert d3.code == "policy.locality"

    bad_route = RouteFacts(harness="opencode", route="unlisted", model="qwen3", local=True)
    d4 = scope.check(bad_route, now=now)
    assert d4.allowed is False
    assert d4.code == "policy.route_not_allowed"

    good = RouteFacts(harness="opencode", route="local-opencode", model="qwen3", local=True)
    res = scope.reserve(good, dispatch_id="d1", attempt=1, pid=os.getpid(), now=now)
    assert isinstance(res, Reservation)
    assert res.allowed is True


def test_advisory_token_budget_and_unknown_cost_blocking(tmp_path: Path) -> None:
    env = {"PITWALL_AGENTS_STATE_HOME": str(tmp_path)}
    t0 = datetime(2026, 12, 13, 12, 0, tzinfo=UTC)
    facts = RouteFacts(harness="opencode", route="r1", model="m1", local=True)

    # Advisory token exhaustion
    token_policy = parse_policy({"schemaVersion": 1, "tokens": {"limit": 1000, "mode": "advisory"}})
    token_scope = PolicyScope(env, scope_key(dispatch_id="tok-1")).open(token_policy)
    r1 = token_scope.reserve(facts, dispatch_id="d1", attempt=1, pid=os.getpid(), now=t0)
    assert isinstance(r1, Reservation)
    # Cost is None here, but tokens are known and policy only checks tokens.
    token_scope.settle(
        r1.id,
        usage=TokenUsage(input_tokens=600, output_tokens=400, total_tokens=1000, cost_usd=None),
        now=t0 + timedelta(seconds=1),
    )
    d_tok = token_scope.reserve(
        facts, dispatch_id="d2", attempt=2, pid=os.getpid(), now=t0 + timedelta(seconds=2)
    )
    assert isinstance(d_tok, Decision)
    assert d_tok.allowed is False
    assert d_tok.code == "policy.tokens_exhausted"
    assert d_tok.remaining["tokens"] == 0

    # Unknown cost under spendUsd advisory limit: stays None/False, never 0, blocks next launch.
    spend_policy = parse_policy(
        {"schemaVersion": 1, "spendUsd": {"limit": 1.0, "mode": "advisory"}}
    )
    spend_scope = PolicyScope(env, scope_key(dispatch_id="spend-1")).open(spend_policy)
    s1 = spend_scope.reserve(facts, dispatch_id="d1", attempt=1, pid=os.getpid(), now=t0)
    assert isinstance(s1, Reservation)
    spend_scope.settle(
        s1.id,
        usage=TokenUsage(input_tokens=100, output_tokens=50, cost_usd=None),
        now=t0 + timedelta(seconds=1),
    )
    state = spend_scope.snapshot()
    recorded = state["reservations"][0]
    assert recorded["tokens"] == 150
    assert recorded["spendUsd"] is None
    assert recorded["usageKnown"] is False

    d_spend = spend_scope.reserve(
        facts, dispatch_id="d2", attempt=2, pid=os.getpid(), now=t0 + timedelta(seconds=2)
    )
    assert isinstance(d_spend, Decision)
    assert d_spend.allowed is False
    assert d_spend.code == "policy.consumption_unknown"
    assert d_spend.remaining["spendUsd"] == "unknown"


def test_hard_caps_refused_before_any_reservation_is_written(tmp_path: Path) -> None:
    env = {"PITWALL_AGENTS_STATE_HOME": str(tmp_path)}
    t0 = datetime(2026, 12, 13, 12, 0, tzinfo=UTC)
    facts = RouteFacts(harness="opencode", route="r1", model="m1", local=True)

    for key_id, policy_doc in (
        ("hard-tok", {"schemaVersion": 1, "tokens": {"limit": 500, "mode": "hard"}}),
        ("hard-usd", {"schemaVersion": 1, "spendUsd": {"limit": 1.0, "mode": "hard"}}),
    ):
        policy = parse_policy(policy_doc)
        scope = PolicyScope(env, scope_key(dispatch_id=key_id)).open(policy)
        decision = scope.reserve(facts, dispatch_id=key_id, attempt=1, pid=os.getpid(), now=t0)
        assert isinstance(decision, Decision)
        assert decision.allowed is False
        assert decision.code == "policy.unsupported_hard_cap"
        snap = scope.snapshot()
        assert snap["reservations"] == []
        assert snap["createdAt"] is None


@pytest.mark.parametrize(
    ("limit_field", "expected_code"),
    [
        ("maxAttempts", "policy.attempts_exhausted"),
        ("maxConcurrency", "policy.concurrency"),
    ],
)
def test_simultaneous_claims_across_eight_spawned_processes(
    tmp_path: Path, limit_field: str, expected_code: str
) -> None:
    ctx = multiprocessing.get_context("spawn")
    workers = 8
    policy_doc: dict[str, Any] = {"schemaVersion": 1, limit_field: 1}
    if limit_field == "maxConcurrency":
        policy_doc["maxAttempts"] = 10

    for round_idx in range(5):
        env = {"PITWALL_AGENTS_STATE_HOME": str(tmp_path / f"{limit_field}-{round_idx}")}
        key = scope_key(dispatch_id=f"race-{limit_field}-{round_idx}")
        PolicyScope(env, key).open(parse_policy(policy_doc))

        start_barrier = ctx.Barrier(workers)
        hold_barrier = ctx.Barrier(workers)
        queue = ctx.Queue()
        now_ts = datetime(2026, 12, 13, 12, 0, tzinfo=UTC).timestamp()

        procs = [
            ctx.Process(
                target=_spawn_reserve_worker,
                args=(
                    env,
                    key,
                    policy_doc,
                    start_barrier,
                    hold_barrier,
                    f"d-{idx}",
                    idx + 1,
                    now_ts,
                    queue,
                ),
            )
            for idx in range(workers)
        ]
        for proc in procs:
            proc.start()
        for proc in procs:
            proc.join(timeout=30)
            assert proc.exitcode == 0

        outcomes = [queue.get_nowait() for _ in range(workers)]
        reserved = [item for item in outcomes if item[0] == "reserved"]
        refused = [item for item in outcomes if item[0] == "refused"]
        assert len(reserved) == 1
        assert len(refused) == workers - 1
        assert all(item[2] == expected_code for item in refused)

        snap = PolicyScope(env, key).open(parse_policy(policy_doc)).snapshot()
        assert len(snap["reservations"]) == 1


def test_interruption_reconcile_resume_and_policy_change_refusal(tmp_path: Path) -> None:
    env = {"PITWALL_AGENTS_STATE_HOME": str(tmp_path)}
    t0 = datetime(2026, 12, 13, 12, 0, tzinfo=UTC)
    facts = RouteFacts(harness="opencode", route="r1", model="m1", local=True)
    policy = parse_policy(
        {
            "schemaVersion": 1,
            "maxAttempts": 2,
            "maxConcurrency": 1,
            "spendUsd": {"limit": 1.0, "mode": "advisory"},
        }
    )
    key = scope_key(workflow_id="wf-1", task_id="task-1")
    scope1 = PolicyScope(env, key).open(policy)

    # Spawn a short-lived process and wait for it to die so we get a guaranteed dead pid.
    dead_proc = subprocess.Popen([sys.executable, "-c", "pass"])
    dead_pid = dead_proc.pid
    dead_proc.wait(timeout=10)

    r1 = scope1.reserve(facts, dispatch_id="d1", attempt=1, pid=dead_pid, now=t0)
    assert isinstance(r1, Reservation)

    transitioned = scope1.reconcile(now=t0 + timedelta(seconds=1))
    assert transitioned == [r1.id]
    snap = scope1.snapshot()
    assert snap["reservations"][0]["state"] == "uncertain"
    assert snap["totals"]["attempts"] == 1

    # Resume with a new PolicyScope instance; repeated open keeps counts and blocks unknown spend.
    scope2 = PolicyScope(env, key).open(policy)
    scope2 = PolicyScope(env, key).open(policy)
    blocked = scope2.reserve(
        facts, dispatch_id="d2", attempt=2, pid=os.getpid(), now=t0 + timedelta(seconds=2)
    )
    assert isinstance(blocked, Decision)
    assert blocked.allowed is False
    assert blocked.code == "policy.consumption_unknown"

    # Operator settles the uncertain reservation with known spend -> attempt 2 now succeeds.
    scope2.settle(
        r1.id,
        usage=TokenUsage(input_tokens=100, output_tokens=50, cost_usd=0.25),
        now=t0 + timedelta(seconds=3),
    )
    r2 = scope2.reserve(
        facts, dispatch_id="d2", attempt=2, pid=os.getpid(), now=t0 + timedelta(seconds=4)
    )
    assert isinstance(r2, Reservation)

    # Changing policy for an existing scope must fail.
    changed = parse_policy(
        {
            "schemaVersion": 1,
            "maxAttempts": 3,
            "maxConcurrency": 1,
            "spendUsd": {"limit": 1.0, "mode": "advisory"},
        }
    )
    with pytest.raises(PolicyError, match="policy changed for an existing scope"):
        PolicyScope(env, key).open(changed)


def test_dead_holder_reconciled_inside_reserve_unblocks_concurrency(tmp_path: Path) -> None:
    env = {"PITWALL_AGENTS_STATE_HOME": str(tmp_path)}
    t0 = datetime(2026, 12, 13, 12, 0, tzinfo=UTC)
    facts = RouteFacts(harness="opencode", route="r1", model="m1", local=True)
    policy = parse_policy({"schemaVersion": 1, "maxAttempts": 2, "maxConcurrency": 1})
    scope = PolicyScope(env, scope_key(queue_id="q1", queue_task_id="qt1")).open(policy)

    dead_proc = subprocess.Popen([sys.executable, "-c", "pass"])
    dead_pid = dead_proc.pid
    dead_proc.wait(timeout=10)

    r1 = scope.reserve(facts, dispatch_id="d1", attempt=1, pid=dead_pid, now=t0)
    assert isinstance(r1, Reservation)

    # No explicit reconcile() call: reserve() reconciles dead holder so concurrency is freed,
    # while attempt 1 remains counted.
    r2 = scope.reserve(
        facts, dispatch_id="d2", attempt=2, pid=os.getpid(), now=t0 + timedelta(seconds=1)
    )
    assert isinstance(r2, Reservation)
    snap = scope.snapshot()
    assert snap["reservations"][0]["state"] == "uncertain"
    assert snap["totals"]["attempts"] == 2

    d3 = scope.reserve(
        facts, dispatch_id="d3", attempt=3, pid=os.getpid(), now=t0 + timedelta(seconds=2)
    )
    assert isinstance(d3, Decision)
    assert d3.allowed is False
    assert d3.code == "policy.attempts_exhausted"


def test_release_elapsed_exhaustion_and_remaining_timeout_s(tmp_path: Path) -> None:
    env = {"PITWALL_AGENTS_STATE_HOME": str(tmp_path)}
    t0 = datetime(2026, 12, 13, 12, 0, tzinfo=UTC)
    facts = RouteFacts(harness="opencode", route="r1", model="m1", local=True)
    policy = parse_policy({"schemaVersion": 1, "maxAttempts": 1, "maxElapsedMs": 5000})
    scope = PolicyScope(env, scope_key(group_id="g1")).open(policy)

    assert scope.remaining_timeout_s(t0, 30.0) == 5.0
    assert scope.remaining_timeout_s(t0, 2.0) == 2.0

    r1 = scope.reserve(facts, dispatch_id="d1", attempt=1, pid=os.getpid(), now=t0)
    assert isinstance(r1, Reservation)
    scope.release(r1.id, now=t0 + timedelta(milliseconds=500))

    # Releasing frees the attempt so a retry succeeds within elapsed window.
    r2 = scope.reserve(
        facts, dispatch_id="d2", attempt=1, pid=os.getpid(), now=t0 + timedelta(milliseconds=1000)
    )
    assert isinstance(r2, Reservation)
    assert scope.remaining_timeout_s(t0 + timedelta(milliseconds=3500), 30.0) == 1.5

    scope.settle(
        r2.id,
        usage=TokenUsage(input_tokens=10, output_tokens=5, cost_usd=0.01),
        now=t0 + timedelta(milliseconds=2000),
    )
    assert scope.remaining_timeout_s(t0 + timedelta(milliseconds=6000), 30.0) == 0.0

    # At or past maxElapsedMs -> refused with policy.elapsed_exhausted
    d_late = scope.check(facts, now=t0 + timedelta(milliseconds=5000))
    assert d_late.allowed is False
    assert d_late.code == "policy.elapsed_exhausted"
    assert d_late.remaining["elapsedMs"] == 0


def test_reasons_contain_no_url_host_or_credentials(tmp_path: Path) -> None:
    env = {"PITWALL_AGENTS_STATE_HOME": str(tmp_path)}
    t0 = datetime(2026, 12, 13, 12, 0, tzinfo=UTC)
    secret_host = "secret-gpu.internal.example:8443"
    secret_url = f"https://admin:super-secret-token@{secret_host}/v1?api_key=sk-12345"
    resolved = _fake_resolved(
        name="custom-route",
        harness="codex",
        model="qwen3",
        endpoint_host=f"admin:super-secret-token@{secret_host}",
        entry={
            "model": "qwen3",
            "account": "acct-secret-99",
            "endpoint": {"baseUrl": secret_url},
        },
    )
    facts = route_facts(resolved, "codex", "qwen3")
    assert facts.local is False

    for policy_doc in (
        {"schemaVersion": 1, "providers": ["opencode"]},
        {"schemaVersion": 1, "routes": ["other-route"]},
        {"schemaVersion": 1, "locality": "local-only"},
    ):
        policy = parse_policy(policy_doc)
        scope = PolicyScope(env, scope_key(dispatch_id=f"redact-{hash(str(policy_doc))}")).open(
            policy
        )
        decision = scope.check(facts, now=t0)
        assert decision.allowed is False
        for forbidden in (
            secret_host,
            "secret-gpu.internal.example",
            "super-secret-token",
            "sk-12345",
            "acct-secret-99",
            "https://",
        ):
            assert forbidden not in decision.reason
            assert forbidden not in json.dumps(scope.snapshot())


def test_real_resolved_profile_and_spend_exhaustion_and_edge_cases(tmp_path: Path) -> None:
    from pitwall.agents.profiles_resolve import ResolvedProfile

    resolved = ResolvedProfile(
        spec="local-ep",
        name="local-ep",
        harness="qwen",
        model="qwen3-coder",
        model_arg="qwen3-coder",
        argv=("prompt.md",),
        env_updates={},
        env_keys=(),
        endpoint_host="127.0.0.1:8080",
        native_to=(),
        sync_status="not-required",
        notices=(),
        entry={"model": "qwen3-coder", "endpoint": {"baseUrl": "http://127.0.0.1:8080/v1"}},
    )
    facts = route_facts(resolved, "qwen", "qwen3-coder")
    assert facts == RouteFacts(
        harness="qwen",
        route="local-ep",
        model="qwen3-coder",
        local=True,
        per_attempt_token_ceiling=None,
        per_attempt_spend_ceiling=None,
    )

    env = {"PITWALL_AGENTS_STATE_HOME": str(tmp_path)}
    t0 = datetime(2026, 12, 13, 12, 0, tzinfo=UTC)
    spend_policy = parse_policy(
        {"schemaVersion": 1, "spendUsd": {"limit": 0.50, "mode": "advisory"}}
    )
    scope = PolicyScope(env, scope_key(dispatch_id="spend-exact")).open(spend_policy)

    r1 = scope.reserve(facts, dispatch_id="d1", attempt=1, pid=os.getpid(), now=t0)
    assert isinstance(r1, Reservation)
    scope.settle(r1.id, usage=TokenUsage(input_tokens=10, output_tokens=5, cost_usd=0.0), now=t0)
    assert scope.snapshot()["reservations"][0]["usageKnown"] is True

    r2 = scope.reserve(facts, dispatch_id="d2", attempt=2, pid=os.getpid(), now=t0)
    assert isinstance(r2, Reservation)
    scope.settle(r2.id, usage=TokenUsage(input_tokens=100, output_tokens=50, cost_usd=0.50), now=t0)
    d3 = scope.check(facts, now=t0)
    assert d3.allowed is False
    assert d3.code == "policy.spend_exhausted"
    assert d3.remaining["spendUsd"] == 0.0

    # Incomplete / None usage blocks both token and spend advisory policies as unknown.
    both_policy = parse_policy(
        {
            "schemaVersion": 1,
            "tokens": {"limit": 1000, "mode": "advisory"},
            "spendUsd": {"limit": 1.0, "mode": "advisory"},
        }
    )
    inc_scope = PolicyScope(env, scope_key(dispatch_id="incomplete")).open(both_policy)
    r_inc = inc_scope.reserve(facts, dispatch_id="d1", attempt=1, pid=os.getpid(), now=t0)
    assert isinstance(r_inc, Reservation)
    inc_scope.settle(
        r_inc.id,
        usage=TokenUsage(input_tokens=50, output_tokens=10, cost_usd=0.01, complete=False),
        now=t0,
    )
    d_inc = inc_scope.check(facts, now=t0)
    assert d_inc.allowed is False
    assert d_inc.code == "policy.consumption_unknown"
    assert d_inc.remaining["tokens"] == "unknown"
    assert d_inc.remaining["spendUsd"] == "unknown"

    # Invalid lifecycle operations raise PolicyError; double release is idempotent.
    with pytest.raises(PolicyError):
        PolicyScope(env, "unopened").check(facts, now=t0)
    with pytest.raises(PolicyError):
        scope.release(r2.id, now=t0)
    with pytest.raises(PolicyError):
        scope.settle("nonexistent", usage=None, now=t0)
    r_rel = inc_scope.reserve(
        RouteFacts(harness="qwen", route="local-ep", model="m", local=True),
        dispatch_id="d2",
        attempt=2,
        pid=os.getpid(),
        now=t0,
    )
    # inc_scope is already blocked, so test release on a fresh scope.
    assert isinstance(r_rel, Decision)
    rel_scope = PolicyScope(env, scope_key(dispatch_id="rel-err")).open(
        parse_policy({"schemaVersion": 1})
    )
    res_rel = rel_scope.reserve(facts, dispatch_id="d1", attempt=1, pid=os.getpid(), now=t0)
    assert isinstance(res_rel, Reservation)
    rel_scope.release(res_rel.id, now=t0)
    rel_scope.release(res_rel.id, now=t0)
    with pytest.raises(PolicyError):
        rel_scope.settle(res_rel.id, usage=None, now=t0)


def test_resume_excludes_self_refreshes_pid_and_enforces_rules(tmp_path: Path) -> None:
    env = {"PITWALL_AGENTS_STATE_HOME": str(tmp_path)}
    t0 = datetime(2026, 12, 13, 12, 0, tzinfo=UTC)
    facts = RouteFacts(harness="codex", route="r1", model="m1", local=True)

    # 1. maxAttempts=1: resume excludes itself so resume succeeds, while a new reserve is refused.
    one_attempt_policy = parse_policy(
        {"schemaVersion": 1, "maxAttempts": 1, "maxConcurrency": 1, "providers": ["codex"]}
    )
    scope_one = PolicyScope(env, scope_key(dispatch_id="resume-one")).open(one_attempt_policy)
    dead_proc = subprocess.Popen([sys.executable, "-c", "pass"])
    dead_pid = dead_proc.pid
    dead_proc.wait(timeout=10)

    r1 = scope_one.reserve(facts, dispatch_id="d1", attempt=1, pid=dead_pid, now=t0)
    assert isinstance(r1, Reservation)

    resumed_one = scope_one.resume(
        r1.id, facts=facts, pid=os.getpid(), now=t0 + timedelta(seconds=1)
    )
    assert isinstance(resumed_one, Reservation)
    assert resumed_one.id == r1.id
    assert resumed_one.state == "reserved"
    assert resumed_one.pid == os.getpid()

    # A new reserve in the same scope is still refused (attempts_used == 1).
    blocked_new = scope_one.reserve(
        facts, dispatch_id="d2", attempt=2, pid=os.getpid(), now=t0 + timedelta(seconds=2)
    )
    assert isinstance(blocked_new, Decision)
    assert blocked_new.allowed is False
    assert blocked_new.code == "policy.attempts_exhausted"

    # 2. maxConcurrency=1 with dead pre-pause pid: reconcile -> uncertain, resume refreshes pid,
    # and a concurrent reserve is refused with policy.concurrency while resumed holder is alive.
    conc_policy = parse_policy(
        {"schemaVersion": 1, "maxAttempts": 2, "maxConcurrency": 1, "providers": ["codex"]}
    )
    scope_conc = PolicyScope(env, scope_key(dispatch_id="resume-conc")).open(conc_policy)
    r_conc = scope_conc.reserve(facts, dispatch_id="d1", attempt=1, pid=dead_pid, now=t0)
    assert isinstance(r_conc, Reservation)
    assert scope_conc.reconcile(now=t0 + timedelta(seconds=1)) == [r_conc.id]
    assert scope_conc.snapshot()["reservations"][0]["state"] == "uncertain"

    # Changed identity violating providers is refused and leaves state as it was (uncertain, dead_pid).
    bad_facts = RouteFacts(harness="claude", route="r1", model="m1", local=True)
    refused_provider = scope_conc.resume(
        r_conc.id, facts=bad_facts, pid=os.getpid(), now=t0 + timedelta(seconds=2)
    )
    assert isinstance(refused_provider, Decision)
    assert refused_provider.allowed is False
    assert refused_provider.code == "policy.provider_not_allowed"
    snap_after_refusal = scope_conc.snapshot()
    assert snap_after_refusal["reservations"][0]["state"] == "uncertain"
    assert snap_after_refusal["reservations"][0]["pid"] == dead_pid

    # Valid resume restores state="reserved" with the live pid, blocking concurrent reserve.
    resumed_conc = scope_conc.resume(
        r_conc.id, facts=facts, pid=os.getpid(), now=t0 + timedelta(seconds=3)
    )
    assert isinstance(resumed_conc, Reservation)
    assert resumed_conc.state == "reserved"
    assert resumed_conc.pid == os.getpid()
    snap_after_resume = scope_conc.snapshot()
    assert snap_after_resume["reservations"][0]["state"] == "reserved"
    assert snap_after_resume["reservations"][0]["pid"] == os.getpid()
    assert snap_after_resume["totals"]["attempts"] == 1
    assert snap_after_resume["totals"]["reserved"] == 1
    assert snap_after_resume["totals"]["uncertain"] == 0

    blocked_conc = scope_conc.reserve(
        facts, dispatch_id="d2", attempt=2, pid=os.getpid(), now=t0 + timedelta(seconds=4)
    )
    assert isinstance(blocked_conc, Decision)
    assert blocked_conc.allowed is False
    assert blocked_conc.code == "policy.concurrency"

    # 3. Resuming a settled, released, or unknown reservation raises PolicyError.
    scope_conc.settle(
        r_conc.id,
        usage=TokenUsage(input_tokens=10, output_tokens=5, cost_usd=0.01),
        now=t0 + timedelta(seconds=5),
    )
    with pytest.raises(PolicyError, match="cannot resume reservation"):
        scope_conc.resume(r_conc.id, facts=facts, pid=os.getpid(), now=t0 + timedelta(seconds=6))

    r_rel = scope_conc.reserve(
        facts, dispatch_id="d3", attempt=2, pid=os.getpid(), now=t0 + timedelta(seconds=7)
    )
    assert isinstance(r_rel, Reservation)
    scope_conc.release(r_rel.id, now=t0 + timedelta(seconds=8))
    with pytest.raises(PolicyError, match="cannot resume reservation"):
        scope_conc.resume(r_rel.id, facts=facts, pid=os.getpid(), now=t0 + timedelta(seconds=9))

    with pytest.raises(PolicyError, match="unknown reservation"):
        scope_conc.resume(
            "nonexistent", facts=facts, pid=os.getpid(), now=t0 + timedelta(seconds=10)
        )


def test_pause_records_consumption_resume_enforces_and_settle_accumulates(
    tmp_path: Path,
) -> None:
    env = {"PITWALL_AGENTS_STATE_HOME": str(tmp_path)}
    t0 = datetime(2026, 12, 13, 12, 0, tzinfo=UTC)
    facts = RouteFacts(harness="qwen", route="r1", model="m1", local=True)

    # 1. Pause exceeding advisory tokens/spend blocks resume with the exact exhaustion code.
    pol_small = parse_policy(
        {
            "schemaVersion": 1,
            "maxAttempts": 2,
            "tokens": {"limit": 1000, "mode": "advisory"},
            "spendUsd": {"limit": 1.0, "mode": "advisory"},
        }
    )
    scope_over = PolicyScope(env, scope_key(dispatch_id="pause-over")).open(pol_small)
    r_over = scope_over.reserve(facts, dispatch_id="d1", attempt=1, pid=os.getpid(), now=t0)
    assert isinstance(r_over, Reservation)
    scope_over.pause(
        r_over.id,
        usage=TokenUsage(input_tokens=700, output_tokens=400, total_tokens=1100, cost_usd=0.50),
        now=t0 + timedelta(seconds=1),
    )
    snap_over = scope_over.snapshot()
    assert snap_over["totals"]["tokens"] == 1100
    assert snap_over["totals"]["spendUsd"] == 0.5
    d_tok = scope_over.resume(
        r_over.id, facts=facts, pid=os.getpid(), now=t0 + timedelta(seconds=2)
    )
    assert isinstance(d_tok, Decision)
    assert d_tok.allowed is False
    assert d_tok.code == "policy.tokens_exhausted"

    # 2. Pause under spend limit -> resume allowed with remaining reduced -> pause again ->
    #    settle adds all attempts instead of overwriting attempt 1.
    pol_big = parse_policy(
        {
            "schemaVersion": 1,
            "maxAttempts": 2,
            "tokens": {"limit": 1000, "mode": "advisory"},
            "spendUsd": {"limit": 1.0, "mode": "advisory"},
        }
    )
    scope_acc = PolicyScope(env, scope_key(dispatch_id="pause-acc")).open(pol_big)
    r_acc = scope_acc.reserve(facts, dispatch_id="d1", attempt=1, pid=os.getpid(), now=t0)
    assert isinstance(r_acc, Reservation)
    scope_acc.pause(
        r_acc.id,
        usage=TokenUsage(input_tokens=400, output_tokens=200, total_tokens=600, cost_usd=0.40),
        now=t0 + timedelta(seconds=1),
    )
    resumed = scope_acc.resume(
        r_acc.id, facts=facts, pid=os.getpid(), now=t0 + timedelta(seconds=2)
    )
    assert isinstance(resumed, Reservation)
    assert resumed.decision.remaining["tokens"] == 400
    assert resumed.decision.remaining["spendUsd"] == 0.6

    # Second pause accumulates attempt 1 + attempt 2.
    scope_acc.pause(
        r_acc.id,
        usage=TokenUsage(input_tokens=150, output_tokens=100, total_tokens=250, cost_usd=0.35),
        now=t0 + timedelta(seconds=3),
    )
    snap_p2 = scope_acc.snapshot()
    assert snap_p2["totals"]["tokens"] == 850
    assert snap_p2["totals"]["spendUsd"] == 0.75

    resumed_2 = scope_acc.resume(
        r_acc.id, facts=facts, pid=os.getpid(), now=t0 + timedelta(seconds=4)
    )
    assert isinstance(resumed_2, Reservation)
    assert resumed_2.decision.remaining["tokens"] == 150
    assert resumed_2.decision.remaining["spendUsd"] == 0.25

    # Terminal settle adds attempt 3 onto attempts 1+2 (850 + 200 = 1050, 0.75 + 0.30 = 1.05).
    scope_acc.settle(
        r_acc.id,
        usage=TokenUsage(input_tokens=100, output_tokens=100, total_tokens=200, cost_usd=0.30),
        now=t0 + timedelta(seconds=5),
    )
    snap_done = scope_acc.snapshot()
    assert snap_done["totals"]["tokens"] == 1050
    assert snap_done["totals"]["spendUsd"] == 1.05
    d_next = scope_acc.reserve(
        facts, dispatch_id="d2", attempt=2, pid=os.getpid(), now=t0 + timedelta(seconds=6)
    )
    assert isinstance(d_next, Decision)
    assert d_next.allowed is False
    assert d_next.code == "policy.tokens_exhausted"

    # 3. Unknown consumption on pause stays unknown (never zero) and blocks resume/settle spend.
    scope_unk = PolicyScope(env, scope_key(dispatch_id="pause-unk")).open(pol_big)
    r_unk = scope_unk.reserve(facts, dispatch_id="d1", attempt=1, pid=os.getpid(), now=t0)
    assert isinstance(r_unk, Reservation)
    scope_unk.pause(
        r_unk.id,
        usage=TokenUsage(input_tokens=50, output_tokens=50, total_tokens=100, cost_usd=None),
        now=t0 + timedelta(seconds=1),
    )
    d_unk = scope_unk.resume(r_unk.id, facts=facts, pid=os.getpid(), now=t0 + timedelta(seconds=2))
    assert isinstance(d_unk, Decision)
    assert d_unk.allowed is False
    assert d_unk.code == "policy.consumption_unknown"
    assert d_unk.remaining["spendUsd"] == "unknown"
    # Even if settled later with known cost, attempt 1's unknown spend never becomes zero.
    scope_unk.settle(
        r_unk.id,
        usage=TokenUsage(input_tokens=10, output_tokens=10, total_tokens=20, cost_usd=0.05),
        now=t0 + timedelta(seconds=3),
    )
    snap_unk = scope_unk.snapshot()
    assert snap_unk["reservations"][0]["tokens"] == 120
    assert snap_unk["reservations"][0]["spendUsd"] is None
    assert snap_unk["totals"]["spendUnknown"] is True


def test_check_and_resume_reconcile_dead_sibling_to_uncertain(tmp_path: Path) -> None:
    env = {"PITWALL_AGENTS_STATE_HOME": str(tmp_path)}
    t0 = datetime(2026, 12, 13, 12, 0, tzinfo=UTC)
    facts = RouteFacts(harness="opencode", route="r1", model="m1", local=True)
    policy = parse_policy(
        {
            "schemaVersion": 1,
            "maxAttempts": 5,
            "tokens": {"limit": 1000, "mode": "advisory"},
            "spendUsd": {"limit": 1.0, "mode": "advisory"},
        }
    )
    scope = PolicyScope(env, scope_key(dispatch_id="dead-sib")).open(policy)

    dead_a = subprocess.Popen([sys.executable, "-c", "pass"])
    dead_b = subprocess.Popen([sys.executable, "-c", "pass"])
    dead_a_pid = dead_a.pid
    dead_b_pid = dead_b.pid
    dead_a.wait(timeout=10)
    dead_b.wait(timeout=10)

    r_a = scope.reserve(
        facts, dispatch_id="dA", attempt=1, pid=dead_a_pid, now=t0, alive=lambda _pid: True
    )
    r_b = scope.reserve(
        facts, dispatch_id="dB", attempt=1, pid=dead_b_pid, now=t0, alive=lambda _pid: True
    )
    assert isinstance(r_a, Reservation)
    assert isinstance(r_b, Reservation)

    before_bytes = scope.path.read_bytes()
    d_check = scope.check(facts, now=t0 + timedelta(seconds=1))
    assert d_check.allowed is False
    assert d_check.code == "policy.consumption_unknown"
    # check() stays read-only on disk.
    assert scope.path.read_bytes() == before_bytes

    d_resume = scope.resume(r_a.id, facts=facts, pid=os.getpid(), now=t0 + timedelta(seconds=2))
    assert isinstance(d_resume, Decision)
    assert d_resume.allowed is False
    assert d_resume.code == "policy.consumption_unknown"
    # Dead sibling r_b was reconciled to uncertain on disk, while r_a stayed reserved.
    snap = scope.snapshot()
    by_id = {entry["id"]: entry for entry in snap["reservations"]}
    assert by_id[r_b.id]["state"] == "uncertain"
    assert by_id[r_a.id]["state"] == "reserved"


def test_crashed_resumed_attempt_becomes_unknown_while_cleanly_paused_stays_known(
    tmp_path: Path,
) -> None:
    env = {"PITWALL_AGENTS_STATE_HOME": str(tmp_path)}
    t0 = datetime(2026, 12, 13, 12, 0, tzinfo=UTC)
    facts = RouteFacts(harness="qwen", route="r1", model="m1", local=True)
    pol = parse_policy(
        {
            "schemaVersion": 1,
            "tokens": {"limit": 1000, "mode": "advisory"},
            "spendUsd": {"limit": 1.0, "mode": "advisory"},
        }
    )
    scope = PolicyScope(env, scope_key(dispatch_id="crashed-resume")).open(pol)

    dead_a = subprocess.Popen([sys.executable, "-c", "pass"])
    dead_a_pid = dead_a.pid
    dead_a.wait(timeout=10)

    r1 = scope.reserve(
        facts, dispatch_id="d1", attempt=1, pid=dead_a_pid, now=t0, alive=lambda _pid: True
    )
    assert isinstance(r1, Reservation)
    scope.pause(
        r1.id,
        usage=TokenUsage(input_tokens=200, output_tokens=200, total_tokens=400, cost_usd=0.40),
        now=t0 + timedelta(seconds=1),
    )

    # Cleanly paused entry (not resumed) stays known and counted even if its pid is dead.
    assert scope.reconcile(now=t0 + timedelta(seconds=2)) == [r1.id]
    snap_paused = scope.snapshot()
    assert snap_paused["totals"]["tokens"] == 400
    assert snap_paused["totals"]["spendUsd"] == 0.4
    assert snap_paused["totals"]["tokensUnknown"] is False
    assert snap_paused["totals"]["spendUnknown"] is False
    d_check_paused = scope.check(facts, now=t0 + timedelta(seconds=3))
    assert d_check_paused.allowed is True
    assert d_check_paused.remaining["tokens"] == 600
    assert d_check_paused.remaining["spendUsd"] == 0.6

    # Resume with process B, then B dies without calling pause() or settle().
    proc_b = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        resumed = scope.resume(r1.id, facts=facts, pid=proc_b.pid, now=t0 + timedelta(seconds=4))
        assert isinstance(resumed, Reservation)
    finally:
        proc_b.kill()
        proc_b.wait(timeout=10)

    d_check = scope.check(facts, now=t0 + timedelta(seconds=5))
    assert d_check.allowed is False
    assert d_check.code == "policy.consumption_unknown"

    d_resume = scope.resume(r1.id, facts=facts, pid=os.getpid(), now=t0 + timedelta(seconds=6))
    assert isinstance(d_resume, Decision)
    assert d_resume.allowed is False
    assert d_resume.code == "policy.consumption_unknown"

    d_reserve = scope.reserve(
        facts, dispatch_id="d2", attempt=2, pid=os.getpid(), now=t0 + timedelta(seconds=7)
    )
    assert isinstance(d_reserve, Decision)
    assert d_reserve.allowed is False
    assert d_reserve.code == "policy.consumption_unknown"

    snap_crashed = scope.snapshot()
    assert snap_crashed["reservations"][0]["state"] == "uncertain"
    assert snap_crashed["reservations"][0]["tokens"] is None
    assert snap_crashed["reservations"][0]["spendUsd"] is None
    assert snap_crashed["reservations"][0]["usageKnown"] is False
    assert snap_crashed["totals"]["uncertain"] == 1
    assert snap_crashed["totals"]["tokensUnknown"] is True
    assert snap_crashed["totals"]["spendUnknown"] is True
