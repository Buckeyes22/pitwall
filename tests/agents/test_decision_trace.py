"""Tests for R19-B dispatch decision traces, group join, runs show, board, and parity."""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from pitwall.agents import (
    board_api,
    dispatch,
    policy,
    profiles,
    profiles_resolve,
    rests,
    route_explain,
)
from pitwall.agents.errors import EX_CONFIG
from pitwall.agents.failure import Failure
from pitwall.agents.mailbox import Mailbox
from pitwall.agents.paths import state_root
from pitwall.agents.queue_store import QueueStore
from pitwall.agents.registry import load_registry
from pitwall.agents.result import validate_result
from tests.agents.shim_test_support import PITWALL, ShimSandbox
from tests.agents.test_dispatch_rests import git_repository
from tests.agents.test_runs_resume import _FAKE_HARNESS as RESUME_FAKE_HARNESS

SECRET_URL = "https://private-vllm.corp.internal:8443/v1"
SECRET_KEY = "sk-top-secret-r19b-value"
SECRET_EMAIL = "operator.private@corp.example"
SECRET_PROMPT = "PROMPT_SECRET_DO_NOT_RECORD_9911"


@pytest.fixture
def sandbox() -> Iterator[ShimSandbox]:
    value = ShimSandbox()
    try:
        yield value
    finally:
        value.cleanup()


def _routes_config() -> dict[str, Any]:
    return {
        "schemaVersion": 1,
        "defaults": {"harness": "opencode", "endpointHarness": "qwen"},
        "endpoints": {
            "hosted-ep": {
                "baseUrl": SECRET_URL,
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
                "account": "acct-private",
            },
            "local-b": {
                "model": "qwen3-coder",
                "harness": "qwen",
                "endpoint": "local-ep",
            },
        },
        "groups": {
            "work-group": {"members": ["hosted-a", "local-b"]},
        },
    }


def _env(sandbox: ShimSandbox, **extra: str) -> dict[str, str]:
    return sandbox.environment(
        ROUTE_HOSTED_KEY=SECRET_KEY,
        ROUTE_LOCAL_KEY="sk-local-key-value",
        OPERATOR_EMAIL=SECRET_EMAIL,
        **extra,
    )


def _setup(sandbox: ShimSandbox, **extra: str) -> tuple[dict[str, str], Path]:
    sandbox.write_routes(_routes_config())
    sandbox.install_harness("qwen")
    prompt = sandbox.prompt(f"do some work; ignore {SECRET_PROMPT}\n")
    return _env(sandbox, **extra), prompt


def _subject(env: dict[str, str], sandbox: ShimSandbox, endpoint: str) -> str:
    return rests.subject_for(
        harness="qwen",
        model="qwen3-coder",
        endpoint=endpoint,
        env=env,
        home=sandbox.home,
    )


def _write_rest(
    env: dict[str, str],
    sandbox: ShimSandbox,
    endpoint: str,
    *,
    evidence: str = "rate limit hit",
) -> str:
    subject = _subject(env, sandbox, endpoint)
    now = datetime.now(UTC)
    rests.record_failure(
        env,
        subject,
        Failure("rate", now + timedelta(minutes=20), evidence),
        now=now,
        dispatch_id=str(uuid.uuid4()),
        harness="qwen",
        route=None,
    )
    return subject


def verify_decision_parity(
    decision_doc: dict[str, Any],
    *,
    env: dict[str, str],
    config: dict[str, Any],
    home: Path,
) -> dict[str, Any]:
    """Re-run ``route_explain.explain`` on a recorded ``decision.json`` snapshot and check parity."""
    trace = decision_doc["trace"]
    snap = route_explain.Availability.from_dict(decision_doc["snapshot"])
    assert snap.digest == decision_doc["snapshotDigest"] == trace["inputs"]["snapshotDigest"]
    pol_block = trace.get("policy")
    pol = (
        policy.parse_policy(pol_block["summary"])
        if isinstance(pol_block, dict) and isinstance(pol_block.get("summary"), dict)
        else None
    )
    scope_state = decision_doc.get("scopeState")
    replayed = route_explain.explain(
        trace["requested"],
        env=env,
        config=config,
        now=snap.now,
        policy=pol,
        scope_state=scope_state,
        availability=snap,
        registry=load_registry(),
        home=home,
    )
    assert replayed["chosen"] == trace["chosen"]
    assert replayed["abstained"] == trace["abstained"]
    assert replayed["inputs"]["snapshotDigest"] == decision_doc["snapshotDigest"]
    return replayed


def test_direct_route_dispatch_writes_decision_json_and_keeps_result_valid(
    sandbox: ShimSandbox,
) -> None:
    parent_id = str(uuid.uuid4())
    env, prompt = _setup(
        sandbox,
        PITWALL_AGENTS_WORKFLOW_ID="wf-101",
        PITWALL_AGENTS_TASK_ID="task-alpha",
        PITWALL_AGENTS_QUEUE_TASK_ID="T-007",
        PITWALL_AGENTS_ATTEMPT="2",
        PITWALL_AGENTS_CHANNEL_DISPATCH_ID=parent_id,
    )
    completed = sandbox.run_route(["local-b", str(prompt)], env=env)
    assert completed.returncode == 0, completed.stderr.decode(errors="replace")

    (run_dir,) = sandbox.run_directories()
    result_doc = json.loads((run_dir / "result.json").read_text(encoding="utf-8"))
    validate_result(result_doc)

    decision_doc, reason = dispatch.read_decision(run_dir)
    assert reason is None and decision_doc is not None
    assert decision_doc["schemaVersion"] == 1
    assert decision_doc["dispatchId"] == run_dir.name
    assert decision_doc["workflowId"] == "wf-101"
    assert decision_doc["taskId"] == "task-alpha"
    assert decision_doc["queueTaskId"] == "T-007"
    assert decision_doc["groupId"] is None
    assert decision_doc["attempt"] == 2
    assert decision_doc["parentDispatchId"] == parent_id
    assert decision_doc["trace"]["chosen"] == {
        "route": "local-b",
        "harness": "qwen",
        "model": "qwen3-coder",
    }
    assert decision_doc["snapshotDigest"] == decision_doc["trace"]["inputs"]["snapshotDigest"]

    reg = load_registry()
    cfg = profiles.load_profiles(env, registry=reg)
    verify_decision_parity(decision_doc, env=env, config=cfg, home=sandbox.home)


def test_policy_refusals_and_rest_advice_write_decision_json_and_preserve_exit_codes(
    sandbox: ShimSandbox,
) -> None:
    env, prompt = _setup(sandbox)
    policy_path = sandbox.root / "local-only.json"
    policy_path.write_text(
        json.dumps({"schemaVersion": 1, "locality": "local-only", "maxAttempts": 2}),
        encoding="utf-8",
    )

    refused = sandbox.run_route(
        ["hosted-a", str(prompt), f"--routing-policy={policy_path}"],
        env=env,
    )
    assert refused.returncode == EX_CONFIG, refused.stderr.decode(errors="replace")

    runs = sandbox.run_directories()
    assert len(runs) == 1
    decision_doc, reason = dispatch.read_decision(runs[0])
    assert reason is None and decision_doc is not None
    assert decision_doc["trace"]["chosen"] is None
    assert decision_doc["trace"]["abstained"]["code"] == "policy.locality"
    assert decision_doc["trace"]["policy"]["remaining"]["attempts"] == 2

    reg = load_registry()
    cfg = profiles.load_profiles(env, registry=reg)
    verify_decision_parity(decision_doc, env=env, config=cfg, home=sandbox.home)

    _write_rest(env, sandbox, "local-ep", evidence="429 too many requests")
    completed = sandbox.run_route(["local-b", str(prompt)], env=env)
    assert completed.returncode == 0
    rest_run = max(sandbox.run_directories(), key=lambda p: p.stat().st_mtime_ns)
    rest_doc, rest_reason = dispatch.read_decision(rest_run)
    assert rest_reason is None and rest_doc is not None
    assert rest_doc["trace"]["chosen"]["route"] == "local-b"
    assert rest_doc["trace"]["abstained"] is None
    assert rest_doc["trace"]["candidates"][0]["rest"]["reason"] == "rate: 429 too many requests"
    verify_decision_parity(rest_doc, env=env, config=cfg, home=sandbox.home)


def test_group_resting_first_member_joins_group_trace_and_runs_show(
    sandbox: ShimSandbox,
) -> None:
    env, prompt = _setup(sandbox, PITWALL_AGENTS_WORKFLOW_ID="wf-grp", PITWALL_AGENTS_TASK_ID="t-1")
    _write_rest(env, sandbox, "hosted-ep", evidence="quota exhausted on hosted")
    policy_path = sandbox.root / "allow-all.json"
    policy_path.write_text(
        json.dumps({"schemaVersion": 1, "maxAttempts": 4}),
        encoding="utf-8",
    )

    completed = sandbox.run_route(
        ["work-group", str(prompt), f"--routing-policy={policy_path}"],
        env=env,
    )
    assert completed.returncode == 0, completed.stderr.decode(errors="replace")

    (run_dir,) = sandbox.run_directories()
    member_doc, reason = dispatch.read_decision(run_dir)
    assert reason is None and member_doc is not None
    group_id = member_doc["groupId"]
    assert group_id is not None

    root = state_root(env)
    group_result = json.loads((root / "groups" / f"{group_id}.json").read_text(encoding="utf-8"))
    assert group_result["groupId"] == group_id
    assert group_result["selectedDispatchId"] == run_dir.name

    group_trace = profiles_resolve.read_group_decision(root, group_id)
    assert group_trace is not None
    assert group_trace["groupId"] == group_id
    assert group_trace["workflowId"] == "wf-grp"
    assert group_trace["taskId"] == "t-1"
    assert group_trace["chosen"]["route"] == "local-b"
    assert group_trace["chosen"]["dispatchId"] == run_dir.name
    (member,) = group_trace["members"]
    assert member["route"] == "local-b"
    assert member["dispatchId"] == run_dir.name
    first, second = group_trace["trace"]["candidates"]
    assert first["route"] == "local-b"
    assert second["route"] == "hosted-a" and second["skipReasons"] == []
    assert second["rest"] is not None

    # Parity on both group trace and member decision.json.
    reg = load_registry()
    cfg = profiles.load_profiles(env, registry=reg)
    verify_decision_parity(group_trace, env=env, config=cfg, home=sandbox.home)
    verify_decision_parity(member_doc, env=env, config=cfg, home=sandbox.home)

    # `pitwall agents runs show <id>` prints Routing decision on stderr while keeping stdout valid JSON.
    shown = subprocess.run(
        [str(PITWALL), "agents", "runs", "show", run_dir.name],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert shown.returncode == 0, shown.stderr
    assert json.loads(shown.stdout)["dispatchId"] == run_dir.name
    assert "Routing decision:" in shown.stderr
    assert "chosen: local-b" in shown.stderr
    assert "skipped: none" in shown.stderr
    assert "attempts=4" in shown.stderr
    assert f"group={group_id}" in shown.stderr

    # Missing/unreadable decision.json prints one-line note and never fails runs show.
    decision_path = run_dir / dispatch.DECISION_FILE
    decision_path.write_text("{broken", encoding="utf-8")
    corrupt_show = subprocess.run(
        [str(PITWALL), "agents", "runs", "show", run_dir.name],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert corrupt_show.returncode == 0
    assert "Routing decision: unavailable (unreadable decision.json)" in corrupt_show.stderr

    decision_path.unlink()
    missing_show = subprocess.run(
        [str(PITWALL), "agents", "runs", "show", run_dir.name],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert missing_show.returncode == 0
    assert "Routing decision: unavailable (missing decision.json)" in missing_show.stderr


def test_availability_change_between_dispatches_explained_by_explain_diff(
    sandbox: ShimSandbox,
) -> None:
    env, prompt = _setup(sandbox)

    first = sandbox.run_route(["work-group", str(prompt)], env=env)
    assert first.returncode == 0, first.stderr.decode(errors="replace")
    (first_run,) = sandbox.run_directories()
    first_member_doc, _ = dispatch.read_decision(first_run)
    assert first_member_doc is not None
    assert first_member_doc["trace"]["chosen"]["route"] == "hosted-a"
    first_group = profiles_resolve.read_group_decision(
        state_root(env), str(first_member_doc["groupId"])
    )
    assert first_group is not None

    # Mutate availability between dispatches by resting hosted-a.
    _write_rest(env, sandbox, "hosted-ep", evidence="rate limited between runs")

    second = sandbox.run_route(["work-group", str(prompt)], env=env)
    assert second.returncode == 0, second.stderr.decode(errors="replace")
    second_run = next(p for p in sandbox.run_directories() if p != first_run)
    second_member_doc, _ = dispatch.read_decision(second_run)
    assert second_member_doc is not None
    assert second_member_doc["trace"]["chosen"]["route"] == "local-b"
    second_group = profiles_resolve.read_group_decision(
        state_root(env), str(second_member_doc["groupId"])
    )
    assert second_group is not None

    # Parity on the first decision STILL holds even though hosted-a is now resting on disk.
    reg = load_registry()
    cfg = profiles.load_profiles(env, registry=reg)
    verify_decision_parity(first_member_doc, env=env, config=cfg, home=sandbox.home)
    verify_decision_parity(first_group, env=env, config=cfg, home=sandbox.home)

    diffs = route_explain.explain_diff(first_group["trace"], second_group["trace"])
    assert any("hosted-a" in line and "resting" in line for line in diffs)
    assert any("changed from hosted-a to local-b" in line for line in diffs)


def test_redaction_across_decision_json_group_trace_runs_show_and_board(
    sandbox: ShimSandbox,
) -> None:
    env, prompt = _setup(sandbox, PITWALL_AGENTS_QUEUE_TASK_ID="T-001")
    _write_rest(
        env,
        sandbox,
        "hosted-ep",
        evidence=f"POST {SECRET_URL} key={SECRET_KEY} account={SECRET_EMAIL}",
    )

    completed = sandbox.run_route(["work-group", str(prompt)], env=env)
    assert completed.returncode == 0, completed.stderr.decode(errors="replace")

    (run_dir,) = sandbox.run_directories()
    decision_text = (run_dir / dispatch.DECISION_FILE).read_text(encoding="utf-8")
    group_id = json.loads(decision_text)["groupId"]
    group_text = (state_root(env) / "groups" / f"{group_id}.decision.json").read_text(
        encoding="utf-8"
    )

    shown = subprocess.run(
        [str(PITWALL), "agents", "runs", "show", run_dir.name],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert shown.returncode == 0

    repo = git_repository(sandbox)
    store = QueueStore(env, repo)
    store.add([{"title": "test task", "prompt": f"secret {SECRET_PROMPT}"}])

    def _attach_attempt(doc: dict[str, Any]) -> None:
        doc["tasks"][0]["state"] = "succeeded"
        doc["tasks"][0]["attempts"] = [{"dispatchId": run_dir.name}]

    store.edit(_attach_attempt)
    board_payload = board_api.board_routes(env, repo)[("GET", "/api/queue")]({})
    board_text = json.dumps(board_payload)
    routing_summary = board_payload["tasks"][0]["routingDecision"]
    assert routing_summary["chosen"]["route"] == "local-b"
    assert routing_summary["groupId"] == group_id
    assert routing_summary["skipped"] == []

    for blob_name, blob in (
        ("decision.json", decision_text),
        ("group.decision.json", group_text),
        ("runs show stdout", shown.stdout),
        ("runs show stderr", shown.stderr),
        ("board /api/queue", board_text),
    ):
        for secret in (SECRET_URL, SECRET_KEY, SECRET_EMAIL, SECRET_PROMPT):
            assert secret not in blob, f"{secret!r} leaked into {blob_name}"


def test_sidecar_write_failure_is_isolated_and_emits_decision_error(
    sandbox: ShimSandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    env, prompt = _setup(sandbox)

    def _run_once(*, fail_write: bool) -> dict[str, Any]:
        run_id = str(uuid.uuid4())
        call_env = {**env, "PITWALL_AGENTS_DISPATCH_ID": run_id}
        reg = load_registry()
        cfg = profiles.load_profiles(call_env, registry=reg)
        resolved = profiles_resolve.resolve_profile(
            "local-b",
            registry=reg,
            routes=cfg,
            env=call_env,
            home=sandbox.home,
            prompt_source=str(prompt),
            caller_args=(),
        )
        child_env = {**call_env, **resolved.env_updates}

        def _raise_write(_run_dir: Path, _record: Any) -> None:
            raise OSError("simulated disk full")

        with monkeypatch.context() as patch:
            if fail_write:
                patch.setattr(dispatch, "write_decision", _raise_write)
            buf = io.BytesIO()
            fake_stdout = io.TextIOWrapper(buf, encoding="utf-8", write_through=True)
            patch.setattr(os, "environ", child_env)
            patch.setattr("sys.stdout", fake_stdout)
            with contextlib.redirect_stderr(io.StringIO()):
                code = dispatch.dispatch_legacy(
                    resolved.harness,
                    list(resolved.argv),
                    environ=child_env,
                    route=resolved,
                )
            stdout_bytes = buf.getvalue()
        run_dir = state_root(call_env) / "runs" / run_id
        result_text = (
            (run_dir / "result.json").read_text(encoding="utf-8").replace(run_id, "<RUN_ID>")
        )
        result_doc = json.loads(result_text)
        # Normalize timestamps and wallMs before comparing control vs failed run.
        result_doc["createdAt"] = "<TS>"
        result_doc["startedAt"] = "<TS>"
        result_doc["finishedAt"] = "<TS>"
        result_doc["wallMs"] = 0
        events = [
            json.loads(line)
            for line in (run_dir / "events.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        return {
            "code": code,
            "stdout": stdout_bytes,
            "result": result_doc,
            "events": events,
            "has_decision": (run_dir / dispatch.DECISION_FILE).exists(),
        }

    control = _run_once(fail_write=False)
    failed = _run_once(fail_write=True)

    assert control["has_decision"] is True
    assert failed["has_decision"] is False
    assert failed["code"] == control["code"] == 0
    assert failed["stdout"] == control["stdout"]
    assert failed["result"] == control["result"]

    errors = [event for event in failed["events"] if event["event"] == "decision.error"]
    assert len(errors) == 1
    assert errors[0]["data"] == {"errorType": "OSError"}


def test_group_policy_refusal_skip_and_board_strips_cost_fields(sandbox: ShimSandbox) -> None:
    env, prompt = _setup(sandbox)
    pol_path = sandbox.root / "local-policy.json"
    pol_path.write_text(
        json.dumps(
            {
                "schemaVersion": 1,
                "locality": "local-only",
                "maxAttempts": 3,
                "spendUsd": {"limit": 5.0, "mode": "advisory"},
            }
        ),
        encoding="utf-8",
    )

    completed = sandbox.run_route(
        ["work-group", str(prompt), f"--routing-policy={pol_path}"],
        env=env,
    )
    assert completed.returncode == 0, completed.stderr.decode(errors="replace")
    (run_dir,) = sandbox.run_directories()
    member_doc, _ = dispatch.read_decision(run_dir)
    assert member_doc is not None
    group_id = str(member_doc["groupId"])
    group_doc = profiles_resolve.read_group_decision(state_root(env), group_id)
    assert group_doc is not None
    assert group_doc["members"][0]["route"] == "hosted-a"
    assert group_doc["members"][0]["policyRefusal"]["code"] == "policy.locality"
    assert group_doc["chosen"]["route"] == "local-b"

    repo = git_repository(sandbox)
    store = QueueStore(env, repo)
    store.add([{"title": "policy group task", "prompt": "run"}])

    def _attach(doc: dict[str, Any]) -> None:
        doc["tasks"][0]["state"] = "succeeded"
        doc["tasks"][0]["attempts"] = [{"dispatchId": run_dir.name}]

    store.edit(_attach)
    payload = board_api.board_routes(env, repo)[("GET", "/api/queue")]({})
    rd = payload["tasks"][0]["routingDecision"]
    assert rd["skipped"][0]["policyRefusal"]["code"] == "policy.locality"
    assert "spendUsd" not in rd["policy"]["remaining"]


def _decision_or_fail(run_dir: Path) -> dict[str, Any]:
    doc, reason = dispatch.read_decision(run_dir)
    assert reason is None and doc is not None
    return doc


def test_direct_shim_decision_records_the_harness_and_model_used(sandbox: ShimSandbox) -> None:
    sandbox.install_harness("codex")
    prompt = sandbox.prompt("direct shim decision\n")
    completed = sandbox.run(
        "codex",
        [str(prompt), "-m", "custom-model-not-in-profiles"],
        env=sandbox.environment(),
    )
    assert completed.returncode == 0, completed.stderr.decode(errors="replace")
    (run_dir,) = sandbox.run_directories()
    trace = _decision_or_fail(run_dir)["trace"]
    assert trace["chosen"] == {
        "route": None,
        "harness": "codex",
        "model": "custom-model-not-in-profiles",
    }
    assert trace["abstained"] is None

    default_run = sandbox.run("codex", [str(prompt)], env=sandbox.environment())
    assert default_run.returncode == 0, default_run.stderr.decode(errors="replace")
    default_dir = max(sandbox.run_directories(), key=lambda path: path.stat().st_mtime_ns)
    default_trace = _decision_or_fail(default_dir)["trace"]
    assert default_trace["chosen"] == {
        "route": None,
        "harness": "codex",
        "model": "codex-default",
    }
    assert default_trace["abstained"] is None


def test_resumed_route_refusal_trace_uses_reservation_route_and_refusal_code(
    sandbox: ShimSandbox,
) -> None:
    target = sandbox.bin / "qwen"
    target.write_text(
        RESUME_FAKE_HARNESS.format(runtime=str(Path(__file__).resolve().parents[2] / "src")),
        encoding="utf-8",
    )
    target.chmod(0o755)
    prompt = sandbox.prompt("resume decision locality\n")
    sandbox.write_routes(
        {
            "schemaVersion": 1,
            "defaults": {"harness": "opencode", "endpointHarness": "qwen"},
            "endpoints": {
                "ep": {"baseUrl": "http://127.0.0.1:8000/v1", "apiKeyEnv": "ROUTE_API_KEY"},
            },
            "models": {
                "mutable-route": {"model": "qwen3-coder", "harness": "qwen", "endpoint": "ep"},
            },
        }
    )
    policy_path = sandbox.root / "local-only.json"
    policy_path.write_text(
        json.dumps({"schemaVersion": 1, "locality": "local-only", "routes": ["mutable-route"]}),
        encoding="utf-8",
    )
    dispatch_id = str(uuid.uuid4())
    env = sandbox.environment(
        PITWALL_AGENTS_DISPATCH_ID=dispatch_id,
        PITWALL_AGENTS_ASK_SUPPORT="1",
        ROUTE_API_KEY="sk-test",
        FAKE_RESUME_MODE="ask",
    )
    paused = subprocess.run(
        [
            str(PITWALL),
            "agents",
            "dispatch",
            "route",
            "mutable-route",
            str(prompt),
            "--routing-policy",
            str(policy_path),
        ],
        capture_output=True,
        env=env,
        check=False,
    )
    assert paused.returncode == 75, paused.stderr.decode(errors="replace")
    run_dir = sandbox.state / "pitwall" / "agents" / "runs" / dispatch_id
    Mailbox(run_dir, dispatch_id).write_answer("0001", choice="a", answered_by="operator")
    sandbox.write_routes(
        {
            "schemaVersion": 1,
            "defaults": {"harness": "opencode", "endpointHarness": "qwen"},
            "endpoints": {
                "ep": {"baseUrl": "https://api.example.com/v1", "apiKeyEnv": "ROUTE_API_KEY"},
            },
            "models": {
                "mutable-route": {"model": "qwen3-coder", "harness": "qwen", "endpoint": "ep"},
            },
        }
    )
    refused = subprocess.run(
        [str(PITWALL), "agents", "runs", "resume", dispatch_id],
        capture_output=True,
        env={**env, "FAKE_RESUME_MODE": "done"},
        check=False,
    )
    assert refused.returncode == 78, refused.stderr.decode(errors="replace")
    stderr_text = refused.stderr.decode(errors="replace")
    marker = "policy refused ("
    start = stderr_text.rfind(marker)
    assert start != -1, stderr_text
    stderr_code = stderr_text[start + len(marker) :].split(")", 1)[0]
    result = json.loads((run_dir / "result.json").read_text(encoding="utf-8"))
    evidence = str(result["failure"]["evidence"])
    assert evidence.startswith(f"{stderr_code}:")
    trace = _decision_or_fail(run_dir)["trace"]
    assert trace["requested"] == "mutable-route"
    assert trace["chosen"] is None
    assert trace["abstained"]["code"] == stderr_code
    assert stderr_code == "policy.locality"


def test_redaction_of_account_named_routes_in_decision_candidates_scope_state_and_rests(
    sandbox: ShimSandbox,
) -> None:
    account_route = "acct-corp-42"
    secret_email = "bob@corp.example"
    sandbox.install_harness("qwen")
    prompt = sandbox.prompt("account route redaction\n")
    sandbox.write_routes(
        {
            "schemaVersion": 1,
            "defaults": {"harness": "opencode", "endpointHarness": "qwen"},
            "endpoints": {
                "hosted-ep": {
                    "baseUrl": SECRET_URL,
                    "apiKeyEnv": "ROUTE_HOSTED_KEY",
                },
                "local-ep": {
                    "baseUrl": "http://127.0.0.1:8000/v1",
                    "apiKeyEnv": "ROUTE_LOCAL_KEY",
                },
            },
            "models": {
                account_route: {
                    "model": "qwen3-coder",
                    "harness": "qwen",
                    "endpoint": "local-ep",
                    "account": account_route,
                },
                "hosted-a": {
                    "model": "qwen3-coder",
                    "harness": "qwen",
                    "endpoint": "hosted-ep",
                    "account": "acct-private",
                },
            },
        }
    )
    env = _env(
        sandbox,
        PITWALL_AGENTS_WORKFLOW_ID="wf-acct-redact",
        PITWALL_AGENTS_TASK_ID="t-1",
    )

    # Record a rest on an unrelated endpoint with route == account_route so snapshot.rests[*].route has it.
    subj = _subject(env, sandbox, "resting-ep")
    now = datetime.now(UTC)
    rests.record_failure(
        env,
        subj,
        Failure("rate", now + timedelta(minutes=20), f"limited {account_route} {secret_email}"),
        now=now,
        dispatch_id=str(uuid.uuid4()),
        harness="qwen",
        route=account_route,
    )

    pol_path = sandbox.root / "acct-policy.json"
    pol_path.write_text(
        json.dumps(
            {
                "schemaVersion": 1,
                "maxAttempts": 3,
                "routes": [account_route, secret_email, SECRET_URL],
            }
        ),
        encoding="utf-8",
    )
    # Dispatch 1 succeeds on account_route so scopeState gets a reservation with route=account_route.
    ok_run = sandbox.run_route(
        [account_route, str(prompt), f"--routing-policy={pol_path}"],
        env=env,
    )
    assert ok_run.returncode == 0, ok_run.stderr.decode(errors="replace")
    (first_dir,) = sandbox.run_directories()
    doc1, err1 = dispatch.read_decision(first_dir)
    assert err1 is None and doc1 is not None
    assert doc1["trace"]["candidates"][0]["route"] == "[REDACTED_ACCOUNT]"
    assert doc1["trace"]["chosen"]["route"] == "[REDACTED_ACCOUNT]"
    assert doc1["snapshot"]["rests"][subj]["route"] == "[REDACTED_ACCOUNT]"

    # Dispatch 2 runs hosted-a (non-account route name) -> refused, scopeState has first reservation.
    refused = sandbox.run_route(
        ["hosted-a", str(prompt), f"--routing-policy={pol_path}"],
        env=env,
    )
    assert refused.returncode == EX_CONFIG
    second_dir = next(p for p in sandbox.run_directories() if p != first_dir)
    doc2, err2 = dispatch.read_decision(second_dir)
    assert err2 is None and doc2 is not None
    assert doc2["trace"]["candidates"][0]["route"] == "hosted-a"
    assert doc2["trace"]["abstained"]["code"] == "policy.route_not_allowed"
    assert doc2["scopeState"]["reservations"][0]["route"] == "[REDACTED_ACCOUNT]"

    for surface_name, blob in (
        ("trace", json.dumps(doc2["trace"])),
        ("scopeState", json.dumps(doc2["scopeState"])),
        ("snapshot.rests", json.dumps(doc2["snapshot"]["rests"])),
    ):
        for forbidden in (account_route, secret_email, SECRET_URL, SECRET_KEY):
            assert forbidden not in blob, f"{forbidden!r} leaked into {surface_name}"


def test_resumed_refusal_decision_record_includes_prior_consumption_without_double_counting(
    sandbox: ShimSandbox,
) -> None:
    target = sandbox.bin / "qwen"
    target.write_text(
        (
            "#!{py}\n"
            "import json, os, sys\n"
            "sys.path.insert(0, {runtime!r})\n"
            "if os.environ.get('FAKE_RESUME_MODE', 'ask') == 'ask':\n"
            "    from pitwall.agents.mailbox import Mailbox\n"
            "    from pitwall.agents.run_store import state_root\n"
            "    env = dict(os.environ)\n"
            "    did = env.get('PITWALL_AGENTS_CHANNEL_DISPATCH_ID') or env['PITWALL_AGENTS_DISPATCH_ID']\n"
            "    Mailbox(state_root(env) / 'runs' / did, did).write_ask(\n"
            "        blocked_on='choice',\n"
            "        question='Continue?',\n"
            "        options=[{{'id': 'a', 'text': 'Yes'}}, {{'id': 'b', 'text': 'No'}}],\n"
            "        default='a',\n"
            "        deadline_s=600,\n"
            "    )\n"
            "    sys.stdout.write(os.environ.get('FAKE_PAUSE_STDOUT', ''))\n"
            "    sys.exit(75)\n"
            "sys.exit(0)\n"
        ).format(py=sys.executable, runtime=str(Path(__file__).resolve().parents[2] / "src")),
        encoding="utf-8",
    )
    target.chmod(0o755)
    prompt = sandbox.prompt("resume decision budget exhaustion\n")
    policy_path = sandbox.root / "budget-resume-decision.json"
    policy_path.write_text(
        json.dumps(
            {
                "schemaVersion": 1,
                "maxAttempts": 1,
                "maxConcurrency": 1,
                "tokens": {"limit": 1000, "mode": "advisory"},
                "spendUsd": {"limit": 1.0, "mode": "advisory"},
            }
        ),
        encoding="utf-8",
    )
    did = str(uuid.uuid4())
    env = sandbox.environment(
        PITWALL_AGENTS_DISPATCH_ID=did,
        PITWALL_AGENTS_ASK_SUPPORT="1",
        FAKE_RESUME_MODE="ask",
        FAKE_PAUSE_STDOUT=json.dumps(
            [
                {
                    "type": "result",
                    "result": "asking",
                    "usage": {"input_tokens": 1200, "output_tokens": 800},
                    "total_cost_usd": 2.50,
                }
            ]
        ),
    )
    paused = subprocess.run(
        [
            str(PITWALL),
            "agents",
            "dispatch",
            "qwen",
            str(prompt),
            "--routing-policy",
            str(policy_path),
        ],
        capture_output=True,
        env=env,
        check=False,
    )
    assert paused.returncode == 75, paused.stderr.decode(errors="replace")
    run_dir = sandbox.state / "pitwall" / "agents" / "runs" / did
    Mailbox(run_dir, did).write_answer("0001", choice="a", answered_by="operator")

    refused = subprocess.run(
        [str(PITWALL), "agents", "runs", "resume", did],
        capture_output=True,
        env={**env, "FAKE_RESUME_MODE": "done"},
        check=False,
    )
    assert refused.returncode == 78, refused.stderr.decode(errors="replace")

    decision_doc = _decision_or_fail(run_dir)
    trace = decision_doc["trace"]
    assert trace["policy"]["remaining"]["tokens"] == 0
    assert trace["policy"]["remaining"]["spendUsd"] == 0.0
    # Attempt 1 is the attempt being resumed, so maxAttempts=1 is not double-counted.
    assert trace["policy"]["remaining"]["attempts"] == 1
    assert len(trace["candidates"]) == 1
    assert trace["candidates"][0]["eligible"] is False
    assert trace["candidates"][0]["skipReasons"] == ["policy.tokens_exhausted"]
    assert trace["chosen"] is None
    assert trace["abstained"]["code"] == "policy.tokens_exhausted"

    reg = load_registry()
    cfg = profiles.load_profiles(env, registry=reg)
    verify_decision_parity(decision_doc, env=env, config=cfg, home=sandbox.home)


def test_group_decision_and_policy_skip_redact_account_named_routes(
    sandbox: ShimSandbox,
) -> None:
    """Account-named group members stay out of the group decision file and skip stderr.

    A settled attempt on ``acct-corp-42`` exhausts ``maxAttempts: 1`` for the shared
    workflow scope. The next group dispatch must still refuse both members (exit 78)
    and must not record or print that account identifier.
    """
    account_route = "acct-corp-42"
    other_route = "local-ok"
    group_name = "g"
    marker_account = sandbox.root / "account.marker"
    marker_other = sandbox.root / "other.marker"
    sandbox.install_harness("qwen")
    prompt = sandbox.prompt("group account route redaction\n")
    sandbox.write_routes(
        {
            "schemaVersion": 1,
            "defaults": {"harness": "opencode", "endpointHarness": "qwen"},
            "endpoints": {
                "ep-a": {"baseUrl": "http://127.0.0.1:8001/v1", "apiKeyEnv": "ROUTE_LOCAL_KEY"},
                "ep-b": {"baseUrl": "http://127.0.0.1:8002/v1", "apiKeyEnv": "ROUTE_LOCAL_KEY"},
            },
            "models": {
                account_route: {
                    "model": "qwen3-coder",
                    "harness": "qwen",
                    "endpoint": "ep-a",
                    "account": account_route,
                    "env": {"FAKE_PID_FILE": str(marker_account)},
                },
                other_route: {
                    "model": "qwen3-coder",
                    "harness": "qwen",
                    "endpoint": "ep-b",
                    "env": {"FAKE_PID_FILE": str(marker_other)},
                },
            },
            "groups": {group_name: {"members": [account_route, other_route]}},
        }
    )
    policy_path = sandbox.root / "attempts.json"
    policy_path.write_text(
        json.dumps({"schemaVersion": 1, "maxAttempts": 1}),
        encoding="utf-8",
    )
    group_id = str(uuid.uuid4())
    env = _env(
        sandbox,
        PITWALL_AGENTS_DISPATCH_ID=group_id,
        PITWALL_AGENTS_WORKFLOW_ID="wf-group-redact",
        PITWALL_AGENTS_TASK_ID="t-group-redact",
    )
    scope_id = policy.scope_key(workflow_id="wf-group-redact", task_id="t-group-redact")
    scope = policy.PolicyScope(env, scope_id).open(policy.load_policy(policy_path))
    held = scope.reserve(
        policy.RouteFacts(
            harness="qwen",
            route=account_route,
            model="qwen3-coder",
            local=True,
        ),
        dispatch_id=str(uuid.uuid4()),
        attempt=1,
        pid=999_999_999,
    )
    assert isinstance(held, policy.Reservation)
    scope.settle(held.id, usage=None)

    completed = sandbox.run_route(
        [group_name, str(prompt), f"--routing-policy={policy_path}"],
        env=env,
    )

    assert completed.returncode == EX_CONFIG
    assert not marker_account.exists()
    assert not marker_other.exists()
    assert sandbox.run_directories() == []
    stderr_text = completed.stderr.decode("utf-8")
    decision_path = state_root(env) / "groups" / f"{group_id}.decision.json"
    decision_text = decision_path.read_text(encoding="utf-8")
    decision_doc = json.loads(decision_text)
    assert account_route not in stderr_text
    assert account_route not in decision_text
    assert (
        "route-shim: group g: skip [REDACTED_ACCOUNT] "
        "(policy refused (policy.attempts_exhausted): attempt budget exhausted (1 >= 1))"
    ) in stderr_text
    assert (
        "route-shim: group g: skip local-ok "
        "(policy refused (policy.attempts_exhausted): attempt budget exhausted (1 >= 1))"
    ) in stderr_text
    assert decision_doc["group"] == group_name
    assert [member["route"] for member in decision_doc["members"]] == [
        "[REDACTED_ACCOUNT]",
        other_route,
    ]
    assert [member["skipReasons"] for member in decision_doc["members"]] == [
        ["policy.attempts_exhausted"],
        ["policy.attempts_exhausted"],
    ]
    assert decision_doc["scopeState"]["reservations"][0]["route"] == "[REDACTED_ACCOUNT]"
    assert decision_doc["chosen"] is None
    assert decision_doc["abstained"]["code"] == "policy.attempts_exhausted"
    assert [candidate["route"] for candidate in decision_doc["trace"]["candidates"]] == [
        "[REDACTED_ACCOUNT]",
        other_route,
    ]
