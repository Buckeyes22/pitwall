"""Regression tests for R18 full policy evaluation before route self-heal broker calls."""

from __future__ import annotations

import json
import os
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from pitwall.agents import profiles_probe, profiles_resolve
from pitwall.agents.policy import POLICY_ENV_VAR, PolicyScope, load_policy, scope_key
from tests.agents.shim_test_support import ShimSandbox

PROMPT_TEXT = "check policy before self-heal\n"


@pytest.fixture
def sandbox() -> Iterator[ShimSandbox]:
    value = ShimSandbox()
    try:
        yield value
    finally:
        value.cleanup()


def _write_policy(path: Path, doc: dict[str, Any]) -> Path:
    path.write_text(json.dumps(doc), encoding="utf-8")
    return path


def _write_pitwall_route(
    sandbox: ShimSandbox,
    *,
    state: str = "stopped",
    url: str = "https://remote-pitwall.example.com",
    account: str | None = "acct-secret-42",
    marker: Path | None = None,
) -> None:
    entry: dict[str, Any] = {
        "model": "meta-models/Muse-Glimmer-30B",
        "endpoint": {
            "baseUrl": f"{url}/v1/openai/llm.glimmer/v1",
            "apiKeyEnv": "PITWALL_API_TOKEN",
        },
        "origin": {
            "kind": "pitwall",
            "capability": "llm.glimmer",
            "leaseId": None,
            "url": url,
            "state": state,
        },
        "autoServe": {
            "ttlMinutes": 60,
            "idleTimeoutMinutes": 20,
            "maxUsdPerHour": 0.5,
        },
    }
    if account is not None:
        entry["account"] = account
    if marker is not None:
        entry["env"] = {"FAKE_PID_FILE": str(marker)}
    sandbox.write_routes({"schemaVersion": 1, "models": {"glimmer": entry}})


def _record_broker_calls(
    monkeypatch: pytest.MonkeyPatch,
) -> list[tuple[str, str]]:
    calls: list[tuple[str, str]] = []

    def fake_fetch(pitwall_url: str, capability: str, *_args: Any, **_kwargs: Any) -> Any:
        calls.append(("fetch_capability", pitwall_url))
        raise AssertionError(f"fetch_capability called unexpectedly for {capability}")

    def fake_probe(name: str, *_args: Any, **_kwargs: Any) -> Any:
        calls.append(("probe_profile", name))
        raise AssertionError(f"probe_profile called unexpectedly for {name}")

    def fake_serve(pitwall_url: str, capability: str, *_args: Any, **_kwargs: Any) -> Any:
        calls.append(("serve_capability", pitwall_url))
        raise AssertionError(f"serve_capability called unexpectedly for {capability}")

    def fake_wait(pitwall_url: str, capability: str, *_args: Any, **_kwargs: Any) -> Any:
        calls.append(("wait_until_served", pitwall_url))
        raise AssertionError(f"wait_until_served called unexpectedly for {capability}")

    monkeypatch.setattr(profiles_resolve, "fetch_capability", fake_fetch)
    monkeypatch.setattr(profiles_probe, "probe_profile", fake_probe)
    monkeypatch.setattr(profiles_resolve, "serve_capability", fake_serve)
    monkeypatch.setattr(profiles_resolve, "wait_until_served", fake_wait)
    return calls


@pytest.mark.parametrize(
    ("policy_doc", "expected_code", "state"),
    [
        ({"schemaVersion": 1, "locality": "local-only"}, "policy.locality", "stopped"),
        (
            {"schemaVersion": 1, "tokens": {"limit": 100, "mode": "hard"}},
            "policy.unsupported_hard_cap",
            "stopped",
        ),
        ({"schemaVersion": 1, "providers": ["codex"]}, "policy.provider_not_allowed", "stopped"),
        ({"schemaVersion": 1, "providers": ["codex"]}, "policy.provider_not_allowed", "unknown"),
    ],
)
def test_self_heal_refuses_disallowed_policy_with_zero_broker_calls(
    sandbox: ShimSandbox,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    policy_doc: dict[str, Any],
    expected_code: str,
    state: str,
) -> None:
    sandbox.install_harness("qwen")
    prompt = sandbox.prompt(PROMPT_TEXT)
    _write_pitwall_route(sandbox, state=state)
    policy_path = _write_policy(sandbox.root / "policy.json", policy_doc)
    calls = _record_broker_calls(monkeypatch)
    env = sandbox.environment(PITWALL_API_TOKEN="tok")

    exit_code = profiles_resolve.dispatch_profile(
        ["glimmer", str(prompt), "--routing-policy", str(policy_path)],
        environ=env,
    )

    captured = capsys.readouterr()
    assert exit_code == 78
    assert captured.out == "SHIM-DONE exit=78\n"
    assert f"policy refused ({expected_code}):" in captured.err
    assert calls == []
    assert not (sandbox.state / "pitwall" / "agents" / "policy").exists()


def test_self_heal_exhausted_max_attempts_refuses_with_zero_broker_calls(
    sandbox: ShimSandbox,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    sandbox.install_harness("qwen")
    prompt = sandbox.prompt(PROMPT_TEXT)
    _write_pitwall_route(sandbox, state="stopped")
    policy_path = _write_policy(
        sandbox.root / "attempts1.json",
        {"schemaVersion": 1, "maxAttempts": 1},
    )
    env = sandbox.environment(PITWALL_API_TOKEN="tok")
    key = scope_key(dispatch_id=str(uuid.uuid4()))
    scope = PolicyScope(env, key).open(load_policy(policy_path))
    facts = profiles_resolve.policy.RouteFacts(
        harness="qwen",
        route="glimmer",
        model="meta-models/Muse-Glimmer-30B",
        local=False,
    )
    res = scope.reserve(facts, dispatch_id=str(uuid.uuid4()), attempt=1, pid=os.getpid())
    assert res.allowed
    scope.settle(res.id, usage=None)
    calls = _record_broker_calls(monkeypatch)

    exit_code = profiles_resolve.dispatch_profile(
        ["glimmer", str(prompt), "--routing-policy", str(policy_path)],
        environ={**env, POLICY_ENV_VAR: key},
    )

    captured = capsys.readouterr()
    assert exit_code == 78
    assert captured.out == "SHIM-DONE exit=78\n"
    assert "policy refused (policy.attempts_exhausted):" in captured.err
    assert calls == []
    assert len(scope.snapshot()["reservations"]) == 1


def test_self_heal_refusal_redacts_routes_emails_and_accounts(
    sandbox: ShimSandbox,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    sandbox.install_harness("qwen")
    prompt = sandbox.prompt(PROMPT_TEXT)
    _write_pitwall_route(sandbox, state="stopped", account="acct-secret-42")
    policy_path = _write_policy(
        sandbox.root / "routes.json",
        {"schemaVersion": 1, "routes": ["alice@corp.example", "acct-secret-42"]},
    )
    calls = _record_broker_calls(monkeypatch)
    env = sandbox.environment(PITWALL_API_TOKEN="tok")

    exit_code = profiles_resolve.dispatch_profile(
        ["glimmer", str(prompt), "--routing-policy", str(policy_path)],
        environ=env,
    )

    captured = capsys.readouterr()
    assert exit_code == 78
    assert "policy refused (policy.route_not_allowed):" in captured.err
    assert "alice@corp.example" not in captured.err
    assert "acct-secret-42" not in captured.err
    assert "[REDACTED_EMAIL]" in captured.err
    assert "[REDACTED_ACCOUNT]" in captured.err
    assert calls == []


def test_self_heal_exhausted_elapsed_and_concurrency_refuse_with_zero_broker_calls(
    sandbox: ShimSandbox,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    sandbox.install_harness("qwen")
    prompt = sandbox.prompt(PROMPT_TEXT)
    _write_pitwall_route(sandbox, state="stopped")
    env = sandbox.environment(PITWALL_API_TOKEN="tok")
    facts = profiles_resolve.policy.RouteFacts(
        harness="qwen",
        route="glimmer",
        model="meta-models/Muse-Glimmer-30B",
        local=False,
    )
    calls = _record_broker_calls(monkeypatch)

    elapsed_policy = _write_policy(
        sandbox.root / "elapsed.json",
        {"schemaVersion": 1, "maxElapsedMs": 100},
    )
    elapsed_key = scope_key(workflow_id="wf-elapsed", task_id="t1")
    elapsed_scope = PolicyScope(env, elapsed_key).open(load_policy(elapsed_policy))
    old_now = datetime.now(UTC) - timedelta(seconds=10)
    old_res = elapsed_scope.reserve(
        facts, dispatch_id=str(uuid.uuid4()), attempt=1, pid=os.getpid(), now=old_now
    )
    assert old_res.allowed
    elapsed_scope.settle(old_res.id, usage=None, now=old_now)

    rc_elapsed = profiles_resolve.dispatch_profile(
        ["glimmer", str(prompt), "--routing-policy", str(elapsed_policy)],
        environ={**env, POLICY_ENV_VAR: elapsed_key},
    )
    err_elapsed = capsys.readouterr().err
    assert rc_elapsed == 78
    assert "policy refused (policy.elapsed_exhausted):" in err_elapsed

    conc_policy = _write_policy(
        sandbox.root / "conc.json",
        {"schemaVersion": 1, "maxConcurrency": 1},
    )
    conc_key = scope_key(workflow_id="wf-conc", task_id="t1")
    conc_scope = PolicyScope(env, conc_key).open(load_policy(conc_policy))
    live_res = conc_scope.reserve(facts, dispatch_id=str(uuid.uuid4()), attempt=1, pid=os.getpid())
    assert live_res.allowed

    rc_conc = profiles_resolve.dispatch_profile(
        ["glimmer", str(prompt), "--routing-policy", str(conc_policy)],
        environ={**env, POLICY_ENV_VAR: conc_key},
    )
    err_conc = capsys.readouterr().err
    assert rc_conc == 78
    assert "policy refused (policy.concurrency):" in err_conc
    assert calls == []
