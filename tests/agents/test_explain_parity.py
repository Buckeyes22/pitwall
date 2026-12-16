"""Explain must agree with dispatch on the same frozen fixtures (R19)."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from pitwall.agents import policy, profiles, profiles_resolve, rests, route_explain
from pitwall.agents.errors import EX_CONFIG
from pitwall.agents.paths import state_root
from pitwall.agents.registry import load_registry
from tests.agents.test_route_explain import _base_env, _write_rest, _write_toml_profiles


def _forbid_broker(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("broker must not be called")

    monkeypatch.setattr(profiles_resolve, "fetch_capability", _boom)
    monkeypatch.setattr(profiles_resolve, "serve_capability", _boom)
    monkeypatch.setattr(profiles_resolve, "wait_until_served", _boom)


def test_group_self_heal_member_matches_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A resolved group member that needs self-heal is chosen, matching _dispatch_group."""
    _forbid_broker(monkeypatch)
    env = _base_env(tmp_path, PITWALL_API_TOKEN="tok-secret")
    config = {
        "schemaVersion": 1,
        "defaults": {"harness": "opencode", "endpointHarness": "qwen"},
        "endpoints": {
            "local-ep": {
                "baseUrl": "http://127.0.0.1:8000/v1",
                "apiKeyEnv": "ROUTE_LOCAL_KEY",
            },
        },
        "models": {
            "pitwall-stopped": {
                "model": "qwen3-coder",
                "harness": "qwen",
                "endpoint": {
                    "baseUrl": "http://127.0.0.1:9999/v1",
                    "apiKeyEnv": "PITWALL_API_TOKEN",
                },
                "origin": {
                    "kind": "pitwall",
                    "capability": "llm.demo",
                    "leaseId": None,
                    "url": "http://127.0.0.1:9999",
                    "state": "stopped",
                },
            },
            "local-ok": {
                "model": "qwen3-coder",
                "harness": "qwen",
                "endpoint": "local-ep",
            },
        },
        "groups": {"g": {"members": ["pitwall-stopped", "local-ok"]}},
    }
    _write_toml_profiles(tmp_path, env, config)
    registry = load_registry()
    norm_config = profiles.load_profiles(env, registry=registry)
    prompt = tmp_path / "prompt.md"
    prompt.write_text("do work\n", encoding="utf-8")
    now_moment = datetime.now(UTC)
    snap = route_explain.availability_snapshot(env, norm_config, now=now_moment, registry=registry)
    explained = route_explain.explain(
        "g",
        env=env,
        config=norm_config,
        now=now_moment,
        availability=snap,
        registry=registry,
    )
    assert explained["chosen"] == {
        "route": "pitwall-stopped",
        "harness": "qwen",
        "model": "qwen3-coder",
    }
    stopped = explained["candidates"][0]
    assert stopped["eligible"] is True
    assert stopped["notes"] == ["may need self-heal"]
    assert "self-heal-needed" not in stopped["skipReasons"]

    selected: list[dict[str, Any]] = []

    def _capture_dispatch(
        resolved: profiles_resolve.ResolvedProfile,
        model_studio_target: Any,
        parent_env: Any,
        child_env: dict[str, str],
        *,
        clock: Any = None,
        sink: list[dict[str, Any]] = selected,
    ) -> int:
        del model_studio_target, parent_env, child_env, clock
        sink.append({"route": resolved.name, "harness": resolved.harness, "model": resolved.model})
        return 0

    monkeypatch.setattr(profiles_resolve, "_dispatch_resolved", _capture_dispatch)
    group_id = str(uuid.uuid4())
    dispatch_env = {**env, "PITWALL_AGENTS_DISPATCH_ID": group_id}
    exit_code = profiles_resolve._dispatch_group(
        "g",
        norm_config["groups"]["g"]["members"],
        registry=registry,
        config=norm_config,
        env=dispatch_env,
        home=Path(env["HOME"]),
        prompt_source=str(prompt),
        caller_args=(),
    )
    assert selected == [explained["chosen"]]
    assert exit_code != rests.REST_EXIT
    group_doc = json.loads(
        profiles_resolve.group_decision_path(dispatch_env, group_id).read_text(encoding="utf-8")
    )
    assert group_doc["chosen"]["route"] == "pitwall-stopped"
    assert group_doc["trace"]["chosen"]["route"] == "pitwall-stopped"
    assert group_doc["trace"]["chosen"] == explained["chosen"]


def test_rest_is_advisory_and_policy_refusal_matches_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A route with an active rest still reaches the policy gate."""
    _forbid_broker(monkeypatch)
    env = _base_env(tmp_path)
    config = {
        "schemaVersion": 1,
        "defaults": {"harness": "opencode", "endpointHarness": "qwen"},
        "endpoints": {
            "hosted-ep": {
                "baseUrl": "https://private-vllm.corp.internal:8443/v1",
                "apiKeyEnv": "ROUTE_HOSTED_KEY",
            },
        },
        "models": {
            "hosted-a": {
                "model": "qwen3-coder",
                "harness": "qwen",
                "endpoint": "hosted-ep",
            },
        },
    }
    _write_toml_profiles(tmp_path, env, config)
    now_moment = datetime.now(UTC)
    _write_rest(
        env,
        "endpoint-hosted-ep",
        until=now_moment + timedelta(hours=1),
        route="hosted-a",
        evidence="rate limited",
    )
    loaded_policy = policy.parse_policy({"schemaVersion": 1, "locality": "local-only"})
    policy_path = tmp_path / "local-only.json"
    policy_path.write_text(json.dumps(loaded_policy.to_dict()), encoding="utf-8")
    registry = load_registry()
    norm_config = profiles.load_profiles(env, registry=registry)
    snap = route_explain.availability_snapshot(env, norm_config, now=now_moment, registry=registry)
    explained = route_explain.explain(
        "hosted-a",
        env=env,
        config=norm_config,
        now=now_moment,
        policy=loaded_policy,
        availability=snap,
        registry=registry,
    )
    assert explained["chosen"] is None
    assert explained["abstained"]["code"] == "policy.locality"
    assert explained["candidates"][0]["skipReasons"] == ["policy.locality"]
    assert "rate limited" in explained["candidates"][0]["rest"]["reason"]

    dispatch_id = str(uuid.uuid4())
    prompt = tmp_path / "prompt.md"
    prompt.write_text("do work\n", encoding="utf-8")
    dispatch_env = {**env, "PITWALL_AGENTS_DISPATCH_ID": dispatch_id}
    exit_code = profiles_resolve.dispatch_profile(
        ["hosted-a", str(prompt), "--routing-policy", str(policy_path)],
        environ=dispatch_env,
    )
    assert exit_code == EX_CONFIG
    decision = json.loads(
        (state_root(dispatch_env) / "runs" / dispatch_id / "decision.json").read_text(
            encoding="utf-8"
        )
    )
    assert decision["trace"]["abstained"] == explained["abstained"]
    assert decision["trace"]["chosen"] is None
    assert decision["trace"]["candidates"] == explained["candidates"]
