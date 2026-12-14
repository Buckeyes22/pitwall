"""Contract tests for R18 task policy enforcement on route groups and route self-heal."""

from __future__ import annotations

import json
import subprocess
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import jsonschema
import pytest

from pitwall.agents import profiles_resolve
from pitwall.agents.dispatch import POLICY_FILE_ENV_VAR
from pitwall.agents.group_result import group_path
from pitwall.agents.policy import POLICY_ENV_VAR, PolicyScope, load_policy, scope_key
from pitwall.agents.resources import read_resource_json
from pitwall.agents.result import validate_result
from tests.agents.shim_test_support import ShimSandbox
from tests.agents.test_dispatch_rests import git_repository
from tests.agents.test_failure import F1_CODEX

GROUP_NAME = "policy-group"
PROMPT_TEXT = "check policy group\n"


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


def _read_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _validate_result_schema(doc: dict[str, Any]) -> None:
    validate_result(doc)
    jsonschema.Draft202012Validator(
        read_resource_json("schemas/dispatch-result.schema.json")
    ).validate(doc)


def _group_dispatch_env(sandbox: ShimSandbox, **overrides: str) -> tuple[dict[str, str], Path]:
    group_id = str(uuid.uuid4())
    env = sandbox.environment(
        PITWALL_AGENTS_DISPATCH_ID=group_id,
        ROUTE_HOSTED_KEY="sk-hosted",
        ROUTE_LOCAL_KEY="sk-local",
        **overrides,
    )
    return env, group_path(env, group_id)


def _write_mixed_locality_routes(
    sandbox: ShimSandbox,
    *,
    hosted_marker: Path,
    local_marker: Path,
    members: list[str] | None = None,
) -> None:
    sandbox.write_routes(
        {
            "schemaVersion": 1,
            "defaults": {"harness": "opencode", "endpointHarness": "qwen"},
            "endpoints": {
                "hosted-ep": {
                    "baseUrl": "https://hosted.example.com/v1",
                    "apiKeyEnv": "ROUTE_HOSTED_KEY",
                },
                "hosted-ep-2": {
                    "baseUrl": "https://hosted-two.example.com/v1",
                    "apiKeyEnv": "ROUTE_HOSTED_KEY",
                },
                "local-ep": {
                    "baseUrl": "http://127.0.0.1:8000/v1",
                    "apiKeyEnv": "ROUTE_LOCAL_KEY",
                },
            },
            "models": {
                "hosted": {
                    "model": "qwen3-coder",
                    "endpoint": "hosted-ep",
                    "env": {"FAKE_PID_FILE": str(hosted_marker)},
                },
                "hosted-two": {
                    "model": "qwen3-coder",
                    "endpoint": "hosted-ep-2",
                    "env": {"FAKE_PID_FILE": str(hosted_marker)},
                },
                "local": {
                    "model": "qwen3-coder",
                    "endpoint": "local-ep",
                    "env": {"FAKE_PID_FILE": str(local_marker)},
                },
            },
            "groups": {GROUP_NAME: {"members": members or ["hosted", "local"]}},
        }
    )


def test_local_only_group_skips_hosted_and_runs_local(sandbox: ShimSandbox) -> None:
    hosted_marker = sandbox.root / "hosted.marker"
    local_marker = sandbox.root / "local.marker"
    _write_mixed_locality_routes(sandbox, hosted_marker=hosted_marker, local_marker=local_marker)
    sandbox.install_harness("qwen")
    prompt = sandbox.prompt(PROMPT_TEXT)
    policy_path = _write_policy(
        sandbox.root / "local-only.json",
        {"schemaVersion": 1, "locality": "local-only"},
    )
    env, grp_path = _group_dispatch_env(sandbox)

    completed = sandbox.run_route(
        [GROUP_NAME, str(prompt), "--routing-policy", str(policy_path)],
        env=env,
    )

    assert completed.returncode == 0, completed.stderr
    assert not hosted_marker.exists()
    assert local_marker.exists()

    runs = sandbox.run_directories()
    assert len(runs) == 1
    result_doc = _read_json(runs[0] / "result.json")
    _validate_result_schema(result_doc)
    assert result_doc["group"]["member"] == "local"
    assert result_doc["group"]["position"] == 2
    assert result_doc["group"]["skipped"] == [
        {
            "route": "hosted",
            "reason": "unavailable",
            "kind": "policy.locality",
            "until": None,
        }
    ]

    group_doc = _read_json(grp_path)
    assert group_doc["terminalReason"] == "usable"
    assert group_doc["exitCode"] == 0
    assert group_doc["skipped"] == [
        {
            "position": 1,
            "route": "hosted",
            "reason": "unavailable",
            "kind": "policy.locality",
            "until": None,
        }
    ]
    assert len(group_doc["attempts"]) == 1
    assert group_doc["attempts"][0]["route"] == "local"

    scope = PolicyScope(env, scope_key(group_id=grp_path.stem)).open(load_policy(policy_path))
    snap = scope.snapshot()
    assert snap["totals"]["attempts"] == 1
    assert snap["totals"]["settled"] == 1


def test_all_hosted_members_under_local_only_exit_78_with_no_launch(sandbox: ShimSandbox) -> None:
    hosted_marker = sandbox.root / "hosted.marker"
    local_marker = sandbox.root / "local.marker"
    _write_mixed_locality_routes(
        sandbox,
        hosted_marker=hosted_marker,
        local_marker=local_marker,
        members=["hosted", "hosted-two"],
    )
    sandbox.install_harness("qwen")
    prompt = sandbox.prompt(PROMPT_TEXT)
    policy_path = _write_policy(
        sandbox.root / "local-only.json",
        {"schemaVersion": 1, "locality": "local-only"},
    )
    env, grp_path = _group_dispatch_env(sandbox)

    completed = sandbox.run_route(
        [GROUP_NAME, str(prompt), "--routing-policy", str(policy_path)],
        env=env,
    )

    assert completed.returncode == 78
    assert completed.stdout == b"SHIM-DONE exit=78\n"
    assert b"policy refused (policy.locality)" in completed.stderr
    assert not hosted_marker.exists()
    assert not local_marker.exists()
    assert sandbox.run_directories() == []
    assert not (sandbox.state / "pitwall" / "agents" / "policy").exists()

    group_doc = _read_json(grp_path)
    assert group_doc["exitCode"] == 78
    assert group_doc["terminalReason"] == "policy-refused"
    assert group_doc["attempts"] == []
    assert [item["kind"] for item in group_doc["skipped"]] == [
        "policy.locality",
        "policy.locality",
    ]


def test_provider_allow_list_skips_disallowed_member_and_runs_next(sandbox: ShimSandbox) -> None:
    codex_marker = sandbox.root / "codex.marker"
    qwen_marker = sandbox.root / "qwen.marker"
    sandbox.write_routes(
        {
            "schemaVersion": 1,
            "defaults": {"harness": "opencode", "endpointHarness": "qwen"},
            "endpoints": {
                "local-ep": {
                    "baseUrl": "http://127.0.0.1:8000/v1",
                    "apiKeyEnv": "ROUTE_LOCAL_KEY",
                },
            },
            "models": {
                "disallowed-codex": {
                    "model": "gpt-6.2-sol",
                    "harness": "codex",
                    "env": {"FAKE_PID_FILE": str(codex_marker)},
                },
                "allowed-qwen": {
                    "model": "qwen3-coder",
                    "harness": "qwen",
                    "endpoint": "local-ep",
                    "env": {"FAKE_PID_FILE": str(qwen_marker)},
                },
            },
            "groups": {GROUP_NAME: {"members": ["disallowed-codex", "allowed-qwen"]}},
        }
    )
    sandbox.install_harness("codex")
    sandbox.install_harness("qwen")
    prompt = sandbox.prompt(PROMPT_TEXT)
    policy_path = _write_policy(
        sandbox.root / "providers.json",
        {"schemaVersion": 1, "providers": ["qwen"]},
    )
    env, grp_path = _group_dispatch_env(sandbox)

    completed = sandbox.run_route(
        [GROUP_NAME, str(prompt), "--routing-policy", str(policy_path)],
        env=env,
    )

    assert completed.returncode == 0, completed.stderr
    assert not codex_marker.exists()
    assert qwen_marker.exists()
    runs = sandbox.run_directories()
    assert len(runs) == 1
    result_doc = _read_json(runs[0] / "result.json")
    _validate_result_schema(result_doc)
    assert result_doc["group"]["member"] == "allowed-qwen"
    assert result_doc["group"]["skipped"] == [
        {
            "route": "disallowed-codex",
            "reason": "unavailable",
            "kind": "policy.provider_not_allowed",
            "until": None,
        }
    ]
    group_doc = _read_json(grp_path)
    assert group_doc["skipped"][0]["kind"] == "policy.provider_not_allowed"


def test_max_attempts_one_group_shares_scope_and_refuses_second_member(
    sandbox: ShimSandbox,
) -> None:
    first_marker = sandbox.root / "first.marker"
    second_marker = sandbox.root / "second.marker"
    sandbox.write_routes(
        {
            "schemaVersion": 1,
            "defaults": {"harness": "opencode", "endpointHarness": "qwen"},
            "endpoints": {
                "ea": {"baseUrl": "http://127.0.0.1:8001/v1", "apiKeyEnv": "ROUTE_HOSTED_KEY"},
                "eb": {"baseUrl": "http://127.0.0.1:8002/v1", "apiKeyEnv": "ROUTE_LOCAL_KEY"},
            },
            "models": {
                "first": {
                    "model": "qwen3-coder",
                    "endpoint": "ea",
                    "env": {
                        "FAKE_PID_FILE": str(first_marker),
                        "FAKE_STDOUT": F1_CODEX,
                        "FAKE_EXIT": "1",
                    },
                },
                "second": {
                    "model": "qwen3-coder",
                    "endpoint": "eb",
                    "env": {"FAKE_PID_FILE": str(second_marker)},
                },
            },
            "groups": {GROUP_NAME: {"members": ["first", "second"]}},
        }
    )
    sandbox.install_harness("qwen")
    prompt = sandbox.prompt(PROMPT_TEXT)
    policy_path = _write_policy(
        sandbox.root / "attempts1.json",
        {"schemaVersion": 1, "maxAttempts": 1},
    )
    repo = git_repository(sandbox)
    base = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    env, grp_path = _group_dispatch_env(sandbox, PITWALL_AGENTS_REPLAY_BASE=base)

    completed = subprocess.run(
        [
            str(sandbox.bin / "pitwall"),
            "agents",
            "_shim",
            "route",
            GROUP_NAME,
            str(prompt),
            "--routing-task-mode=read",
            "--routing-workspace=isolated",
            f"--routing-base={base}",
            "--routing-policy",
            str(policy_path),
        ],
        cwd=repo,
        env=env,
        capture_output=True,
        check=False,
    )

    assert completed.returncode == 1, completed.stderr
    assert first_marker.exists()
    assert not second_marker.exists()
    assert b"policy refused (policy.attempts_exhausted)" in completed.stderr

    runs = sandbox.run_directories()
    assert len(runs) == 1

    group_doc = _read_json(grp_path)
    assert group_doc["terminalReason"] == "exhausted"
    assert len(group_doc["attempts"]) == 1
    assert group_doc["attempts"][0]["route"] == "first"
    assert group_doc["attempts"][0]["failureKind"] == "quota"
    assert group_doc["skipped"] == [
        {
            "position": 2,
            "route": "second",
            "reason": "unavailable",
            "kind": "policy.attempts_exhausted",
            "until": None,
        }
    ]

    scope = PolicyScope(env, scope_key(group_id=grp_path.stem)).open(load_policy(policy_path))
    snap = scope.snapshot()
    assert snap["totals"]["attempts"] == 1
    assert snap["totals"]["settled"] == 1


def test_group_keeps_inherited_workflow_scope_instead_of_group_scope(
    sandbox: ShimSandbox,
) -> None:
    hosted_marker = sandbox.root / "hosted.marker"
    local_marker = sandbox.root / "local.marker"
    _write_mixed_locality_routes(sandbox, hosted_marker=hosted_marker, local_marker=local_marker)
    sandbox.install_harness("qwen")
    prompt = sandbox.prompt(PROMPT_TEXT)
    policy_path = _write_policy(
        sandbox.root / "wf-policy.json",
        {"schemaVersion": 1, "locality": "local-only", "maxAttempts": 2},
    )
    outer_key = scope_key(workflow_id="wf-outer", task_id="task-outer")
    env, grp_path = _group_dispatch_env(
        sandbox,
        **{
            POLICY_ENV_VAR: outer_key,
            POLICY_FILE_ENV_VAR: str(policy_path),
        },
    )

    completed = sandbox.run_route([GROUP_NAME, str(prompt)], env=env)

    assert completed.returncode == 0, completed.stderr
    assert not hosted_marker.exists()
    assert local_marker.exists()

    outer_scope = PolicyScope(env, outer_key).open(load_policy(policy_path))
    assert outer_scope.snapshot()["totals"]["attempts"] == 1
    group_scope = PolicyScope(env, scope_key(group_id=grp_path.stem))
    assert not group_scope.path.exists()


@pytest.mark.parametrize("via_inherited_group_scope", [False, True])
def test_self_heal_under_spend_usd_refuses_before_broker_calls(
    sandbox: ShimSandbox,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    via_inherited_group_scope: bool,
) -> None:
    sandbox.install_harness("qwen")
    prompt = sandbox.prompt(PROMPT_TEXT)
    policy_path = _write_policy(
        sandbox.root / "spend-advisory.json",
        {"schemaVersion": 1, "spendUsd": {"limit": 1.0, "mode": "advisory"}},
    )
    sandbox.write_routes(
        {
            "schemaVersion": 1,
            "models": {
                "glimmer": {
                    "model": "meta-models/Muse-Glimmer-30B",
                    "endpoint": {
                        "baseUrl": "http://127.0.0.1:9999/v1/openai/llm.glimmer/v1",
                        "apiKeyEnv": "PITWALL_API_TOKEN",
                    },
                    "origin": {
                        "kind": "pitwall",
                        "capability": "llm.glimmer",
                        "leaseId": None,
                        "url": "http://127.0.0.1:9999",
                        "state": "stopped",
                    },
                    "autoServe": {
                        "ttlMinutes": 60,
                        "idleTimeoutMinutes": 20,
                        "maxUsdPerHour": 0.5,
                    },
                }
            },
        }
    )

    def _fail_if_called(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("broker client/serve must not be called when spendUsd policy applies")

    monkeypatch.setattr(profiles_resolve, "fetch_capability", _fail_if_called)
    monkeypatch.setattr(profiles_resolve, "serve_capability", _fail_if_called)
    monkeypatch.setattr(profiles_resolve, "wait_until_served", _fail_if_called)

    if via_inherited_group_scope:
        env = sandbox.environment(
            PITWALL_API_TOKEN="tok",
            **{
                POLICY_ENV_VAR: scope_key(group_id=str(uuid.uuid4())),
                POLICY_FILE_ENV_VAR: str(policy_path),
            },
        )
        argv = ["glimmer", str(prompt)]
    else:
        env = sandbox.environment(PITWALL_API_TOKEN="tok")
        argv = ["glimmer", str(prompt), "--routing-policy", str(policy_path)]

    exit_code = profiles_resolve.dispatch_profile(argv, environ=env)

    captured = capsys.readouterr()
    assert exit_code == 78
    assert captured.out == "SHIM-DONE exit=78\n"
    expected_msg = (
        "route-shim: policy refused (policy.self_heal_spend): "
        "route self-heal spends per hour and cannot be bounded per task"
    )
    assert expected_msg in captured.err


def test_healthy_active_pitwall_route_under_spend_usd_skips_self_heal_and_runs(
    sandbox: ShimSandbox,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    marker = sandbox.root / "active.marker"
    sandbox.install_harness("qwen")
    prompt = sandbox.prompt(PROMPT_TEXT)
    policy_path = _write_policy(
        sandbox.root / "spend-advisory.json",
        {"schemaVersion": 1, "spendUsd": {"limit": 1.0, "mode": "advisory"}},
    )
    sandbox.write_routes(
        {
            "schemaVersion": 1,
            "models": {
                "glimmer": {
                    "model": "meta-models/Muse-Glimmer-30B",
                    "endpoint": {
                        "baseUrl": "http://127.0.0.1:9999/v1/openai/llm.glimmer/v1",
                        "apiKeyEnv": "PITWALL_API_TOKEN",
                    },
                    "origin": {
                        "kind": "pitwall",
                        "capability": "llm.glimmer",
                        "leaseId": "lease_1",
                        "url": "http://127.0.0.1:9999",
                        "state": "active",
                    },
                    "expiresAt": "2099-08-28T12:00:00Z",
                    "env": {"FAKE_PID_FILE": str(marker)},
                }
            },
        }
    )

    def _fail_if_called(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("broker client/serve must not be called for healthy active route")

    monkeypatch.setattr(profiles_resolve, "fetch_capability", _fail_if_called)
    monkeypatch.setattr(profiles_resolve, "serve_capability", _fail_if_called)
    monkeypatch.setattr(profiles_resolve, "wait_until_served", _fail_if_called)

    env = sandbox.environment(PITWALL_API_TOKEN="tok")
    exit_code = profiles_resolve.dispatch_profile(
        ["glimmer", str(prompt), "--routing-policy", str(policy_path)],
        environ=env,
    )

    assert exit_code == 0
    assert marker.exists()


def test_no_policy_group_leaves_policy_directory_absent(sandbox: ShimSandbox) -> None:
    hosted_marker = sandbox.root / "hosted.marker"
    local_marker = sandbox.root / "local.marker"
    _write_mixed_locality_routes(sandbox, hosted_marker=hosted_marker, local_marker=local_marker)
    sandbox.install_harness("qwen")
    prompt = sandbox.prompt(PROMPT_TEXT)
    env, grp_path = _group_dispatch_env(sandbox)

    completed = sandbox.run_route([GROUP_NAME, str(prompt)], env=env)

    assert completed.returncode == 0, completed.stderr
    assert hosted_marker.exists()
    assert not local_marker.exists()
    assert not (sandbox.state / "pitwall" / "agents" / "policy").exists()
    assert _read_json(grp_path)["terminalReason"] == "usable"


def test_group_policy_refusal_stderr_redacts_like_decision_record(
    sandbox: ShimSandbox,
) -> None:
    sandbox.install_harness("qwen")
    prompt = sandbox.prompt(PROMPT_TEXT)
    sandbox.write_routes(
        {
            "schemaVersion": 1,
            "defaults": {"harness": "opencode", "endpointHarness": "qwen"},
            "endpoints": {
                "ep-1": {"baseUrl": "http://127.0.0.1:8001/v1", "apiKeyEnv": "ROUTE_LOCAL_KEY"},
                "ep-2": {"baseUrl": "http://127.0.0.1:8002/v1", "apiKeyEnv": "ROUTE_LOCAL_KEY"},
            },
            "models": {
                "local-1": {
                    "model": "qwen3-coder",
                    "endpoint": "ep-1",
                    "account": "acct-secret-77",
                },
                "local-2": {
                    "model": "qwen3-coder",
                    "endpoint": "ep-2",
                },
            },
            "groups": {GROUP_NAME: {"members": ["local-1", "local-2"]}},
        }
    )
    policy_path = _write_policy(
        sandbox.root / "routes.json",
        {"schemaVersion": 1, "routes": ["alice@corp.example", "acct-secret-77"]},
    )
    env, grp_path = _group_dispatch_env(sandbox)

    completed = sandbox.run_route(
        [GROUP_NAME, str(prompt), "--routing-policy", str(policy_path)],
        env=env,
    )

    assert completed.returncode == 78
    stderr_text = completed.stderr.decode("utf-8")
    decision_doc = profiles_resolve.read_group_decision(
        sandbox.state / "pitwall" / "agents", grp_path.stem
    )
    assert decision_doc is not None
    assert "alice@corp.example" not in stderr_text
    assert "acct-secret-77" not in stderr_text
    assert "[REDACTED_EMAIL]" in stderr_text
    assert "[REDACTED_ACCOUNT]" in stderr_text
    for member_doc in decision_doc["members"]:
        refusal = member_doc["policyRefusal"]
        assert refusal is not None
        assert refusal["reason"] in stderr_text
    assert decision_doc["abstained"]["reason"] in stderr_text


def test_group_policy_error_stderr_redacts_like_decision_record(
    sandbox: ShimSandbox,
) -> None:
    sandbox.install_harness("qwen")
    prompt = sandbox.prompt(PROMPT_TEXT)
    sandbox.write_routes(
        {
            "schemaVersion": 1,
            "defaults": {"harness": "opencode", "endpointHarness": "qwen"},
            "endpoints": {
                "ep-1": {"baseUrl": "http://127.0.0.1:8001/v1", "apiKeyEnv": "ROUTE_LOCAL_KEY"},
            },
            "models": {
                "local-1": {
                    "model": "qwen3-coder",
                    "endpoint": "ep-1",
                    "account": "acct-secret-77",
                },
                "local-2": {
                    "model": "qwen3-coder",
                    "endpoint": "ep-1",
                },
            },
            "groups": {GROUP_NAME: {"members": ["local-1", "local-2"]}},
        }
    )
    # Inherited scope missing on disk causes PolicyError mentioning the scope key.
    # Also test member-level PolicyError (digest mismatch) with secret in key.
    bad_scope_key = scope_key(workflow_id="acct-secret-77", task_id="alice@corp.example")
    env, grp_path = _group_dispatch_env(sandbox, **{POLICY_ENV_VAR: bad_scope_key})
    completed = sandbox.run_route([GROUP_NAME, str(prompt)], env=env)

    assert completed.returncode == 78
    stderr_text = completed.stderr.decode("utf-8")
    decision_doc = profiles_resolve.read_group_decision(
        sandbox.state / "pitwall" / "agents", grp_path.stem
    )
    assert decision_doc is not None
    assert "acct-secret-77" not in stderr_text
    assert "alice@corp.example" not in stderr_text
    assert decision_doc["abstained"]["reason"] in stderr_text

    # Now create a real scope with one policy and pass a different policy file to trigger
    # PolicyError during _evaluate_member_policy as well.
    policy_a = _write_policy(sandbox.root / "a.json", {"schemaVersion": 1, "maxAttempts": 1})
    policy_b = _write_policy(sandbox.root / "b.json", {"schemaVersion": 1, "maxAttempts": 2})
    env2, grp_path2 = _group_dispatch_env(sandbox, **{POLICY_ENV_VAR: bad_scope_key})
    PolicyScope(env2, bad_scope_key).open(load_policy(policy_a))
    completed2 = sandbox.run_route(
        [GROUP_NAME, str(prompt), "--routing-policy", str(policy_b)],
        env=env2,
    )
    assert completed2.returncode == 78
    stderr_text2 = completed2.stderr.decode("utf-8")
    decision_doc2 = profiles_resolve.read_group_decision(
        sandbox.state / "pitwall" / "agents", grp_path2.stem
    )
    assert decision_doc2 is not None
    assert decision_doc2["abstained"]["reason"] in stderr_text2
