"""Contract and integration tests for R18 task policy specs, launches, failover, and auto-answers."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest import mock

import pytest

from pitwall.agents import channel_policy, policy
from pitwall.agents.channel import ChannelConfig, answer_ask, write_channel_config
from pitwall.agents.events import EventEmitter
from pitwall.agents.queue_runner import run_queue
from pitwall.agents.queue_store import QueueError, queue_directory
from pitwall.agents.registry import load_registry
from pitwall.agents.run_store import RunStore, atomic_write_json, state_root
from pitwall.agents.scheduler import (
    AttemptOutcome,
    _answer_or_escalate,
    _AutoAnswer,
    _should_retry,
    _StateController,
    run_workflow,
)
from pitwall.agents.workflow import WorkflowError, load_workflow, workflow_digest
from tests.agents.profiles_fixture import write_profiles
from tests.agents.test_channel_policy import PolicyStub
from tests.agents.test_failure import F1_CODEX
from tests.agents.test_queue_runner import QueueFixture, queue_task
from tests.agents.test_scheduler import FakeRunner
from tests.agents.test_workflow import make_registry

ROOT = Path(__file__).resolve().parents[2]
FAKE_HARNESS = ROOT / "tests" / "agents" / "fixtures" / "fake_harness.py"

_ENDPOINT_QWEN = {
    "displayName": "Qwen Code",
    "shim": "qwen-shim.sh",
    "binaryCandidates": ["qwen"],
    "nativeHosts": [],
    "promptDelivery": "stdin",
    "allowUnknownModels": True,
    "harnessKind": "model-agnostic",
    "endpointDelivery": "config-sync",
    "routeFamilies": [],
    "models": {},
}


def _init_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
    (repo / "seed.txt").write_text("seed\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "seed.txt"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "seed"], check=True)


def _install_fake_binaries(bin_dir: Path) -> tuple[Path, Path]:
    bin_dir.mkdir(parents=True, exist_ok=True)
    raw = FAKE_HARNESS.read_bytes()
    fake_opencode = bin_dir / "fake-opencode"
    fake_opencode.write_bytes(raw)
    fake_opencode.chmod(0o755)
    fake_qwen = bin_dir / "fake-qwen"
    fake_qwen.write_bytes(raw)
    fake_qwen.chmod(0o755)
    return fake_opencode, fake_qwen


def _registry_with_qwen() -> dict[str, Any]:
    registry = load_registry()
    if "qwen" not in registry.get("harnesses", {}):
        registry = make_registry()
        registry["harnesses"]["qwen"] = {**_ENDPOINT_QWEN, "effort": None}
    return registry


def _prod_env(tmp_path: Path, **extra: str) -> dict[str, str]:
    fake_opencode, fake_qwen = _install_fake_binaries(tmp_path / "bin")
    env = {
        "HOME": str(tmp_path / "home"),
        "PATH": os.environ.get("PATH", ""),
        "PITWALL_AGENTS_STATE_HOME": str(tmp_path / "state"),
        "PITWALL_AGENTS_PROFILES": str(tmp_path / "pitwall.toml"),
        "OPENCODE_BIN": str(fake_opencode),
        "QWEN_BIN": str(fake_qwen),
        "PITWALL_AGENTS_UNRESTRICTED": "1",
        "PYTHONPATH": str(ROOT / "src"),
        "ROUTE_HOSTED_KEY": "sk-hosted",
        "ROUTE_LOCAL_KEY": "sk-local",
    }
    env.update(extra)
    return env


def _write_workflow_file(repo: Path, doc: dict[str, Any], name: str = "workflow.json") -> Path:
    path = repo / name
    path.write_text(json.dumps(doc), encoding="utf-8")
    return path


def _policy_file_path(env: dict[str, str], scope_key_str: str) -> Path:
    digest = hashlib.sha256(scope_key_str.encode("utf-8")).hexdigest()
    return state_root(env) / "policy" / f"{digest}.policy.json"


@pytest.fixture
def qfx(tmp_path: Path) -> Iterator[QueueFixture]:
    repo = tmp_path / "repo"
    _init_repo(repo)
    env = _prod_env(tmp_path)
    yield QueueFixture(tmp_path, repo, env)


def _write_mixed_routes(env: dict[str, str], hosted_marker: Path, local_marker: Path) -> None:
    write_profiles(
        Path(env["PITWALL_AGENTS_PROFILES"]),
        {
            "schemaVersion": 1,
            "defaults": {"harness": "opencode", "endpointHarness": "qwen"},
            "endpoints": {
                "hosted-ep": {
                    "baseUrl": "https://hosted.example.com/v1",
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
                "local": {
                    "model": "qwen3-coder",
                    "endpoint": "local-ep",
                    "env": {"FAKE_PID_FILE": str(local_marker)},
                },
            },
            "groups": {"g": {"members": ["local", "hosted"]}},
        },
    )


# -- 1. Spec key validation and normalization --------------------------------


def test_workflow_invalid_policy_raises_before_creating_run_dir(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    env = _prod_env(tmp_path)
    wf_path = _write_workflow_file(
        tmp_path,
        {
            "schemaVersion": 1,
            "name": "bad-policy-wf",
            "tasks": {
                "a": {
                    "route": {"provider": "opencode", "model": "test/model-1"},
                    "mode": "read",
                    "prompt": {"text": "hi"},
                    "policy": {"schemaVersion": 1, "bogusKey": True},
                }
            },
        },
    )

    with pytest.raises(WorkflowError, match="unknown policy keys: bogusKey"):
        run_workflow(
            wf_path,
            host="copilot",
            repo_root=repo,
            env=env,
            registry=_registry_with_qwen(),
        )

    assert not (state_root(env) / "workflows").exists()


def test_workflow_valid_policy_normalizes_and_omission_preserves_digest(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    registry = _registry_with_qwen()

    without_path = _write_workflow_file(
        repo,
        {
            "schemaVersion": 1,
            "name": "plain-wf",
            "tasks": {
                "a": {
                    "route": {"provider": "opencode", "model": "test/model-1"},
                    "mode": "read",
                    "prompt": {"text": "hi"},
                }
            },
        },
        name="plain.json",
    )
    plain = load_workflow(without_path, repo_root=repo, registry=registry, host="copilot")
    assert "policy" not in plain["tasks"]["a"]
    assert workflow_digest(plain) == workflow_digest(
        load_workflow(without_path, repo_root=repo, registry=registry, host="copilot")
    )

    with_path = _write_workflow_file(
        repo,
        {
            "schemaVersion": 1,
            "name": "policy-wf",
            "tasks": {
                "a": {
                    "route": {"provider": "opencode", "model": "test/model-1"},
                    "mode": "read",
                    "prompt": {"text": "hi"},
                    "policy": {
                        "schemaVersion": 1,
                        "providers": ["opencode"],
                        "locality": "any",
                        "spendUsd": {"limit": 2, "mode": "advisory"},
                    },
                }
            },
        },
        name="with-policy.json",
    )
    normalized = load_workflow(with_path, repo_root=repo, registry=registry, host="copilot")
    assert normalized["tasks"]["a"]["policy"] == {
        "schemaVersion": 1,
        "providers": ["opencode"],
        "locality": "any",
        "spendUsd": {"limit": 2.0, "mode": "advisory"},
    }


def test_queue_invalid_policy_refused_and_policy_change_after_attempt_refused(
    qfx: QueueFixture,
) -> None:
    with pytest.raises(QueueError, match="unknown policy keys: bogus"):
        qfx.store.add([queue_task(mode="read", policy={"schemaVersion": 1, "bogus": 1})])
    assert not qfx.store.path.exists()

    ids = qfx.store.add(
        [
            queue_task(
                mode="read",
                policy={"schemaVersion": 1, "locality": "any", "maxAttempts": 2},
            )
        ]
    )
    task_id = ids[0]
    stored = qfx.store.read()["tasks"][0]
    assert stored["policy"] == {"schemaVersion": 1, "locality": "any", "maxAttempts": 2}

    # Changing before any attempts exist succeeds.
    qfx.store.set(task_id, policy={"schemaVersion": 1, "maxAttempts": 3})
    assert qfx.store.read()["tasks"][0]["policy"] == {"schemaVersion": 1, "maxAttempts": 3}

    runner = FakeRunner(qfx.env, qfx.repo)
    result = run_queue(qfx.env, qfx.repo, runner=runner)
    assert result["tasks"][task_id]["state"] == "succeeded"

    # Changing via QueueStore.set after attempts exist is refused.
    with pytest.raises(QueueError, match="cannot change policy.*after attempts exist"):
        qfx.store.set(task_id, policy={"schemaVersion": 1, "maxAttempts": 1})

    # Even if queue.json is edited directly on disk after an attempt exists, launch refuses it.
    qfx.store.edit(
        lambda doc: doc["tasks"][0].update(
            {"state": "pending", "policy": {"schemaVersion": 1, "maxAttempts": 9}}
        )
    )
    refused = run_queue(qfx.env, qfx.repo, runner=runner)
    assert refused["tasks"][task_id]["state"] == "failed"
    assert "policy changed for an existing scope" in refused["tasks"][task_id]["error"]


# -- 2. Workflow retry under maxAttempts=1 -----------------------------------


def test_workflow_max_attempts_one_refuses_retry_at_child_gate(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    head_sha = subprocess.check_output(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], text=True
    ).strip()
    marker = tmp_path / "harness.marker"
    env = _prod_env(
        tmp_path,
        FAKE_SLEEP_SECS="5",
        FAKE_PID_FILE=str(marker),
        PITWALL_AGENTS_REPLAY_BASE=head_sha,
    )
    wf_path = _write_workflow_file(
        tmp_path,
        {
            "schemaVersion": 1,
            "name": "retry-policy-wf",
            "tasks": {
                "work": {
                    "route": {"provider": "opencode", "model": "test/model-1"},
                    "mode": "write",
                    "workspace": "isolated",
                    "merge": True,
                    "gates": [[sys.executable, "-c", "pass"]],
                    "timeoutSeconds": 0.25,
                    "retry": {"maxAttempts": 2, "backoffSeconds": 0, "on": ["timeout"]},
                    "policy": {"schemaVersion": 1, "maxAttempts": 1},
                    "prompt": {"text": "do work"},
                }
            },
        },
    )

    state = run_workflow(
        wf_path,
        host="copilot",
        repo_root=repo,
        env=env,
        registry=_registry_with_qwen(),
    )

    task_state = state["tasks"]["work"]
    assert state["status"] == "failed", state
    assert task_state["state"] == "failed", task_state
    assert len(task_state["attempts"]) == 2
    assert task_state["attempts"][0]["status"] == "timed_out"
    assert task_state["attempts"][1]["status"] == "preflight_failed"
    assert task_state["attempts"][1]["exitCode"] == 78
    assert "policy.attempts_exhausted" in task_state.get("error", "")

    second_result = json.loads(
        Path(task_state["attempts"][1]["resultPath"]).read_text(encoding="utf-8")
    )
    assert second_result["failure"]["evidence"].startswith("policy.attempts_exhausted:")

    key = policy.scope_key(workflow_id=state["workflowId"], task_id="work")
    policy_copy = _policy_file_path(env, key)
    assert policy_copy.is_file()
    assert json.loads(policy_copy.read_text(encoding="utf-8")) == {
        "schemaVersion": 1,
        "maxAttempts": 1,
    }

    snap = policy.PolicyScope(env, key).open(policy.load_policy(policy_copy)).snapshot()
    assert snap["totals"]["attempts"] == 1
    assert snap["totals"]["settled"] == 1


def test_workflow_non_policy_exit_78_still_retries(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    env = _prod_env(tmp_path)
    wf_path = _write_workflow_file(
        tmp_path,
        {
            "schemaVersion": 1,
            "name": "non-policy-78-retry",
            "tasks": {
                "work": {
                    "route": {"provider": "opencode", "model": "test/model-1"},
                    "mode": "read",
                    "retry": {"maxAttempts": 2, "backoffSeconds": 0, "on": ["transport-error"]},
                    "prompt": {"text": "do work"},
                }
            },
        },
    )

    calls: list[int] = []
    first_result_path: Path | None = None

    class NonPolicy78ThenOkRunner:
        def __call__(
            self,
            task_id: str,
            task_value: Any,
            prompt: bytes,
            attempt: int,
            dispatch_id: str,
            workflow_id: str,
            workflow_dir: Path,
            run_env: dict[str, str],
            repo_root: Path,
        ) -> AttemptOutcome:
            nonlocal first_result_path
            calls.append(attempt)
            if attempt == 1:
                store = RunStore(state_root(run_env), dispatch_id)
                store.path.mkdir(parents=True, exist_ok=True)
                result_path = store.artifact("result.json")
                atomic_write_json(
                    result_path,
                    {
                        "schemaVersion": 1,
                        "dispatchId": dispatch_id,
                        "status": "preflight_failed",
                        "failure": {
                            "kind": "config",
                            "source": "output",
                            "resetsAt": None,
                            "evidence": "route needs configuration",
                            "failoverSafe": False,
                            "rest": None,
                        },
                    },
                )
                first_result_path = result_path
                return AttemptOutcome(
                    dispatch_id,
                    "preflight_failed",
                    78,
                    result_path=str(result_path),
                    transport_error=True,
                )
            return AttemptOutcome(dispatch_id, "succeeded", 0)

    state = run_workflow(
        wf_path,
        host="copilot",
        repo_root=repo,
        env=env,
        registry=_registry_with_qwen(),
        runner=NonPolicy78ThenOkRunner(),
    )

    assert calls == [1, 2]
    assert state["status"] == "succeeded", state
    assert state["tasks"]["work"]["state"] == "succeeded"
    assert len(state["tasks"]["work"]["attempts"]) == 2
    assert state["tasks"]["work"]["attempts"][0]["exitCode"] == 78
    assert state["tasks"]["work"]["attempts"][1]["exitCode"] == 0

    # A policy refusal exit 78 with the same retry settings is excluded.
    assert first_result_path is not None
    policy_result_path = tmp_path / "policy-result.json"
    atomic_write_json(
        policy_result_path,
        {
            "schemaVersion": 1,
            "dispatchId": "disp-policy",
            "status": "preflight_failed",
            "failure": {
                "kind": "restricted",
                "source": "output",
                "resetsAt": None,
                "evidence": "policy.attempts_exhausted: max attempts reached",
                "failoverSafe": False,
                "rest": None,
            },
        },
    )
    task_def = {"retry": {"maxAttempts": 2, "on": ["transport-error"]}}
    assert not _should_retry(
        task_def,
        AttemptOutcome(
            "disp-policy",
            "preflight_failed",
            78,
            result_path=str(policy_result_path),
            transport_error=True,
        ),
        1,
    )
    assert _should_retry(
        task_def,
        AttemptOutcome(
            state["tasks"]["work"]["attempts"][0]["dispatchId"],
            "preflight_failed",
            78,
            result_path=str(first_result_path),
            transport_error=True,
        ),
        1,
    )


# -- 3. Queue local-only task and failover -----------------------------------


def test_queue_local_only_refuses_hosted_route_and_runs_local_route(qfx: QueueFixture) -> None:
    hosted_marker = qfx.root / "hosted.marker"
    local_marker = qfx.root / "local.marker"
    _write_mixed_routes(qfx.env, hosted_marker, local_marker)
    registry = _registry_with_qwen()

    qfx.store.add(
        [
            queue_task(
                title="hosted-refused",
                mode="read",
                route={"name": "hosted", "provider": "qwen", "model": "qwen3-coder"},
                policy={"schemaVersion": 1, "locality": "local-only"},
            ),
            queue_task(
                title="local-ok",
                mode="read",
                route={"name": "local", "provider": "qwen", "model": "qwen3-coder"},
                policy={"schemaVersion": 1, "locality": "local-only"},
            ),
        ]
    )

    with mock.patch("pitwall.agents.queue_runner.load_registry", return_value=registry):
        result = run_queue(qfx.env, qfx.repo, max_concurrency=1)

    hosted_task = result["tasks"]["T-001"]
    assert hosted_task["state"] == "parked", hosted_task
    assert hosted_task["parkReason"] == "route_down"
    assert "policy.locality" in hosted_task["parkDetail"]
    assert hosted_task["attempts"][0]["status"] == "preflight_failed"
    assert hosted_task["attempts"][0]["exitCode"] == 78
    assert not hosted_marker.exists()

    local_task = result["tasks"]["T-002"]
    assert local_task["state"] == "succeeded", local_task
    assert local_marker.exists()

    queue_id = queue_directory(qfx.env, qfx.repo).name[:12]
    local_key = policy.scope_key(queue_id=queue_id, queue_task_id="T-002")
    local_policy_file = _policy_file_path(qfx.env, local_key)
    assert local_policy_file.is_file()
    snap = (
        policy.PolicyScope(qfx.env, local_key)
        .open(policy.load_policy(local_policy_file))
        .snapshot()
    )
    assert snap["totals"]["attempts"] == 1
    assert snap["totals"]["settled"] == 1


def test_queue_failover_under_local_only_refuses_hosted_member_without_looping(
    qfx: QueueFixture,
) -> None:
    hosted_marker = qfx.root / "hosted.marker"
    local_marker = qfx.root / "local.marker"
    write_profiles(
        Path(qfx.env["PITWALL_AGENTS_PROFILES"]),
        {
            "schemaVersion": 1,
            "defaults": {"harness": "opencode", "endpointHarness": "qwen"},
            "endpoints": {
                "hosted-ep": {
                    "baseUrl": "https://hosted.example.com/v1",
                    "apiKeyEnv": "ROUTE_HOSTED_KEY",
                },
                "local-ep": {
                    "baseUrl": "http://127.0.0.1:8000/v1",
                    "apiKeyEnv": "ROUTE_LOCAL_KEY",
                },
            },
            "models": {
                "local": {
                    "model": "qwen3-coder",
                    "endpoint": "local-ep",
                    "env": {
                        "FAKE_PID_FILE": str(local_marker),
                        "FAKE_STDOUT": F1_CODEX,
                        "FAKE_EXIT": "1",
                    },
                },
                "hosted": {
                    "model": "qwen3-coder",
                    "endpoint": "hosted-ep",
                    "env": {"FAKE_PID_FILE": str(hosted_marker)},
                },
            },
            "groups": {"g": {"members": ["local", "hosted"]}},
        },
    )
    registry = _registry_with_qwen()

    head_sha = subprocess.check_output(
        ["git", "-C", str(qfx.repo), "rev-parse", "HEAD"], text=True
    ).strip()
    qfx.env["PITWALL_AGENTS_REPLAY_BASE"] = head_sha
    qfx.store.add(
        [
            queue_task(
                title="failover-local-only",
                mode="write",
                workspace="isolated",
                merge=True,
                gates=[[sys.executable, "-c", "pass"]],
                route={"group": "g"},
                policy={"schemaVersion": 1, "locality": "local-only"},
            )
        ]
    )

    with mock.patch("pitwall.agents.queue_runner.load_registry", return_value=registry):
        result = run_queue(qfx.env, qfx.repo, max_concurrency=1)

    task_rec = result["tasks"]["T-001"]
    assert local_marker.exists()
    assert not hosted_marker.exists()
    assert len(task_rec["attempts"]) == 1
    assert task_rec["attempts"][0]["status"] == "failed"
    assert task_rec["state"] == "parked"
    assert task_rec["parkReason"] == "route_down"
    assert "quota" in task_rec["parkDetail"]

    queue_id = queue_directory(qfx.env, qfx.repo).name[:12]
    key = policy.scope_key(queue_id=queue_id, queue_task_id="T-001")
    policy_file = _policy_file_path(qfx.env, key)
    snap = policy.PolicyScope(qfx.env, key).open(policy.load_policy(policy_file)).snapshot()
    assert snap["totals"]["attempts"] == 1
    assert snap["totals"]["settled"] == 1


def test_queue_group_hosted_first_under_local_only_skips_hosted_and_runs_local(
    qfx: QueueFixture,
) -> None:
    hosted_marker = qfx.root / "hosted.marker"
    local_marker = qfx.root / "local.marker"
    write_profiles(
        Path(qfx.env["PITWALL_AGENTS_PROFILES"]),
        {
            "schemaVersion": 1,
            "defaults": {"harness": "opencode", "endpointHarness": "qwen"},
            "endpoints": {
                "hosted-ep": {
                    "baseUrl": "https://hosted.example.com/v1",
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
                "local": {
                    "model": "qwen3-coder",
                    "endpoint": "local-ep",
                    "env": {"FAKE_PID_FILE": str(local_marker)},
                },
            },
            "groups": {"g": {"members": ["hosted", "local"]}},
        },
    )
    registry = _registry_with_qwen()

    qfx.store.add(
        [
            queue_task(
                title="hosted-then-local",
                mode="read",
                route={"group": "g"},
                policy={"schemaVersion": 1, "locality": "local-only"},
            )
        ]
    )

    with mock.patch("pitwall.agents.queue_runner.load_registry", return_value=registry):
        result = run_queue(qfx.env, qfx.repo, max_concurrency=1)

    task_rec = result["tasks"]["T-001"]
    assert task_rec["state"] == "succeeded", task_rec
    assert not hosted_marker.exists()
    assert local_marker.exists()
    assert len(task_rec["attempts"]) == 1
    assert task_rec["attempts"][0]["status"] == "succeeded"


def test_queue_group_failover_skips_hosted_to_second_local(
    qfx: QueueFixture,
) -> None:
    local1_marker = qfx.root / "local1.marker"
    hosted_marker = qfx.root / "hosted.marker"
    local2_marker = qfx.root / "local2.marker"
    write_profiles(
        Path(qfx.env["PITWALL_AGENTS_PROFILES"]),
        {
            "schemaVersion": 1,
            "defaults": {"harness": "opencode", "endpointHarness": "qwen"},
            "endpoints": {
                "local-ep-1": {
                    "baseUrl": "http://127.0.0.1:8001/v1",
                    "apiKeyEnv": "ROUTE_LOCAL_KEY",
                },
                "hosted-ep": {
                    "baseUrl": "https://hosted.example.com/v1",
                    "apiKeyEnv": "ROUTE_HOSTED_KEY",
                },
                "local-ep-2": {
                    "baseUrl": "http://127.0.0.1:8002/v1",
                    "apiKeyEnv": "ROUTE_LOCAL_KEY",
                },
            },
            "models": {
                "local1": {
                    "model": "qwen3-coder",
                    "endpoint": "local-ep-1",
                    "env": {
                        "FAKE_PID_FILE": str(local1_marker),
                        "FAKE_STDOUT": F1_CODEX,
                        "FAKE_EXIT": "1",
                    },
                },
                "hosted": {
                    "model": "qwen3-coder",
                    "endpoint": "hosted-ep",
                    "env": {"FAKE_PID_FILE": str(hosted_marker)},
                },
                "local2": {
                    "model": "qwen3-coder",
                    "endpoint": "local-ep-2",
                    "env": {
                        "FAKE_PID_FILE": str(local2_marker),
                        "FAKE_WRITE_RELATIVE": "delivered.txt",
                        "FAKE_WRITE_CONTENT": "from local2\n",
                        "FAKE_STDOUT": json.dumps([{"type": "result", "result": "ok"}]),
                    },
                },
            },
            "groups": {"g": {"members": ["local1", "hosted", "local2"]}},
        },
    )
    registry = _registry_with_qwen()

    head_sha = subprocess.check_output(
        ["git", "-C", str(qfx.repo), "rev-parse", "HEAD"], text=True
    ).strip()
    qfx.env["PITWALL_AGENTS_REPLAY_BASE"] = head_sha
    qfx.store.set_config("gates", {"quick": [[sys.executable, "-c", "pass"]]})
    qfx.store.add(
        [
            queue_task(
                title="failover-skip-hosted",
                mode="write",
                workspace="isolated",
                merge=True,
                route={"group": "g"},
                policy={"schemaVersion": 1, "locality": "local-only"},
            )
        ]
    )

    with mock.patch("pitwall.agents.queue_runner.load_registry", return_value=registry):
        result = run_queue(qfx.env, qfx.repo, max_concurrency=1)

    task_rec = result["tasks"]["T-001"]
    assert task_rec["state"] == "merged", task_rec
    assert local1_marker.exists()
    assert not hosted_marker.exists()
    assert local2_marker.exists()
    assert len(task_rec["attempts"]) == 2
    assert task_rec["attempts"][0]["status"] == "superseded"
    assert task_rec["attempts"][1]["status"] == "succeeded"


def test_queue_group_no_allowed_member_fails_with_policy_refusal_not_parked(
    qfx: QueueFixture,
) -> None:
    hosted1_marker = qfx.root / "hosted1.marker"
    hosted2_marker = qfx.root / "hosted2.marker"
    write_profiles(
        Path(qfx.env["PITWALL_AGENTS_PROFILES"]),
        {
            "schemaVersion": 1,
            "defaults": {"harness": "opencode", "endpointHarness": "qwen"},
            "endpoints": {
                "hosted-ep-1": {
                    "baseUrl": "https://hosted-one.example.com/v1",
                    "apiKeyEnv": "ROUTE_HOSTED_KEY",
                },
                "hosted-ep-2": {
                    "baseUrl": "https://hosted-two.example.com/v1",
                    "apiKeyEnv": "ROUTE_HOSTED_KEY",
                },
            },
            "models": {
                "hosted1": {
                    "model": "qwen3-coder",
                    "endpoint": "hosted-ep-1",
                    "env": {"FAKE_PID_FILE": str(hosted1_marker)},
                },
                "hosted2": {
                    "model": "qwen3-coder",
                    "endpoint": "hosted-ep-2",
                    "env": {"FAKE_PID_FILE": str(hosted2_marker)},
                },
            },
            "groups": {"g": {"members": ["hosted1", "hosted2"]}},
        },
    )
    registry = _registry_with_qwen()

    qfx.store.add(
        [
            queue_task(
                title="all-hosted-refused",
                mode="read",
                route={"group": "g"},
                policy={"schemaVersion": 1, "locality": "local-only"},
            ),
            queue_task(
                title="dependent",
                mode="read",
                dependsOn=["T-001"],
            ),
        ]
    )

    with mock.patch("pitwall.agents.queue_runner.load_registry", return_value=registry):
        result = run_queue(qfx.env, qfx.repo, max_concurrency=1)

    task_rec = result["tasks"]["T-001"]
    assert task_rec["state"] == "failed", task_rec
    assert task_rec.get("outcome") == "failed"
    assert "parkReason" not in task_rec
    assert "policy refused (policy.locality):" in task_rec.get("error", "")
    assert not hosted1_marker.exists()
    assert not hosted2_marker.exists()
    assert task_rec.get("attempts", []) == []
    assert not (state_root(qfx.env) / "policy").exists()

    dep_rec = result["tasks"]["T-002"]
    assert dep_rec["state"] == "failed"
    assert dep_rec.get("outcome") == "blocked"


def test_queue_group_no_allowed_member_redacts_routes_and_blocks_exhausted_failover(
    qfx: QueueFixture,
) -> None:
    local1_marker = qfx.root / "local1.marker"
    local2_marker = qfx.root / "local2.marker"
    write_profiles(
        Path(qfx.env["PITWALL_AGENTS_PROFILES"]),
        {
            "schemaVersion": 1,
            "defaults": {"harness": "opencode", "endpointHarness": "qwen"},
            "endpoints": {
                "local-ep-1": {
                    "baseUrl": "http://127.0.0.1:8001/v1",
                    "apiKeyEnv": "ROUTE_LOCAL_KEY",
                },
                "local-ep-2": {
                    "baseUrl": "http://127.0.0.1:8002/v1",
                    "apiKeyEnv": "ROUTE_LOCAL_KEY",
                },
            },
            "models": {
                "local1": {
                    "model": "qwen3-coder",
                    "endpoint": "local-ep-1",
                    "account": "acct-secret-88",
                    "env": {
                        "FAKE_PID_FILE": str(local1_marker),
                        "FAKE_STDOUT": F1_CODEX,
                        "FAKE_EXIT": "1",
                    },
                },
                "local2": {
                    "model": "qwen3-coder",
                    "endpoint": "local-ep-2",
                    "env": {"FAKE_PID_FILE": str(local2_marker)},
                },
            },
            "groups": {"g": {"members": ["local1", "local2"]}},
        },
    )
    registry = _registry_with_qwen()
    head_sha = subprocess.check_output(
        ["git", "-C", str(qfx.repo), "rev-parse", "HEAD"], text=True
    ).strip()
    qfx.env["PITWALL_AGENTS_REPLAY_BASE"] = head_sha
    qfx.store.set_config("gates", {"quick": [[sys.executable, "-c", "pass"]]})
    qfx.store.add(
        [
            queue_task(
                title="redacted-routes-refusal",
                mode="read",
                route={"group": "g"},
                policy={"schemaVersion": 1, "routes": ["alice@corp.example", "acct-secret-88"]},
            ),
            queue_task(
                title="exhausted-failover",
                mode="write",
                workspace="isolated",
                merge=True,
                route={"group": "g"},
                policy={"schemaVersion": 1, "maxAttempts": 1},
            ),
        ]
    )

    with mock.patch("pitwall.agents.queue_runner.load_registry", return_value=registry):
        result = run_queue(qfx.env, qfx.repo, max_concurrency=1)

    t1 = result["tasks"]["T-001"]
    assert t1["state"] == "failed"
    assert "policy refused (policy.route_not_allowed):" in t1.get("error", "")
    assert "alice@corp.example" not in t1["error"]
    assert "acct-secret-88" not in t1["error"]

    t2 = result["tasks"]["T-002"]
    assert local1_marker.exists()
    assert not local2_marker.exists()
    assert len(t2["attempts"]) == 1
    assert t2["state"] == "parked"
    assert t2["parkReason"] == "route_down"


# -- 4. Auto-answers under policy --------------------------------------------


def _make_ask_context(
    tmp_path: Path,
    *,
    task_policy: dict[str, Any] | None = None,
) -> tuple[dict[str, str], str, dict[str, Any], _StateController, RunStore, EventEmitter]:
    env = {"PITWALL_AGENTS_STATE_HOME": str(tmp_path / "state"), "HOME": str(tmp_path / "home")}
    dispatch_id = "00000000-0000-4000-8000-0000000000f1"
    store = RunStore(state_root(env), dispatch_id)
    store.path.mkdir(parents=True)
    write_channel_config(
        store,
        ChannelConfig(dispatch_id, orchestrator_session="sess-auto", harness="opencode"),
    )
    ask = store.mailbox().write_ask(
        blocked_on="naming",
        question="Which suffix?",
        options=[{"id": "a", "text": "-alpha"}, {"id": "b", "text": "-beta"}],
        default="a",
        deadline_s=60,
        severity="normal",
    )
    wf_dir = tmp_path / "wf"
    wf_dir.mkdir(exist_ok=True)
    task_record: dict[str, Any] = {"state": "waiting_for_answer", "attempts": []}
    if task_policy is not None:
        task_record["policy"] = task_policy
    controller = _StateController(
        wf_dir,
        {"workflowId": "wf-auto", "tasks": {"agent": task_record}},
    )
    emitter = EventEmitter(store, harness="workflow", model="channel")
    return env, dispatch_id, ask, controller, store, emitter


def _read_events(store: RunStore) -> list[dict[str, Any]]:
    return [
        json.loads(line)
        for line in store.artifact("events.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def test_auto_answer_local_only_hosted_endpoint_never_calls_request_choice(tmp_path: Path) -> None:
    env, dispatch_id, ask, controller, store, emitter = _make_ask_context(
        tmp_path,
        task_policy={"schemaVersion": 1, "locality": "local-only"},
    )
    hosted_entry = {
        "model": "hosted-model",
        "endpoint": {"baseUrl": "https://hosted.example.com/v1", "apiKeyEnv": "K"},
    }
    auto = _AutoAnswer("hosted", hosted_entry, 5.0, None)

    def fail_if_called(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("request_choice must not be called when policy refuses")

    with mock.patch.object(channel_policy, "request_choice", side_effect=fail_if_called):
        _answer_or_escalate(
            [ask], set(), "agent", dispatch_id, controller, env, auto, store, emitter
        )

    assert store.mailbox().get_answer(ask["ask_id"]) is None
    events = _read_events(store)
    escalated = [ev for ev in events if ev["event"] == "ask.escalated"]
    assert len(escalated) == 1
    assert escalated[0]["data"]["reason"].startswith("policy refused (policy.locality):")
    assert not (state_root(env) / "policy").exists()


def test_auto_answer_spend_and_token_limits_escalate_consumption_unknown(tmp_path: Path) -> None:
    for idx, limit_block in enumerate(
        [
            {"spendUsd": {"limit": 1.0, "mode": "advisory"}},
            {"spendUsd": {"limit": 1.0, "mode": "hard"}},
            {"tokens": {"limit": 500, "mode": "advisory"}},
        ]
    ):
        case_dir = tmp_path / f"case-{idx}"
        case_dir.mkdir()
        env, dispatch_id, ask, controller, store, emitter = _make_ask_context(
            case_dir,
            task_policy={"schemaVersion": 1, **limit_block},
        )
        local_entry = {
            "model": "local-model",
            "endpoint": {"baseUrl": "http://127.0.0.1:8000/v1", "apiKeyEnv": "K"},
        }
        auto = _AutoAnswer("local", local_entry, 5.0, None)

        def fail_if_called(*_args: Any, **_kwargs: Any) -> Any:
            raise AssertionError("request_choice must not be called when consumption is unknown")

        with mock.patch.object(channel_policy, "request_choice", side_effect=fail_if_called):
            _answer_or_escalate(
                [ask], set(), "agent", dispatch_id, controller, env, auto, store, emitter
            )

        assert store.mailbox().get_answer(ask["ask_id"]) is None
        escalated = [ev for ev in _read_events(store) if ev["event"] == "ask.escalated"]
        assert len(escalated) == 1
        assert escalated[0]["data"]["reason"].startswith(
            "policy refused (policy.consumption_unknown):"
        )


def test_auto_answer_without_policy_and_with_local_only_local_endpoint_calls_request_choice(
    tmp_path: Path,
) -> None:
    with mock.patch.dict(
        os.environ, {"NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost"}
    ):
        stub = PolicyStub()
        try:
            for idx, task_policy in enumerate(
                [None, {"schemaVersion": 1, "locality": "local-only"}]
            ):
                case_dir = tmp_path / f"ok-{idx}"
                case_dir.mkdir()
                env, dispatch_id, ask, controller, store, emitter = _make_ask_context(
                    case_dir, task_policy=task_policy
                )
                env["STUB_KEY"] = "stub-secret"
                auto = _AutoAnswer("policy-stub", stub.entry, 5.0, None)
                with mock.patch.object(
                    channel_policy, "request_choice", wraps=channel_policy.request_choice
                ) as spy:
                    _answer_or_escalate(
                        [ask],
                        set(),
                        "agent",
                        dispatch_id,
                        controller,
                        env,
                        auto,
                        store,
                        emitter,
                    )
                    assert spy.call_count == 1
                ans = store.mailbox().get_answer(ask["ask_id"])
                assert ans is not None
                assert ans["choice"] == "b"
        finally:
            stub.close()


def test_workflow_scheduler_auto_answer_refuses_hosted_endpoint_and_escalates(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    env = _prod_env(tmp_path)
    registry = _registry_with_qwen()
    write_profiles(
        Path(env["PITWALL_AGENTS_PROFILES"]),
        {
            "schemaVersion": 1,
            "defaults": {"endpointHarness": "qwen"},
            "models": {
                "hosted-answer": {
                    "model": "qwen3-coder",
                    "endpoint": {
                        "baseUrl": "https://hosted.example.com/v1",
                        "apiKeyEnv": "ROUTE_HOSTED_KEY",
                    },
                }
            },
        },
    )
    wf_path = _write_workflow_file(
        tmp_path,
        {
            "schemaVersion": 1,
            "name": "auto-answer-policy",
            "defaults": {
                "askSupport": True,
                "autoAnswer": {"route": "hosted-answer", "timeoutSeconds": 5},
            },
            "tasks": {
                "agent": {
                    "route": {"provider": "opencode", "model": "test/model-1"},
                    "mode": "read",
                    "prompt": {"text": "ask then finish"},
                    "policy": {"schemaVersion": 1, "locality": "local-only"},
                }
            },
        },
    )

    class PausingOnceRunner:
        def __call__(
            self,
            task_id: str,
            task_value: Any,
            prompt: bytes,
            attempt: int,
            dispatch_id: str,
            workflow_id: str,
            workflow_dir: Path,
            run_env: dict[str, str],
            repo_root: Path,
        ) -> AttemptOutcome:
            store = RunStore(state_root(run_env), dispatch_id)
            store.path.mkdir(parents=True, exist_ok=True)
            store.mailbox().write_ask(
                blocked_on="naming",
                question="Which suffix?",
                options=[{"id": "a", "text": "-alpha"}, {"id": "b", "text": "-beta"}],
                default="a",
                deadline_s=60,
            )
            atomic_write_json(
                store.artifact("run.json"),
                {
                    "schemaVersion": 1,
                    "dispatchId": dispatch_id,
                    "state": "paused",
                    "provider": "opencode",
                    "model": "test/model-1",
                    "attempt": 1,
                },
            )
            return AttemptOutcome(dispatch_id, "paused", 75)

        def resume(
            self,
            task_id: str,
            task_value: Any,
            attempt: int,
            dispatch_id: str,
            workflow_id: str,
            workflow_dir: Path,
            run_env: dict[str, str],
            repo_root: Path,
        ) -> AttemptOutcome:
            return AttemptOutcome(dispatch_id, "succeeded", 0)

    def operator_watcher() -> None:
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            runs_dir = state_root(env) / "runs"
            if runs_dir.is_dir():
                for run_dir in runs_dir.iterdir():
                    events_file = run_dir / "events.jsonl"
                    if not events_file.is_file():
                        continue
                    events = [
                        json.loads(line)
                        for line in events_file.read_text(encoding="utf-8").splitlines()
                        if line.strip()
                    ]
                    escalated = [ev for ev in events if ev["event"] == "ask.escalated"]
                    if escalated:
                        ask_id = escalated[0]["data"]["askId"]
                        answer_ask(
                            env,
                            run_dir.name,
                            ask_id,
                            choice="a",
                            answered_by="operator",
                            note="operator choice",
                            harness="operator",
                        )
                        return
            time.sleep(0.05)

    thread = threading.Thread(target=operator_watcher, daemon=True)
    thread.start()
    try:
        with mock.patch.object(
            channel_policy,
            "request_choice",
            side_effect=AssertionError("request_choice must not be called"),
        ):
            state = run_workflow(
                wf_path,
                host="copilot",
                repo_root=repo,
                env=env,
                registry=registry,
                runner=PausingOnceRunner(),
            )
    finally:
        thread.join(timeout=5)

    assert state["status"] == "succeeded", state
    dispatch_id = state["tasks"]["agent"]["attempts"][0]["dispatchId"]
    events = _read_events(RunStore(state_root(env), dispatch_id))
    escalated = [ev for ev in events if ev["event"] == "ask.escalated"]
    assert len(escalated) == 1
    assert escalated[0]["data"]["reason"].startswith("policy refused (policy.locality):")


def test_workflow_fix_round_reuses_same_policy_scope_and_env(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    env = _prod_env(tmp_path)
    wf_path = _write_workflow_file(
        tmp_path,
        {
            "schemaVersion": 1,
            "name": "fix-round-policy",
            "tasks": {
                "work": {
                    "route": {"provider": "opencode", "model": "test/model-1"},
                    "mode": "write",
                    "workspace": "isolated",
                    "gates": [[sys.executable, "-c", "import sys; sys.exit(1)"]],
                    "maxFixRounds": 1,
                    "policy": {"schemaVersion": 1, "maxAttempts": 2},
                    "prompt": {"text": "do work"},
                }
            },
        },
    )

    seen_envs: list[tuple[str | None, str | None]] = []

    class RecordingRunner:
        def __call__(
            self,
            task_id: str,
            task_value: Any,
            prompt: bytes,
            attempt: int,
            dispatch_id: str,
            workflow_id: str,
            workflow_dir: Path,
            run_env: dict[str, str],
            repo_root: Path,
        ) -> AttemptOutcome:
            seen_envs.append(
                (
                    run_env.get("PITWALL_AGENTS_POLICY_SCOPE"),
                    run_env.get("PITWALL_AGENTS_POLICY_FILE"),
                )
            )
            from tests.agents.test_scheduler_delivery import DeliveryRunner

            return DeliveryRunner(env, repo)(
                task_id,
                task_value,
                prompt,
                attempt,
                dispatch_id,
                workflow_id,
                workflow_dir,
                run_env,
                repo_root,
            )

    state = run_workflow(
        wf_path,
        host="copilot",
        repo_root=repo,
        env=env,
        registry=_registry_with_qwen(),
        runner=RecordingRunner(),
    )
    assert state["tasks"]["work"]["state"] == "verification_failed"
    assert len(seen_envs) == 2
    expected_key = policy.scope_key(workflow_id=state["workflowId"], task_id="work")
    expected_file = str(_policy_file_path(env, expected_key))
    assert seen_envs == [(expected_key, expected_file), (expected_key, expected_file)]
    assert Path(expected_file).is_file()
