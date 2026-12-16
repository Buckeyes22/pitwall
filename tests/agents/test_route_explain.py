"""Tests for offline routing explanation, frozen snapshots, diffing, parity, and redaction."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from pitwall.agents import cli, policy, profiles, profiles_resolve, rests, route_explain
from pitwall.agents.paths import state_root
from pitwall.agents.registry import load_registry
from pitwall.agents.usage import cache as usage_cache
from pitwall.agents.usage import rows as usage_rows

NOW = datetime(2026, 12, 13, 20, 0, 0, tzinfo=UTC)


def _tree_snapshot(root: Path) -> list[tuple[str, int]]:
    if not root.exists():
        return []
    entries: list[tuple[str, int]] = []
    for path in sorted(root.rglob("*")):
        stat = path.lstat()
        entries.append((str(path.relative_to(root)), stat.st_mtime_ns))
    return entries


def _forbid_exec_and_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def _fail_subprocess(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError(f"subprocess must not be launched during offline explain: {args}")

    def _fail_connect(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError(f"socket.connect must not be called during offline explain: {args}")

    monkeypatch.setattr(subprocess, "Popen", _fail_subprocess)
    monkeypatch.setattr(subprocess, "run", _fail_subprocess)
    monkeypatch.setattr(socket.socket, "connect", _fail_connect)


def _base_env(tmp_path: Path, **extra: str) -> dict[str, str]:
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    state = tmp_path / "state"
    env = {
        "HOME": str(home),
        "PATH": "/usr/bin:/bin",
        "XDG_CONFIG_HOME": str(tmp_path / "xdg_config"),
        "XDG_STATE_HOME": str(tmp_path / "xdg_state"),
        "PITWALL_AGENTS_STATE_HOME": str(state),
        "ROUTE_HOSTED_KEY": "sk-hosted-secret-value",
        "ROUTE_LOCAL_KEY": "sk-local-secret-value",
    }
    env.update(extra)
    return env


def _mixed_config(tmp_path: Path) -> dict[str, Any]:
    return {
        "schemaVersion": 1,
        "defaults": {"harness": "opencode", "endpointHarness": "qwen"},
        "endpoints": {
            "hosted-ep": {
                "baseUrl": "https://private-vllm.corp.internal:8443/v1",
                "apiKeyEnv": "ROUTE_HOSTED_KEY",
            },
            "local-ep": {
                "baseUrl": "http://127.0.0.1:8000/v1",
                "apiKeyEnv": "ROUTE_LOCAL_KEY",
            },
        },
        "models": {
            "hosted-a": {
                "model": "qwen3-coder",
                "harness": "qwen",
                "endpoint": "hosted-ep",
                "account": "acct-private-1",
            },
            "local-b": {
                "model": "qwen3-coder",
                "harness": "qwen",
                "endpoint": "local-ep",
                "taskMode": "write",
                "workspace": "isolated",
            },
            "codex-c": {
                "model": "gpt-6.2-sol",
                "harness": "codex",
            },
        },
        "groups": {
            "work-group": {"members": ["hosted-a", "local-b"]},
            "full-group": {"members": ["hosted-a", "codex-c", "local-b"]},
        },
    }


def _write_toml_profiles(tmp_path: Path, env: dict[str, str], config: dict[str, Any]) -> Path:
    reg = load_registry()
    toml_path = tmp_path / "pitwall.toml"
    env["PITWALL_AGENTS_PROFILES"] = str(toml_path)
    profiles.save_profiles(env, config, registry=reg)
    return toml_path


def _write_rest(
    env: dict[str, str],
    subject: str,
    *,
    kind: str = "rate",
    until: datetime = NOW + timedelta(minutes=15),
    evidence: str = "rate limited",
    route: str | None = None,
    harness: str = "qwen",
) -> None:
    rest = rests.Rest(
        subject=subject,
        kind=kind,
        until=until,
        until_source="reported",
        rung=0,
        failures=1,
        dispatch_id=str(uuid.uuid4()),
        harness=harness,
        route=route,
        evidence=evidence,
        set_at=NOW - timedelta(minutes=1),
    )
    path = rests.rest_path(env, subject)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(rest.to_dict()), encoding="utf-8")


def test_zero_side_effects_library_and_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _forbid_exec_and_network(monkeypatch)
    env = _base_env(tmp_path)
    config = _mixed_config(tmp_path)
    _write_toml_profiles(tmp_path, env, config)

    # Seed existing state (a rest, a policy scope, and a legacy exhausted.json)
    _write_rest(env, "endpoint-hosted-ep", route="hosted-a")
    legacy_dir = state_root(env) / "endpoint-slots" / "local-ep"
    legacy_dir.mkdir(parents=True, exist_ok=True)
    (legacy_dir / "exhausted.json").write_text(
        json.dumps({"until": (NOW - timedelta(minutes=5)).isoformat()}), encoding="utf-8"
    )
    pol = policy.parse_policy({"schemaVersion": 1, "locality": "any", "maxAttempts": 3})
    scope_id = "group/test-zero-side-effects"
    env[policy.POLICY_ENV_VAR] = scope_id
    policy.PolicyScope(env, scope_id).open(pol)

    policy_file = tmp_path / "policy.json"
    policy_file.write_text(json.dumps(pol.to_dict()), encoding="utf-8")

    root = state_root(env)
    before = _tree_snapshot(root)
    assert before

    trace = route_explain.explain("work-group", env=env, config=config, now=NOW, policy=pol)
    assert trace["schemaVersion"] == 1
    assert trace["chosen"] is not None
    assert _tree_snapshot(root) == before

    # Also test with empty/non-existent state root and via CLI
    empty_env = _base_env(tmp_path / "empty_case")
    _write_toml_profiles(tmp_path / "empty_case", empty_env, config)
    empty_root = state_root(empty_env)
    assert not empty_root.exists()

    monkeypatch.setattr(os, "environ", empty_env)
    exit_json = cli.main(
        [
            "profiles",
            "resolve",
            "work-group",
            "--explain",
            "--json",
            "--policy",
            str(policy_file),
        ]
    )
    assert exit_json == 0
    cli_payload = json.loads(capsys.readouterr().out)
    assert cli_payload["schemaVersion"] == 1
    assert not empty_root.exists()

    exit_text = cli.main(
        ["profiles", "resolve", "work-group", "--explain", "--policy", str(policy_file)]
    )
    assert exit_text == 0
    text_out = capsys.readouterr().out
    assert "requested: work-group (group)" in text_out
    assert not empty_root.exists()


def test_group_demotes_resting_members_and_chooses_first_when_all_rest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _forbid_exec_and_network(monkeypatch)
    env = _base_env(tmp_path)
    config = _mixed_config(tmp_path)

    _write_rest(env, "endpoint-hosted-ep", route="hosted-a")
    trace = route_explain.explain("work-group", env=env, config=config, now=NOW)
    assert trace["kind"] == "group"
    assert trace["chosen"] == {"route": "local-b", "harness": "qwen", "model": "qwen3-coder"}
    assert trace["abstained"] is None
    first, second = trace["candidates"]
    assert (first["position"], first["route"]) == (2, "local-b")
    assert (second["position"], second["route"]) == (1, "hosted-a")
    assert all(c["eligible"] and c["skipReasons"] == [] for c in (first, second))
    assert first["rest"] is None
    assert second["rest"]["until"].startswith("2026-12-13T20:15:00")
    assert "reported resting until 2026-12-13T20:15:00" in route_explain.render_explain_text(trace)
    assert "advisory" in route_explain.render_explain_text(trace)
    assert trace["expectedOutput"]["type"] == "change"
    assert trace["verification"] == {
        "required": ["deliverable.change", "independent.verification"],
        "source": "route.taskMode",
    }

    _write_rest(env, "endpoint-local-ep", route="local-b")
    all_resting = route_explain.explain("work-group", env=env, config=config, now=NOW)
    assert all_resting["chosen"]["route"] == "hosted-a"
    assert all_resting["abstained"] is None
    assert [c["route"] for c in all_resting["candidates"]] == ["hosted-a", "local-b"]
    assert all(c["eligible"] and c["skipReasons"] == [] for c in all_resting["candidates"])


def test_policy_skip_reasons_remaining_and_unknown_consumption(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _forbid_exec_and_network(monkeypatch)
    env = _base_env(tmp_path)
    config = _mixed_config(tmp_path)

    # Local-only + providers allow-list
    pol_local = policy.parse_policy(
        {"schemaVersion": 1, "locality": "local-only", "providers": ["qwen"], "maxAttempts": 3}
    )
    scope_state = {
        "createdAt": (NOW - timedelta(seconds=5)).isoformat(),
        "reservations": [
            {"id": "r1", "state": "settled", "tokens": 100, "spendUsd": 0.05},
        ],
    }
    trace = route_explain.explain(
        "full-group",
        env=env,
        config=config,
        now=NOW,
        policy=pol_local,
        scope_state=scope_state,
    )
    assert trace["policy"] is not None
    assert trace["policy"]["digest"] == pol_local.digest
    assert trace["policy"]["remaining"]["attempts"] == 2
    by_route = {c["route"]: c for c in trace["candidates"]}
    assert "policy.locality" in by_route["hosted-a"]["skipReasons"]
    assert "policy.provider_not_allowed" in by_route["codex-c"]["skipReasons"]
    assert by_route["local-b"]["eligible"] is True
    assert trace["chosen"] == {"route": "local-b", "harness": "qwen", "model": "qwen3-coder"}

    # Unknown consumption under advisory token/spend policy shows "unknown"
    pol_budget = policy.parse_policy(
        {
            "schemaVersion": 1,
            "tokens": {"limit": 1000, "mode": "advisory"},
            "spendUsd": {"limit": 2.0, "mode": "advisory"},
        }
    )
    unknown_state = {
        "createdAt": (NOW - timedelta(seconds=10)).isoformat(),
        "reservations": [
            {"id": "r1", "state": "settled", "tokens": None, "spendUsd": None},
        ],
    }
    budget_trace = route_explain.explain(
        "local-b",
        env=env,
        config=config,
        now=NOW,
        policy=pol_budget,
        scope_state=unknown_state,
    )
    assert budget_trace["policy"] is not None
    assert budget_trace["policy"]["remaining"]["tokens"] == "unknown"
    assert budget_trace["policy"]["remaining"]["spendUsd"] == "unknown"
    assert budget_trace["chosen"] is None
    assert budget_trace["abstained"] is not None
    assert budget_trace["abstained"]["code"] == "policy.consumption_unknown"
    assert "policy.consumption_unknown" in budget_trace["candidates"][0]["skipReasons"]


def test_self_heal_and_model_studio_preflight_skip_reasons(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _forbid_exec_and_network(monkeypatch)
    env = _base_env(tmp_path, PITWALL_API_TOKEN="tok-secret", DASHSCOPE_API_KEY="sk-sp-test")
    config = {
        "schemaVersion": 1,
        "defaults": {"harness": "opencode", "endpointHarness": "qwen"},
        "models": {
            "pitwall-stopped": {
                "model": "qwen3-coder",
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
            "ms-unaccepted": {
                "model": "qwen3.8-flash",
                "harness": "qwen",
                "endpoint": {
                    "kind": "model-studio",
                    "plan": "token-plan-personal",
                    "tier": "pro",
                    "protocol": "openai",
                    "apiKeyEnv": "DASHSCOPE_API_KEY",
                },
            },
        },
        "groups": {"fallback": {"members": ["pitwall-stopped", "ms-unaccepted"]}},
    }

    pol_spend = policy.parse_policy(
        {"schemaVersion": 1, "spendUsd": {"limit": 1.0, "mode": "advisory"}}
    )
    trace = route_explain.explain("fallback", env=env, config=config, now=NOW, policy=pol_spend)
    # Group dispatch does not skip a resolved member that needs self-heal.
    assert trace["chosen"] == {
        "route": "pitwall-stopped",
        "harness": "qwen",
        "model": "qwen3-coder",
    }
    c0, c1 = trace["candidates"]
    assert c0["eligible"] is True
    assert "self-heal-needed" not in c0["skipReasons"]
    assert "policy.self_heal_spend" not in c0["skipReasons"]
    assert c0["notes"] == ["may need self-heal"]
    assert "model-studio-preflight" in c1["skipReasons"]
    rendered = route_explain.render_explain_text(trace)
    assert "note: pitwall-stopped: may need self-heal" in rendered

    # A single named route still self-heals, and spend policy refuses that.
    single = route_explain.explain(
        "pitwall-stopped", env=env, config=config, now=NOW, policy=pol_spend
    )
    assert single["chosen"] is None
    assert single["abstained"]["code"] == "policy.self_heal_spend"
    assert "self-heal-needed" in single["candidates"][0]["skipReasons"]
    assert "policy.self_heal_spend" in single["candidates"][0]["skipReasons"]


def test_frozen_snapshot_parity_with_dispatch_group(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _base_env(tmp_path)
    config = _mixed_config(tmp_path)
    _write_toml_profiles(tmp_path, env, config)
    registry = load_registry()
    norm_config = profiles.load_profiles(env, registry=registry)
    prompt = tmp_path / "prompt.md"
    prompt.write_text("do work\n", encoding="utf-8")

    # Scenario 1: first member resting, second chosen
    # Scenario 2: hosted-a disallowed by local-only policy, local-b chosen
    # Scenario 3: all resting -> first configured member chosen
    for scenario in ("rest-first", "policy-local", "all-resting"):
        # Clean rests dir between scenarios
        rests_dir = state_root(env) / "rests"
        if rests_dir.exists():
            for f in rests_dir.glob("*.json"):
                f.unlink()

        caller_args: tuple[str, ...] = ()
        loaded_policy: policy.Policy | None = None
        if scenario == "rest-first":
            _write_rest(
                env,
                "endpoint-hosted-ep",
                until=datetime.now(UTC) + timedelta(minutes=15),
                route="hosted-a",
            )
        elif scenario == "policy-local":
            loaded_policy = policy.parse_policy({"schemaVersion": 1, "locality": "local-only"})
            pol_path = tmp_path / "local.json"
            pol_path.write_text(json.dumps(loaded_policy.to_dict()), encoding="utf-8")
            caller_args = ("--routing-policy", str(pol_path))
        elif scenario == "all-resting":
            _write_rest(
                env,
                "endpoint-hosted-ep",
                until=datetime.now(UTC) + timedelta(minutes=15),
                route="hosted-a",
            )
            _write_rest(
                env,
                "endpoint-local-ep",
                until=datetime.now(UTC) + timedelta(minutes=15),
                route="local-b",
            )

        now_moment = datetime.now(UTC)
        snap = route_explain.availability_snapshot(
            env, norm_config, now=now_moment, registry=registry
        )
        explained = route_explain.explain(
            "work-group",
            env=env,
            config=norm_config,
            now=now_moment,
            policy=loaded_policy,
            availability=snap,
            registry=registry,
        )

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
            sink.append(
                {
                    "route": resolved.name,
                    "harness": resolved.harness,
                    "model": resolved.model,
                }
            )
            return 0

        monkeypatch.setattr(profiles_resolve, "_dispatch_resolved", _capture_dispatch)
        dispatch_env = {**env, "PITWALL_AGENTS_DISPATCH_ID": str(uuid.uuid4())}
        exit_code = profiles_resolve._dispatch_group(
            "work-group",
            norm_config["groups"]["work-group"]["members"],
            registry=registry,
            config=norm_config,
            env=dispatch_env,
            home=Path(env["HOME"]),
            prompt_source=str(prompt),
            caller_args=caller_args,
        )

        assert explained["chosen"]["route"] == (
            "hosted-a" if scenario == "all-resting" else "local-b"
        ), scenario
        assert selected == [explained["chosen"]], scenario
        assert exit_code != rests.REST_EXIT, scenario


def test_availability_change_snapshot_roundtrip_and_explain_diff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _forbid_exec_and_network(monkeypatch)
    env = _base_env(tmp_path)
    config = _mixed_config(tmp_path)

    snap_before = route_explain.availability_snapshot(env, config, now=NOW)
    snap_file = tmp_path / "snap.json"
    route_explain.dump_snapshot(snap_before, snap_file)
    snap_loaded = route_explain.load_snapshot(snap_file)
    assert snap_loaded.digest == snap_before.digest

    trace_before = route_explain.explain(
        "work-group", env=env, config=config, now=NOW, availability=snap_loaded
    )
    assert trace_before["chosen"]["route"] == "hosted-a"

    # Mutate availability by resting hosted-a's endpoint subject
    _write_rest(env, "endpoint-hosted-ep", route="hosted-a")
    snap_after = route_explain.availability_snapshot(env, config, now=NOW)
    trace_after = route_explain.explain(
        "work-group", env=env, config=config, now=NOW, availability=snap_after
    )
    assert trace_after["chosen"]["route"] == "local-b"

    diffs = route_explain.explain_diff(trace_before, trace_after)
    assert any("hosted-a" in line and "resting" in line for line in diffs)
    assert any("changed from hosted-a to local-b" in line for line in diffs)
    assert route_explain.explain_diff(trace_before, trace_before) == []


def test_cached_usage_account_freshness_rank_and_window_pct(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _forbid_exec_and_network(monkeypatch)
    env = _base_env(tmp_path)
    home = Path(env["HOME"])
    (home / ".codex").mkdir(parents=True, exist_ok=True)
    (home / ".codex" / "auth.json").write_text("{}", encoding="utf-8")
    (home / ".claude").mkdir(parents=True, exist_ok=True)
    (home / ".claude" / ".credentials.json").write_text("{}", encoding="utf-8")

    config = {
        "schemaVersion": 1,
        "defaults": {"harness": "opencode", "endpointHarness": "qwen"},
        "models": {
            "codex-main": {"model": "gpt-6.2-sol", "harness": "codex"},
            "claude-main": {"model": "claude-sonnet-4-6", "harness": "claude"},
        },
        "groups": {"pair": {"members": ["codex-main", "claude-main"]}},
    }

    codex_row = usage_rows.Row(
        plan="codex",
        account="",
        routes=(),
        label="Codex",
        tier="pro",
        windows=(usage_rows.Window("5h", 35, "2026-12-13T23:00:00Z"),),
        status="ok",
        detail="",
        observed_at="2026-12-13T19:59:30Z",
    )
    usage_cache.store(
        env,
        "codex",
        "",
        (NOW - timedelta(seconds=30)).timestamp(),
        row=codex_row.to_dict(),
        error=None,
    )

    claude_row = usage_rows.Row(
        plan="claude",
        account="",
        routes=(),
        label="Claude",
        tier="max",
        windows=(usage_rows.Window("7d", 85, "2026-12-15T00:00:00Z"),),
        status="warn",
        detail="",
        observed_at="2026-12-13T19:00:00Z",
    )
    usage_cache.store(
        env,
        "claude",
        "",
        (NOW - timedelta(minutes=60)).timestamp(),
        row=claude_row.to_dict(),
        error=None,
    )

    trace = route_explain.explain("pair", env=env, config=config, now=NOW)
    c_codex, c_claude = trace["candidates"]
    assert c_codex["account"] == {
        "status": "ok",
        "freshness": "fresh",
        "rank": 1,
        "windowPct": 35,
    }
    assert c_claude["account"] == {
        "status": "warn",
        "freshness": "stale",
        "rank": 2,
        "windowPct": 85,
    }


def test_redaction_of_urls_secrets_and_accounts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _forbid_exec_and_network(monkeypatch)
    secret_url = "https://secret-gateway.internal.example:9443/v1"
    secret_host = "secret-gateway.internal.example"
    secret_key = "sk-very-sensitive-key-987654"
    secret_email = "alice.engineer@secretcorp.example"
    secret_acct = "acct-secret-77"

    env = _base_env(
        tmp_path,
        MY_PRIVATE_API_KEY=secret_key,
        USER_EMAIL=secret_email,
    )
    config = {
        "schemaVersion": 1,
        "defaults": {"harness": "opencode", "endpointHarness": "qwen"},
        "endpoints": {
            "priv-ep": {
                "baseUrl": secret_url,
                "apiKeyEnv": "MY_PRIVATE_API_KEY",
            },
        },
        "models": {
            "priv-route": {
                "model": "qwen3-coder",
                "harness": "qwen",
                "endpoint": "priv-ep",
                "account": secret_acct,
            },
        },
    }
    _write_toml_profiles(tmp_path, env, config)
    _write_rest(
        env,
        "endpoint-priv-ep",
        evidence=f"quota exceeded for {secret_email} on {secret_url} with key {secret_key} ({secret_acct})",
        route="priv-route",
    )

    snap = route_explain.availability_snapshot(env, config, now=NOW)
    snap_path = tmp_path / "snap.json"
    route_explain.dump_snapshot(snap, snap_path)

    trace = route_explain.explain("priv-route", env=env, config=config, now=NOW, availability=snap)
    json_dump = json.dumps(trace)
    text_dump = route_explain.render_explain_text(trace)
    snap_dump = snap_path.read_text(encoding="utf-8")

    monkeypatch.setattr(os, "environ", env)
    assert (
        cli.main(["profiles", "resolve", "priv-route", "--explain", "--snapshot", str(snap_path)])
        == 0
    )
    cli_text = capsys.readouterr().out
    assert (
        cli.main(
            [
                "profiles",
                "resolve",
                "priv-route",
                "--explain",
                "--json",
                "--snapshot",
                str(snap_path),
            ]
        )
        == 0
    )
    cli_json = capsys.readouterr().out

    for haystack in (json_dump, text_dump, snap_dump, cli_text, cli_json):
        for forbidden in (secret_url, secret_host, secret_key, secret_email, secret_acct):
            assert forbidden not in haystack, f"leaked {forbidden!r}"


def test_redacts_credential_patterns_without_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bearer and sk- tokens in rest evidence are redacted even when unset in the environment."""
    _forbid_exec_and_network(monkeypatch)
    bearer = "Bearer eyJsecretToken999"
    sk_key = "sk-live-secret-123456"
    env = _base_env(tmp_path)
    assert "UNSET_API_KEY" not in env
    config = {
        "schemaVersion": 1,
        "defaults": {"harness": "opencode", "endpointHarness": "qwen"},
        "endpoints": {
            "local-ep": {
                "baseUrl": "http://127.0.0.1:8000/v1",
                "apiKeyEnv": "UNSET_API_KEY",
            },
        },
        "models": {
            "local-b": {
                "model": "qwen3-coder",
                "harness": "qwen",
                "endpoint": "local-ep",
            },
        },
    }
    _write_rest(
        env,
        "endpoint-local-ep",
        evidence=f"auth failed {bearer} key {sk_key}",
        route="local-b",
    )
    snap = route_explain.availability_snapshot(env, config, now=NOW)
    snap_path = tmp_path / "snap.json"
    route_explain.dump_snapshot(snap, snap_path)
    trace = route_explain.explain("local-b", env=env, config=config, now=NOW, availability=snap)
    haystacks = (
        json.dumps(trace),
        route_explain.render_explain_text(trace),
        snap_path.read_text(encoding="utf-8"),
    )
    for haystack in haystacks:
        assert bearer not in haystack
        assert sk_key not in haystack
        assert "eyJsecretToken999" not in haystack


def test_account_label_redaction_matches_whole_tokens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Account label ``local`` redacts a whole token and leaves ``local-b`` and ``local-only``."""
    _forbid_exec_and_network(monkeypatch)
    env = _base_env(tmp_path)
    config = {
        "schemaVersion": 1,
        "defaults": {"harness": "opencode", "endpointHarness": "qwen"},
        "endpoints": {
            "hosted-ep": {
                "baseUrl": "https://private-vllm.corp.internal:8443/v1",
                "apiKeyEnv": "ROUTE_HOSTED_KEY",
            },
            "local-ep": {
                "baseUrl": "http://127.0.0.1:8000/v1",
                "apiKeyEnv": "ROUTE_LOCAL_KEY",
            },
        },
        "models": {
            "hosted-a": {
                "model": "qwen3-coder",
                "harness": "qwen",
                "endpoint": "hosted-ep",
            },
            "local-b": {
                "model": "qwen3-coder",
                "harness": "qwen",
                "endpoint": "local-ep",
                "account": "local",
            },
            "local-only": {
                "model": "qwen3-coder",
                "harness": "qwen",
                "endpoint": "local-ep",
            },
        },
        "groups": {"work": {"members": ["local-b", "local-only"]}},
    }
    _write_rest(
        env,
        "endpoint-local-ep",
        evidence="account local exceeded",
        route="local-b",
        until=NOW - timedelta(minutes=1),
    )
    snap = route_explain.availability_snapshot(env, config, now=NOW)
    assert snap.rests["endpoint-local-ep"]["evidence"] == "account [REDACTED_ACCOUNT] exceeded"
    pol = policy.parse_policy(
        {"schemaVersion": 1, "locality": "local-only", "routes": ["hosted-a", "local"]}
    )
    trace = route_explain.explain(
        "local-b", env=env, config=config, now=NOW, policy=pol, availability=snap
    )
    dumped = json.dumps(trace)
    assert trace["requested"] == "local-b"
    assert "[REDACTED_ACCOUNT]-b" not in dumped
    assert "[REDACTED_ACCOUNT]-only" not in dumped
    assert "local-only" in dumped
    assert trace["policy"]["summary"]["routes"] == ["hosted-a", "[REDACTED_ACCOUNT]"]
    hosted = route_explain.explain("hosted-a", env=env, config=config, now=NOW, policy=pol)
    assert hosted["abstained"]["code"] == "policy.locality"
    assert "local-only" in hosted["abstained"]["reason"]
    assert "[REDACTED_ACCOUNT]-only" not in hosted["abstained"]["reason"]
    group = route_explain.explain("work", env=env, config=config, now=NOW, availability=snap)
    assert [cand["route"] for cand in group["candidates"]] == ["local-b", "local-only"]


def test_cli_requires_explain_for_policy_or_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _forbid_exec_and_network(monkeypatch)
    env = _base_env(tmp_path)
    config = _mixed_config(tmp_path)
    _write_toml_profiles(tmp_path, env, config)
    policy_file = tmp_path / "p.json"
    policy_file.write_text(json.dumps({"schemaVersion": 1}), encoding="utf-8")

    monkeypatch.setattr(os, "environ", env)
    code = cli.main(["profiles", "resolve", "local-b", "--policy", str(policy_file)])
    assert code == 64
    assert "--explain" in capsys.readouterr().err


def test_harness_kind_and_unresolvable_route(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _forbid_exec_and_network(monkeypatch)
    env = _base_env(tmp_path)
    config = _mixed_config(tmp_path)

    harness_trace = route_explain.explain("gpt-6.2-sol", env=env, config=config, now=NOW)
    assert harness_trace["kind"] == "harness"
    assert harness_trace["chosen"] == {
        "route": "gpt-6.2-sol",
        "harness": "codex",
        "model": "gpt-6.2-sol",
    }
    assert harness_trace["expectedOutput"]["type"] == "answer"
    assert harness_trace["verification"] == {
        "required": ["response.valid", "answer.nonempty"],
        "source": "default",
    }

    missing_trace = route_explain.explain("does-not-exist", env=env, config=config, now=NOW)
    assert missing_trace["kind"] == "harness"
    assert missing_trace["chosen"] is None
    assert missing_trace["abstained"] is not None
    assert missing_trace["abstained"]["code"] == "unresolvable"
    assert missing_trace["candidates"][0]["skipReasons"] == ["unresolvable"]


def test_explain_diff_account_limit_and_rest_cleared(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _forbid_exec_and_network(monkeypatch)
    env = _base_env(tmp_path)
    config = _mixed_config(tmp_path)

    snap_ok = route_explain.Availability(
        now=NOW,
        rests={},
        usage={
            "endpoint-hosted-ep": {
                "plan": "qwen",
                "status": "ok",
                "freshness": "fresh",
                "rank": 1,
                "windowPct": 20,
                "observedAt": "2026-12-13T19:59:00Z",
            }
        },
        self_heal={},
    )
    snap_rest = replace(
        snap_ok,
        rests={
            "endpoint-hosted-ep": {
                "subject": "endpoint-hosted-ep",
                "kind": "quota",
                "until": "2026-12-13T21:00:00.000Z",
                "untilSource": "reported",
                "evidence": "quota",
            }
        },
    )
    t_ok = route_explain.explain(
        "work-group", env=env, config=config, now=NOW, availability=snap_ok
    )
    t_rest = route_explain.explain(
        "work-group", env=env, config=config, now=NOW, availability=snap_rest
    )
    diffs_down = route_explain.explain_diff(t_ok, t_rest)
    assert any("account for hosted-a at limit" in d for d in diffs_down)
    assert any("hosted-a" in d and "reported resting" in d and "advisory" in d for d in diffs_down)

    diffs_up = route_explain.explain_diff(t_rest, t_ok)
    assert any("rest ended" in d for d in diffs_up)
    assert not any("now eligible" in d for d in diffs_up)


def test_policy_hard_cap_and_route_not_allowed_and_cli_bad_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _forbid_exec_and_network(monkeypatch)
    env = _base_env(tmp_path)
    config = _mixed_config(tmp_path)
    _write_toml_profiles(tmp_path, env, config)

    pol_hard = policy.parse_policy(
        {
            "schemaVersion": 1,
            "routes": ["local-b"],
            "tokens": {"limit": 500, "mode": "hard"},
        }
    )
    trace = route_explain.explain("work-group", env=env, config=config, now=NOW, policy=pol_hard)
    assert trace["chosen"] is None
    c0, c1 = trace["candidates"]
    assert "policy.route_not_allowed" in c0["skipReasons"]
    assert "policy.unsupported_hard_cap" in c1["skipReasons"]

    bad_snap = tmp_path / "bad.json"
    bad_snap.write_text('{"schemaVersion": 99}', encoding="utf-8")
    monkeypatch.setattr(os, "environ", env)
    code = cli.main(["profiles", "resolve", "local-b", "--explain", "--snapshot", str(bad_snap)])
    assert code == 78
    assert "schemaVersion" in capsys.readouterr().err
