"""Integration and contract tests for R18 task policy enforcement at the dispatch gate."""

from __future__ import annotations

import contextlib
import io
import json
import subprocess
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest import mock

import jsonschema
import pytest

from pitwall.agents import dispatch, policy
from pitwall.agents.mailbox import Mailbox
from pitwall.agents.policy import POLICY_ENV_VAR, PolicyScope, load_policy, parse_policy, scope_key
from pitwall.agents.resources import read_resource_json
from pitwall.agents.result import validate_result
from tests.agents.shim_test_support import PITWALL, ShimSandbox
from tests.agents.test_runs_resume import _FAKE_HARNESS as RESUME_FAKE_HARNESS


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


def _single_run(sandbox: ShimSandbox) -> Path:
    runs = sandbox.run_directories()
    assert len(runs) == 1, runs
    return runs[0]


def _read_result(run_dir: Path) -> dict[str, Any]:
    return json.loads((run_dir / "result.json").read_text(encoding="utf-8"))


def _validate_schema(doc: dict[str, Any]) -> None:
    validate_result(doc)
    jsonschema.Draft202012Validator(
        read_resource_json("schemas/dispatch-result.schema.json")
    ).validate(doc)


def _normalize_result(doc: dict[str, Any], run_dir: Path) -> dict[str, Any]:
    normalized = dict(doc)
    for transient in ("dispatchId", "createdAt", "startedAt", "finishedAt", "wallMs"):
        normalized.pop(transient, None)
    normalized["artifacts"] = {
        key: value.replace(str(run_dir), "<RUN>") for key, value in doc["artifacts"].items()
    }
    return normalized


class _CaptureStdout(io.TextIOWrapper):
    def __init__(self) -> None:
        self._raw = io.BytesIO()
        super().__init__(self._raw, encoding="utf-8")

    def captured_bytes(self) -> bytes:
        self.flush()
        return self._raw.getvalue()


def test_no_policy_is_byte_identical_to_control(sandbox: ShimSandbox) -> None:
    sandbox.install_harness("codex")
    prompt = sandbox.prompt("hello world\n")

    env_a = sandbox.environment(PITWALL_AGENTS_UNRESTRICTED="1")
    out_a = sandbox.run("codex", [str(prompt)], env=env_a)
    assert out_a.returncode == 0, out_a.stderr

    run_a = _single_run(sandbox)
    result_a = _read_result(run_a)
    assert not (sandbox.state / "pitwall" / "agents" / "policy").exists()

    env_b = sandbox.environment(PITWALL_AGENTS_UNRESTRICTED="1")
    out_b = sandbox.run("codex", [str(prompt)], env=env_b)
    assert out_b.returncode == 0, out_b.stderr

    runs = sorted(sandbox.run_directories(), key=lambda p: p.stat().st_mtime_ns)
    assert len(runs) == 2
    run_b = next(p for p in runs if p != run_a)
    result_b = _read_result(run_b)

    assert out_a.stdout == out_b.stdout
    assert _normalize_result(result_a, run_a) == _normalize_result(result_b, run_b)
    assert not (sandbox.state / "pitwall" / "agents" / "policy").exists()


def test_routing_policy_flag_stripped_and_malformed_refused_before_run(
    sandbox: ShimSandbox,
) -> None:
    sandbox.install_harness("codex")
    prompt = sandbox.prompt("check strip\n")
    marker = sandbox.root / "ran.marker"

    bad_cases = [
        (["--routing-policy"], "requires a value"),
        ([f"--routing-policy={sandbox.root / 'missing.json'}"], "cannot load policy"),
        (
            [
                "--routing-policy",
                str((sandbox.root / "bad.json").__str__()),
            ],
            "unknown policy keys",
        ),
    ]
    _write_policy(sandbox.root / "bad.json", {"schemaVersion": 1, "bogusKey": True})

    for flags, expected_msg in bad_cases:
        env = sandbox.environment(PITWALL_AGENTS_UNRESTRICTED="1", FAKE_PID_FILE=str(marker))
        completed = sandbox.run("codex", [str(prompt), *flags], env=env)
        assert completed.returncode == 64
        assert completed.stdout == b"SHIM-DONE exit=64\n"
        assert expected_msg.encode() in completed.stderr
        assert not marker.exists()
        assert sandbox.run_directories() == []

    good_policy = _write_policy(sandbox.root / "good.json", {"schemaVersion": 1})
    completed = sandbox.run(
        "codex",
        [str(prompt), "--routing-policy", str(good_policy)],
        env=sandbox.environment(PITWALL_AGENTS_UNRESTRICTED="1"),
    )
    assert completed.returncode == 0, completed.stderr
    assert "--routing-policy" not in sandbox.captured_args()
    assert str(good_policy) not in sandbox.captured_args()


def test_provider_not_allowed_refused_before_launch(sandbox: ShimSandbox) -> None:
    sandbox.install_harness("codex")
    prompt = sandbox.prompt("provider gate\n")
    marker = sandbox.root / "ran.marker"
    policy_path = _write_policy(
        sandbox.root / "policy.json",
        {"schemaVersion": 1, "providers": ["opencode"]},
    )

    completed = sandbox.run(
        "codex",
        [str(prompt), "--routing-policy", str(policy_path)],
        env=sandbox.environment(PITWALL_AGENTS_UNRESTRICTED="1", FAKE_PID_FILE=str(marker)),
    )

    assert completed.returncode == 78
    assert completed.stdout == b"SHIM-DONE exit=78\n"
    assert not marker.exists()
    stderr_text = completed.stderr.decode("utf-8")
    assert "codex-shim: policy refused (policy.provider_not_allowed):" in stderr_text

    run_dir = _single_run(sandbox)
    result = _read_result(run_dir)
    _validate_schema(result)
    assert result["status"] == "preflight_failed"
    assert result["exitCode"] == 78
    assert result["failure"]["kind"] == "restricted"
    assert result["failure"]["failoverSafe"] is False
    assert "policy.provider_not_allowed" in result["failure"]["evidence"]


def test_hosted_route_under_local_only_refused_with_redacted_message(
    sandbox: ShimSandbox,
) -> None:
    sandbox.install_harness("qwen")
    prompt = sandbox.prompt("locality gate\n")
    marker = sandbox.root / "ran.marker"
    secret_host = "secret-gpu.internal.example:8443"
    secret_url = f"https://{secret_host}/v1"

    sandbox.write_routes(
        {
            "schemaVersion": 1,
            "defaults": {"harness": "opencode", "endpointHarness": "qwen"},
            "endpoints": {
                "hosted": {"baseUrl": secret_url, "apiKeyEnv": "ROUTE_API_KEY"},
                "local": {"baseUrl": "http://127.0.0.1:8000/v1", "apiKeyEnv": "ROUTE_API_KEY"},
            },
            "models": {
                "hosted-qwen": {"model": "qwen3-coder", "endpoint": "hosted"},
                "local-qwen": {"model": "qwen3-coder", "endpoint": "local"},
            },
        }
    )
    policy_path = _write_policy(
        sandbox.root / "local-only.json",
        {"schemaVersion": 1, "locality": "local-only"},
    )

    env = sandbox.environment(
        PITWALL_AGENTS_UNRESTRICTED="1",
        ROUTE_API_KEY="sk-route-secret-999",
        FAKE_PID_FILE=str(marker),
    )
    refused = sandbox.run_route(
        ["hosted-qwen", str(prompt), "--routing-policy", str(policy_path)],
        env=env,
    )
    assert refused.returncode == 78
    assert not marker.exists()
    stderr_text = refused.stderr.decode("utf-8")
    refusal_lines = [
        line for line in stderr_text.splitlines() if "policy refused (policy.locality):" in line
    ]
    assert len(refusal_lines) == 1
    refusal_line = refusal_lines[0]
    assert refusal_line.startswith("qwen-shim: policy refused (policy.locality):")
    for forbidden in (
        secret_host,
        "secret-gpu.internal.example",
        "sk-route-secret-999",
        "https://",
    ):
        assert forbidden not in refusal_line

    run_dir = _single_run(sandbox)
    result = _read_result(run_dir)
    _validate_schema(result)
    assert result["status"] == "preflight_failed"
    assert "policy.locality" in result["failure"]["evidence"]
    policy_dir = sandbox.state / "pitwall" / "agents" / "policy"
    for policy_file in policy_dir.glob("*.json"):
        raw = policy_file.read_text(encoding="utf-8")
        assert secret_host not in raw
        assert "sk-route-secret-999" not in raw

    # Positive control: local route succeeds under the same local-only policy.
    ok_stdout = json.dumps(
        [{"type": "result", "result": "ok", "usage": {"input_tokens": 5, "output_tokens": 3}}]
    )
    allowed = sandbox.run_route(
        ["local-qwen", str(prompt), "--routing-policy", str(policy_path)],
        env=sandbox.environment(
            PITWALL_AGENTS_UNRESTRICTED="1",
            ROUTE_API_KEY="sk-route-secret-999",
            FAKE_PID_FILE=str(marker),
            FAKE_STDOUT=ok_stdout,
        ),
    )
    assert allowed.returncode == 0, allowed.stderr
    assert marker.exists()


def test_explicit_route_selection_under_disallowed_provider_refused(
    sandbox: ShimSandbox,
) -> None:
    sandbox.install_harness("qwen")
    prompt = sandbox.prompt("explicit route\n")
    marker = sandbox.root / "ran.marker"

    sandbox.write_routes(
        {
            "schemaVersion": 1,
            "defaults": {"harness": "opencode", "endpointHarness": "qwen"},
            "endpoints": {
                "local": {"baseUrl": "http://127.0.0.1:8000/v1", "apiKeyEnv": "ROUTE_API_KEY"},
            },
            "models": {
                "explicit-qwen": {"model": "qwen3-coder", "harness": "qwen", "endpoint": "local"},
            },
        }
    )
    policy_path = _write_policy(
        sandbox.root / "policy.json",
        {"schemaVersion": 1, "providers": ["opencode"]},
    )

    completed = sandbox.run_route(
        ["explicit-qwen@qwen", str(prompt), "--routing-policy", str(policy_path)],
        env=sandbox.environment(
            PITWALL_AGENTS_UNRESTRICTED="1",
            ROUTE_API_KEY="sk-test",
            FAKE_PID_FILE=str(marker),
        ),
    )
    assert completed.returncode == 78
    assert not marker.exists()
    assert b"policy refused (policy.provider_not_allowed)" in completed.stderr


def test_max_attempts_and_child_inheritance(sandbox: ShimSandbox) -> None:
    sandbox.install_harness("codex")
    prompt = sandbox.prompt("attempt budget\n")
    marker = sandbox.root / "attempt2.marker"
    policy_path = _write_policy(
        sandbox.root / "attempts1.json",
        {"schemaVersion": 1, "maxAttempts": 1},
    )

    shared_task_env = {
        "PITWALL_AGENTS_UNRESTRICTED": "1",
        "PITWALL_AGENTS_WORKFLOW_ID": "wf-attempts",
        "PITWALL_AGENTS_TASK_ID": "task-1",
    }
    first = sandbox.run(
        "codex",
        [str(prompt), "--routing-policy", str(policy_path)],
        env=sandbox.environment(**shared_task_env),
    )
    assert first.returncode == 0, first.stderr

    second = sandbox.run(
        "codex",
        [str(prompt), "--routing-policy", str(policy_path)],
        env=sandbox.environment(**shared_task_env, FAKE_PID_FILE=str(marker)),
    )
    assert second.returncode == 78
    assert not marker.exists()
    assert b"policy refused (policy.attempts_exhausted)" in second.stderr

    # Child inheritance: parent launches a nested dispatch without --routing-policy;
    # parent already took the 1 allowance, so the child must be refused.
    nested_policy = _write_policy(
        sandbox.root / "child-attempts1.json",
        {"schemaVersion": 1, "maxAttempts": 1},
    )
    parent_env = sandbox.environment(
        PITWALL_AGENTS_UNRESTRICTED="1",
        FAKE_NESTED_DISPATCH=str(PITWALL),
        FAKE_NESTED_PYTHON="/bin/sh",
    )
    nested_run = sandbox.run(
        "codex",
        [str(prompt), "--routing-policy", str(nested_policy)],
        env=parent_env,
    )
    assert nested_run.returncode == 78
    assert b"policy refused (policy.attempts_exhausted)" in nested_run.stderr

    # With maxAttempts=2, parent + 1 child succeed, and a 3rd dispatch in same scope is refused.
    two_policy = _write_policy(
        sandbox.root / "child-attempts2.json",
        {"schemaVersion": 1, "maxAttempts": 2},
    )
    parent_dispatch_id = str(uuid.uuid4())
    parent_two = sandbox.run(
        "codex",
        [str(prompt), "--routing-policy", str(two_policy)],
        env=sandbox.environment(
            PITWALL_AGENTS_UNRESTRICTED="1",
            PITWALL_AGENTS_DISPATCH_ID=parent_dispatch_id,
            FAKE_NESTED_DISPATCH=str(PITWALL),
            FAKE_NESTED_PYTHON="/bin/sh",
        ),
    )
    assert parent_two.returncode == 0, parent_two.stderr
    inherited_key = scope_key(dispatch_id=parent_dispatch_id)
    third = sandbox.run(
        "codex",
        [str(prompt)],
        env=sandbox.environment(
            PITWALL_AGENTS_UNRESTRICTED="1",
            **{POLICY_ENV_VAR: inherited_key},
        ),
    )
    assert third.returncode == 78
    assert b"policy refused (policy.attempts_exhausted)" in third.stderr


def test_resume_reuses_scope_repeated_resume_keeps_counts_and_refuses_bad_identity(
    sandbox: ShimSandbox,
) -> None:
    target = sandbox.bin / "codex"
    target.write_text(
        RESUME_FAKE_HARNESS.format(runtime=str(Path(__file__).resolve().parents[2] / "src")),
        encoding="utf-8",
    )
    target.chmod(0o755)
    prompt = sandbox.prompt("resume policy\n")
    policy_path = _write_policy(
        sandbox.root / "resume-policy.json",
        {"schemaVersion": 1, "maxAttempts": 2, "providers": ["codex"]},
    )

    dispatch_id = str(uuid.uuid4())
    env_base = sandbox.environment(
        PITWALL_AGENTS_DISPATCH_ID=dispatch_id,
        PITWALL_AGENTS_ASK_SUPPORT="1",
        PITWALL_AGENTS_WORKFLOW_ID="wf-resume",
        PITWALL_AGENTS_TASK_ID="t-resume",
    )

    paused1 = subprocess.run(
        [
            str(PITWALL),
            "agents",
            "dispatch",
            "codex",
            str(prompt),
            "--routing-policy",
            str(policy_path),
        ],
        capture_output=True,
        env={**env_base, "FAKE_RESUME_MODE": "ask"},
        check=False,
    )
    assert paused1.returncode == 75, paused1.stderr

    key = scope_key(workflow_id="wf-resume", task_id="t-resume")
    scope = PolicyScope(env_base, key).open(load_policy(policy_path))
    snap1 = scope.snapshot()
    assert snap1["totals"]["attempts"] == 1
    assert snap1["totals"]["reserved"] == 1
    assert snap1["reservations"][0]["state"] == "reserved"
    created_at_1 = snap1["createdAt"]

    run_dir = sandbox.state / "pitwall" / "agents" / "runs" / dispatch_id
    Mailbox(run_dir, dispatch_id).write_answer("0001", choice="a", answered_by="operator")

    # First resume pauses again -> reservation still reserved, counts and createdAt preserved.
    paused2 = subprocess.run(
        [str(PITWALL), "agents", "runs", "resume", dispatch_id],
        capture_output=True,
        env={**env_base, "FAKE_RESUME_MODE": "ask"},
        check=False,
    )
    assert paused2.returncode == 75, paused2.stderr
    snap2 = scope.snapshot()
    assert snap2["totals"]["attempts"] == 1
    assert snap2["totals"]["reserved"] == 1
    assert snap2["createdAt"] == created_at_1

    Mailbox(run_dir, dispatch_id).write_answer("0002", choice="b", answered_by="operator")
    resumed_done = subprocess.run(
        [str(PITWALL), "agents", "runs", "resume", dispatch_id],
        capture_output=True,
        env={**env_base, "FAKE_RESUME_MODE": "done"},
        check=False,
    )
    assert resumed_done.returncode == 0, resumed_done.stderr
    snap3 = scope.snapshot()
    assert snap3["totals"]["attempts"] == 1
    assert snap3["totals"]["settled"] == 1
    assert snap3["totals"]["reserved"] == 0
    assert snap3["createdAt"] == created_at_1

    # Policy identity violation on resume: reservation record has disallowed provider/route.
    bad_dispatch_id = str(uuid.uuid4())
    bad_env = sandbox.environment(
        PITWALL_AGENTS_DISPATCH_ID=bad_dispatch_id,
        PITWALL_AGENTS_ASK_SUPPORT="1",
        PITWALL_AGENTS_WORKFLOW_ID="wf-resume-bad",
        PITWALL_AGENTS_TASK_ID="t-bad",
    )
    paused_bad = subprocess.run(
        [
            str(PITWALL),
            "agents",
            "dispatch",
            "codex",
            str(prompt),
            "--routing-policy",
            str(policy_path),
        ],
        capture_output=True,
        env={**bad_env, "FAKE_RESUME_MODE": "ask"},
        check=False,
    )
    assert paused_bad.returncode == 75, paused_bad.stderr
    bad_run_dir = sandbox.state / "pitwall" / "agents" / "runs" / bad_dispatch_id
    Mailbox(bad_run_dir, bad_dispatch_id).write_answer("0001", choice="a", answered_by="operator")

    # Mutate reservation record's harness to a disallowed provider ("claude") while keeping policy intact.
    bad_key = scope_key(workflow_id="wf-resume-bad", task_id="t-bad")
    bad_scope = PolicyScope(bad_env, bad_key).open(load_policy(policy_path))
    scope_state = json.loads(bad_scope.path.read_text(encoding="utf-8"))
    scope_state["reservations"][0]["harness"] = "claude"
    bad_scope.path.write_text(json.dumps(scope_state), encoding="utf-8")

    refused_resume = subprocess.run(
        [str(PITWALL), "agents", "runs", "resume", bad_dispatch_id],
        capture_output=True,
        env={**bad_env, "FAKE_RESUME_MODE": "done"},
        check=False,
    )
    assert refused_resume.returncode == 78
    assert b"policy refused (policy.provider_not_allowed)" in refused_resume.stderr


def test_resume_succeeds_under_max_attempts_one_and_settles(sandbox: ShimSandbox) -> None:
    target = sandbox.bin / "codex"
    target.write_text(
        RESUME_FAKE_HARNESS.format(runtime=str(Path(__file__).resolve().parents[2] / "src")),
        encoding="utf-8",
    )
    target.chmod(0o755)
    prompt = sandbox.prompt("resume maxAttempts 1\n")
    policy_path = _write_policy(
        sandbox.root / "resume-one.json",
        {"schemaVersion": 1, "maxAttempts": 1, "maxConcurrency": 1, "providers": ["codex"]},
    )

    dispatch_id = str(uuid.uuid4())
    env_base = sandbox.environment(
        PITWALL_AGENTS_DISPATCH_ID=dispatch_id,
        PITWALL_AGENTS_ASK_SUPPORT="1",
        PITWALL_AGENTS_WORKFLOW_ID="wf-resume-one",
        PITWALL_AGENTS_TASK_ID="t-resume-one",
    )

    paused = subprocess.run(
        [
            str(PITWALL),
            "agents",
            "dispatch",
            "codex",
            str(prompt),
            "--routing-policy",
            str(policy_path),
        ],
        capture_output=True,
        env={**env_base, "FAKE_RESUME_MODE": "ask"},
        check=False,
    )
    assert paused.returncode == 75, paused.stderr

    key = scope_key(workflow_id="wf-resume-one", task_id="t-resume-one")
    scope = PolicyScope(env_base, key).open(load_policy(policy_path))
    snap_paused = scope.snapshot()
    assert snap_paused["totals"]["attempts"] == 1
    assert snap_paused["totals"]["reserved"] == 1

    run_dir = sandbox.state / "pitwall" / "agents" / "runs" / dispatch_id
    Mailbox(run_dir, dispatch_id).write_answer("0001", choice="a", answered_by="operator")

    resumed = subprocess.run(
        [str(PITWALL), "agents", "runs", "resume", dispatch_id],
        capture_output=True,
        env={**env_base, "FAKE_RESUME_MODE": "done"},
        check=False,
    )
    assert resumed.returncode == 0, resumed.stderr

    snap_done = scope.snapshot()
    assert snap_done["totals"]["attempts"] == 1
    assert snap_done["totals"]["settled"] == 1
    assert snap_done["totals"]["reserved"] == 0

    # A new dispatch in the same scope is still refused once settled.
    second = sandbox.run(
        "codex",
        [str(prompt), "--routing-policy", str(policy_path)],
        env=sandbox.environment(
            PITWALL_AGENTS_WORKFLOW_ID="wf-resume-one",
            PITWALL_AGENTS_TASK_ID="t-resume-one",
        ),
    )
    assert second.returncode == 78
    assert b"policy refused (policy.attempts_exhausted)" in second.stderr


def test_resume_checks_route_locality_from_reservation_record(sandbox: ShimSandbox) -> None:
    target = sandbox.bin / "qwen"
    target.write_text(
        RESUME_FAKE_HARNESS.format(runtime=str(Path(__file__).resolve().parents[2] / "src")),
        encoding="utf-8",
    )
    target.chmod(0o755)
    prompt = sandbox.prompt("resume route locality\n")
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
    policy_path = _write_policy(
        sandbox.root / "local-only.json",
        {"schemaVersion": 1, "locality": "local-only", "routes": ["mutable-route"]},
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
    assert paused.returncode == 75, paused.stderr

    run_dir = sandbox.state / "pitwall" / "agents" / "runs" / dispatch_id
    Mailbox(run_dir, dispatch_id).write_answer("0001", choice="a", answered_by="operator")

    # Route becomes hosted while paused: resume reads route name from reservation and refuses.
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
    assert refused.returncode == 78
    assert b"policy refused (policy.locality)" in refused.stderr


@pytest.mark.parametrize(
    ("policy_doc", "expected_code"),
    [
        ({"schemaVersion": 1, "maxAttempts": 1}, "policy.attempts_exhausted"),
        ({"schemaVersion": 1, "maxAttempts": 5, "maxConcurrency": 1}, "policy.concurrency"),
    ],
)
def test_concurrent_dispatches_allow_exactly_one(
    sandbox: ShimSandbox, policy_doc: dict[str, Any], expected_code: str
) -> None:
    sandbox.install_harness("codex")
    prompt = sandbox.prompt("concurrent\n")
    policy_path = _write_policy(sandbox.root / "concurrent.json", policy_doc)
    PolicyScope(
        sandbox.environment(),
        scope_key(workflow_id="wf-conc", task_id="task-conc"),
    ).open(parse_policy(policy_doc))

    procs: list[subprocess.Popen[bytes]] = []
    markers = [sandbox.root / "marker-0.pid", sandbox.root / "marker-1.pid"]
    for idx in range(2):
        env = sandbox.environment(
            PITWALL_AGENTS_UNRESTRICTED="1",
            PITWALL_AGENTS_WORKFLOW_ID="wf-conc",
            PITWALL_AGENTS_TASK_ID="task-conc",
            FAKE_PID_FILE=str(markers[idx]),
            FAKE_SLEEP_SECS="0.8",
        )
        proc = sandbox.popen(
            [
                str(PITWALL),
                "agents",
                "dispatch",
                "codex",
                str(prompt),
                "--routing-policy",
                str(policy_path),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )
        procs.append(proc)

    results = [proc.communicate(timeout=30) for proc in procs]
    codes = [proc.returncode for proc in procs]
    stderrs = [stderr.decode("utf-8", errors="replace") for _out, stderr in results]

    assert sorted(codes) == [0, 78], list(zip(codes, stderrs, strict=True))
    assert sum(marker.exists() for marker in markers) == 1
    refused_stderr = stderrs[codes.index(78)]
    assert f"policy refused ({expected_code})" in refused_stderr


def test_advisory_spend_known_exhaustion_and_unknown_null_blocking(
    sandbox: ShimSandbox,
) -> None:
    sandbox.install_harness("qwen")
    prompt = sandbox.prompt("spend budget\n")
    marker = sandbox.root / "blocked.marker"

    # Known cost exceeding limit -> next attempt refused with policy.spend_exhausted.
    spend_policy = _write_policy(
        sandbox.root / "spend-known.json",
        {"schemaVersion": 1, "spendUsd": {"limit": 1.0, "mode": "advisory"}},
    )
    known_json = json.dumps(
        [
            {
                "type": "result",
                "result": "ok",
                "usage": {"input_tokens": 100, "output_tokens": 50},
                "total_cost_usd": 1.25,
            }
        ]
    )
    known_env = sandbox.environment(
        PITWALL_AGENTS_UNRESTRICTED="1",
        PITWALL_AGENTS_WORKFLOW_ID="wf-spend",
        PITWALL_AGENTS_TASK_ID="known",
        FAKE_STDOUT=known_json,
    )
    first = sandbox.run("qwen", [str(prompt), "--routing-policy", str(spend_policy)], env=known_env)
    assert first.returncode == 0, first.stderr

    second = sandbox.run(
        "qwen",
        [str(prompt), "--routing-policy", str(spend_policy)],
        env={**known_env, "FAKE_PID_FILE": str(marker)},
    )
    assert second.returncode == 78
    assert not marker.exists()
    assert b"policy refused (policy.spend_exhausted)" in second.stderr

    # Unknown cost -> state stores null (not 0), next attempt refused with policy.consumption_unknown.
    unknown_json = json.dumps(
        [
            {
                "type": "result",
                "result": "ok",
                "usage": {"input_tokens": 100, "output_tokens": 50},
            }
        ]
    )
    unknown_env = sandbox.environment(
        PITWALL_AGENTS_UNRESTRICTED="1",
        PITWALL_AGENTS_WORKFLOW_ID="wf-spend",
        PITWALL_AGENTS_TASK_ID="unknown",
        FAKE_STDOUT=unknown_json,
    )
    u_first = sandbox.run(
        "qwen", [str(prompt), "--routing-policy", str(spend_policy)], env=unknown_env
    )
    assert u_first.returncode == 0, u_first.stderr

    u_scope = PolicyScope(unknown_env, scope_key(workflow_id="wf-spend", task_id="unknown")).open(
        load_policy(spend_policy)
    )
    snap = u_scope.snapshot()
    assert snap["reservations"][0]["state"] == "settled"
    assert snap["reservations"][0]["spendUsd"] is None
    assert snap["reservations"][0]["usageKnown"] is False
    assert snap["totals"]["spendUnknown"] is True

    u_second = sandbox.run(
        "qwen",
        [str(prompt), "--routing-policy", str(spend_policy)],
        env={**unknown_env, "FAKE_PID_FILE": str(marker)},
    )
    assert u_second.returncode == 78
    assert not marker.exists()
    assert b"policy refused (policy.consumption_unknown)" in u_second.stderr


@pytest.mark.parametrize(
    "hard_block",
    [
        {"tokens": {"limit": 1000, "mode": "hard"}},
        {"spendUsd": {"limit": 1.0, "mode": "hard"}},
    ],
)
def test_hard_cap_refused_before_launch(sandbox: ShimSandbox, hard_block: dict[str, Any]) -> None:
    sandbox.install_harness("codex")
    prompt = sandbox.prompt("hard cap\n")
    marker = sandbox.root / "hard.marker"
    policy_path = _write_policy(sandbox.root / "hard.json", {"schemaVersion": 1, **hard_block})

    completed = sandbox.run(
        "codex",
        [str(prompt), "--routing-policy", str(policy_path)],
        env=sandbox.environment(PITWALL_AGENTS_UNRESTRICTED="1", FAKE_PID_FILE=str(marker)),
    )
    assert completed.returncode == 78
    assert not marker.exists()
    assert b"policy refused (policy.unsupported_hard_cap)" in completed.stderr


def test_elapsed_cap_shortens_child_timeout_and_refuses_when_exhausted(
    sandbox: ShimSandbox,
) -> None:
    sandbox.install_harness("codex")
    prompt = sandbox.prompt("elapsed timeout\n")
    policy_path = _write_policy(
        sandbox.root / "elapsed.json",
        {"schemaVersion": 1, "maxElapsedMs": 4000, "maxAttempts": 3},
    )
    env = sandbox.environment(
        PITWALL_AGENTS_UNRESTRICTED="1",
        PITWALL_AGENTS_TIMEOUT_SECS="600",
        PITWALL_AGENTS_WORKFLOW_ID="wf-elapsed",
        PITWALL_AGENTS_TASK_ID="t-elapsed",
    )

    seen_timeouts: list[float | None] = []
    real_run_process = dispatch.run_process

    def spy_run_process(*args: Any, **kwargs: Any) -> Any:
        seen_timeouts.append(kwargs.get("timeout_seconds"))
        return real_run_process(*args, **kwargs)

    stdout_capture = _CaptureStdout()
    stderr_capture = io.StringIO()
    with (
        mock.patch.object(dispatch, "run_process", side_effect=spy_run_process),
        contextlib.redirect_stdout(stdout_capture),
        contextlib.redirect_stderr(stderr_capture),
    ):
        code = dispatch.dispatch_legacy(
            "codex",
            [str(prompt), "--routing-policy", str(policy_path)],
            environ=env,
        )
    assert code == 0, stderr_capture.getvalue()
    assert len(seen_timeouts) == 1
    assert seen_timeouts[0] is not None and 0 < seen_timeouts[0] <= 4.0
    run_dir = _single_run(sandbox)
    assert _read_result(run_dir)["timeout"]["seconds"] <= 4.0

    # Backdate createdAt past maxElapsedMs -> next dispatch refused with policy.elapsed_exhausted.
    key = scope_key(workflow_id="wf-elapsed", task_id="t-elapsed")
    scope = PolicyScope(env, key).open(load_policy(policy_path))
    state = json.loads(scope.path.read_text(encoding="utf-8"))
    state["createdAt"] = (
        (datetime.now(UTC) - timedelta(seconds=10)).isoformat().replace("+00:00", "Z")
    )
    scope.path.write_text(json.dumps(state), encoding="utf-8")

    marker = sandbox.root / "late.marker"
    late = sandbox.run(
        "codex",
        [str(prompt), "--routing-policy", str(policy_path)],
        env={**env, "FAKE_PID_FILE": str(marker)},
    )
    assert late.returncode == 78
    assert not marker.exists()
    assert b"policy refused (policy.elapsed_exhausted)" in late.stderr


def test_failure_before_spawn_releases_reservation(sandbox: ShimSandbox) -> None:
    sandbox.install_harness("codex")
    missing_prompt = sandbox.root / "does-not-exist.md"
    policy_path = _write_policy(
        sandbox.root / "release.json",
        {"schemaVersion": 1, "maxAttempts": 1},
    )
    env = sandbox.environment(
        PITWALL_AGENTS_UNRESTRICTED="1",
        PITWALL_AGENTS_WORKFLOW_ID="wf-release",
        PITWALL_AGENTS_TASK_ID="t-release",
    )

    failed = sandbox.run(
        "codex",
        [str(missing_prompt), "--routing-policy", str(policy_path)],
        env=env,
    )
    assert failed.returncode == 66

    key = scope_key(workflow_id="wf-release", task_id="t-release")
    scope = PolicyScope(env, key).open(load_policy(policy_path))
    snap = scope.snapshot()
    assert snap["totals"]["attempts"] == 0
    assert snap["totals"]["released"] == 1
    assert snap["reservations"][0]["state"] == "released"

    # Because the failed pre-spawn reservation was released, the single attempt allowance remains free.
    real_prompt = sandbox.prompt("now valid\n")
    succeeded = sandbox.run(
        "codex",
        [str(real_prompt), "--routing-policy", str(policy_path)],
        env=env,
    )
    assert succeeded.returncode == 0, succeeded.stderr


_QWEN_PAUSE_RESUME_HARNESS = """#!{py}
import json
import os
import sys

sys.path.insert(0, {runtime!r})

mode = os.environ.get("FAKE_RESUME_MODE", "ask")
if mode == "ask":
    from pitwall.agents.mailbox import Mailbox
    from pitwall.agents.run_store import state_root

    env = dict(os.environ)
    dispatch_id = env.get("PITWALL_AGENTS_CHANNEL_DISPATCH_ID") or env["PITWALL_AGENTS_DISPATCH_ID"]
    run_dir = state_root(env) / "runs" / dispatch_id
    Mailbox(run_dir, dispatch_id).write_ask(
        blocked_on="choice",
        question="Continue?",
        options=[{{"id": "a", "text": "Yes"}}, {{"id": "b", "text": "No"}}],
        default="a",
        deadline_s=600,
    )
    payload = os.environ.get("FAKE_PAUSE_STDOUT")
    if payload:
        sys.stdout.write(payload)
    sys.exit(75)

sys.stdout.write(os.environ.get("FAKE_DONE_STDOUT", ""))
sys.exit(0)
"""


def _install_qwen_pause_harness(sandbox: ShimSandbox) -> None:
    import sys

    target = sandbox.bin / "qwen"
    target.write_text(
        _QWEN_PAUSE_RESUME_HARNESS.format(
            py=sys.executable,
            runtime=str(Path(__file__).resolve().parents[2] / "src"),
        ),
        encoding="utf-8",
    )
    target.chmod(0o755)


def test_pause_preserves_tokens_and_spend_across_resume_and_next_dispatch(
    sandbox: ShimSandbox,
) -> None:
    _install_qwen_pause_harness(sandbox)
    prompt = sandbox.prompt("pause resume budget\n")

    # 1. Attempt 1 exceeds advisory token + spend limits and pauses -> resume refused with 78.
    over_policy = _write_policy(
        sandbox.root / "budget-over.json",
        {
            "schemaVersion": 1,
            "maxAttempts": 3,
            "tokens": {"limit": 1000, "mode": "advisory"},
            "spendUsd": {"limit": 1.0, "mode": "advisory"},
        },
    )
    did_over = str(uuid.uuid4())
    over_env = sandbox.environment(
        PITWALL_AGENTS_DISPATCH_ID=did_over,
        PITWALL_AGENTS_ASK_SUPPORT="1",
        PITWALL_AGENTS_WORKFLOW_ID="wf-pause-over",
        PITWALL_AGENTS_TASK_ID="t-over",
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
    p_over = subprocess.run(
        [
            str(PITWALL),
            "agents",
            "dispatch",
            "qwen",
            str(prompt),
            "--routing-policy",
            str(over_policy),
        ],
        capture_output=True,
        env=over_env,
        check=False,
    )
    assert p_over.returncode == 75, p_over.stderr

    over_key = scope_key(workflow_id="wf-pause-over", task_id="t-over")
    over_scope = PolicyScope(over_env, over_key).open(load_policy(over_policy))
    snap_over = over_scope.snapshot()
    assert snap_over["totals"]["tokens"] == 2000
    assert snap_over["totals"]["spendUsd"] == 2.50

    Mailbox(
        sandbox.state / "pitwall" / "agents" / "runs" / did_over,
        did_over,
    ).write_answer("0001", choice="a", answered_by="operator")

    r_over = subprocess.run(
        [str(PITWALL), "agents", "runs", "resume", did_over],
        capture_output=True,
        env={**over_env, "FAKE_RESUME_MODE": "done"},
        check=False,
    )
    assert r_over.returncode == 78, r_over.stderr
    assert b"policy refused (policy.tokens_exhausted)" in r_over.stderr

    # 2. Attempt 1 spends 600 tokens & $0.60 and pauses -> resume succeeds, attempt 2 spends
    #    450 tokens & $0.45 -> settled totals = 1050 tokens, $1.05 -> next dispatch refused.
    acc_policy = _write_policy(
        sandbox.root / "budget-acc.json",
        {
            "schemaVersion": 1,
            "maxAttempts": 3,
            "tokens": {"limit": 1000, "mode": "advisory"},
            "spendUsd": {"limit": 1.0, "mode": "advisory"},
        },
    )
    did_acc = str(uuid.uuid4())
    acc_env = sandbox.environment(
        PITWALL_AGENTS_DISPATCH_ID=did_acc,
        PITWALL_AGENTS_ASK_SUPPORT="1",
        PITWALL_AGENTS_WORKFLOW_ID="wf-pause-acc",
        PITWALL_AGENTS_TASK_ID="t-acc",
        FAKE_RESUME_MODE="ask",
        FAKE_PAUSE_STDOUT=json.dumps(
            [
                {
                    "type": "result",
                    "result": "asking",
                    "usage": {"input_tokens": 400, "output_tokens": 200},
                    "total_cost_usd": 0.60,
                }
            ]
        ),
    )
    p_acc = subprocess.run(
        [
            str(PITWALL),
            "agents",
            "dispatch",
            "qwen",
            str(prompt),
            "--routing-policy",
            str(acc_policy),
        ],
        capture_output=True,
        env=acc_env,
        check=False,
    )
    assert p_acc.returncode == 75, p_acc.stderr
    Mailbox(
        sandbox.state / "pitwall" / "agents" / "runs" / did_acc,
        did_acc,
    ).write_answer("0001", choice="a", answered_by="operator")

    done_stdout = json.dumps(
        [
            {
                "type": "result",
                "result": "done",
                "usage": {"input_tokens": 300, "output_tokens": 150},
                "total_cost_usd": 0.45,
            }
        ]
    )
    r_acc = subprocess.run(
        [str(PITWALL), "agents", "runs", "resume", did_acc],
        capture_output=True,
        env={**acc_env, "FAKE_RESUME_MODE": "done", "FAKE_DONE_STDOUT": done_stdout},
        check=False,
    )
    assert r_acc.returncode == 0, r_acc.stderr

    acc_key = scope_key(workflow_id="wf-pause-acc", task_id="t-acc")
    acc_scope = PolicyScope(acc_env, acc_key).open(load_policy(acc_policy))
    snap_acc = acc_scope.snapshot()
    assert snap_acc["totals"]["settled"] == 1
    assert snap_acc["totals"]["tokens"] == 1050
    assert snap_acc["totals"]["spendUsd"] == 1.05

    next_disp = subprocess.run(
        [
            str(PITWALL),
            "agents",
            "dispatch",
            "qwen",
            str(prompt),
            "--routing-policy",
            str(acc_policy),
        ],
        capture_output=True,
        env=sandbox.environment(
            PITWALL_AGENTS_WORKFLOW_ID="wf-pause-acc",
            PITWALL_AGENTS_TASK_ID="t-acc",
        ),
        check=False,
    )
    assert next_disp.returncode == 78, next_disp.stderr
    assert b"policy refused (policy.tokens_exhausted)" in next_disp.stderr

    # 3. Attempt 1 pauses with unknown usage -> unknown never becomes zero, resume refused.
    did_unk = str(uuid.uuid4())
    unk_env = sandbox.environment(
        PITWALL_AGENTS_DISPATCH_ID=did_unk,
        PITWALL_AGENTS_ASK_SUPPORT="1",
        PITWALL_AGENTS_WORKFLOW_ID="wf-pause-unk",
        PITWALL_AGENTS_TASK_ID="t-unk",
        FAKE_RESUME_MODE="ask",
    )
    p_unk = subprocess.run(
        [
            str(PITWALL),
            "agents",
            "dispatch",
            "qwen",
            str(prompt),
            "--routing-policy",
            str(acc_policy),
        ],
        capture_output=True,
        env=unk_env,
        check=False,
    )
    assert p_unk.returncode == 75, p_unk.stderr
    Mailbox(
        sandbox.state / "pitwall" / "agents" / "runs" / did_unk,
        did_unk,
    ).write_answer("0001", choice="a", answered_by="operator")

    r_unk = subprocess.run(
        [str(PITWALL), "agents", "runs", "resume", did_unk],
        capture_output=True,
        env={**unk_env, "FAKE_RESUME_MODE": "done", "FAKE_DONE_STDOUT": done_stdout},
        check=False,
    )
    assert r_unk.returncode == 78, r_unk.stderr
    assert b"policy refused (policy.consumption_unknown)" in r_unk.stderr


def test_policy_refusal_redacts_stderr_and_result_failure_evidence(sandbox: ShimSandbox) -> None:
    sandbox.install_harness("qwen")
    prompt = sandbox.prompt("redact refusal\n")
    secret_url = "https://private-vllm.corp.internal:8443/v1"
    secret_email = "bob@corp.example"
    account_id = "acct-corp-42"

    sandbox.write_routes(
        {
            "schemaVersion": 1,
            "defaults": {"harness": "opencode", "endpointHarness": "qwen"},
            "endpoints": {
                "local": {"baseUrl": "http://127.0.0.1:8000/v1", "apiKeyEnv": "ROUTE_API_KEY"},
            },
            "models": {
                account_id: {
                    "model": "qwen3-coder",
                    "harness": "qwen",
                    "endpoint": "local",
                    "account": account_id,
                },
            },
        }
    )
    policy_path = _write_policy(
        sandbox.root / "routes-policy.json",
        {"schemaVersion": 1, "routes": [secret_email, secret_url]},
    )

    refused = sandbox.run_route(
        [account_id, str(prompt), "--routing-policy", str(policy_path)],
        env=sandbox.environment(PITWALL_AGENTS_UNRESTRICTED="1", ROUTE_API_KEY="sk-secret-value"),
    )
    assert refused.returncode == 78
    stderr_text = refused.stderr.decode("utf-8")
    refusal_lines = [
        line
        for line in stderr_text.splitlines()
        if "policy refused (policy.route_not_allowed):" in line
    ]
    assert len(refusal_lines) == 1
    refusal_line = refusal_lines[0]
    run_dir = _single_run(sandbox)
    result = _read_result(run_dir)
    _validate_schema(result)
    evidence = result["failure"]["evidence"]
    assert evidence.startswith("policy.route_not_allowed:")

    for surface in (refusal_line, evidence):
        assert account_id not in surface
        assert secret_email not in surface
        assert secret_url not in surface
        assert "sk-secret-value" not in surface


def test_resume_legacy_overrides_ambient_policy_and_clears_when_unpolicied(
    sandbox: ShimSandbox,
) -> None:
    target = sandbox.bin / "codex"
    target.write_text(
        RESUME_FAKE_HARNESS.format(runtime=str(Path(__file__).resolve().parents[2] / "src")),
        encoding="utf-8",
    )
    target.chmod(0o755)
    prompt = sandbox.prompt("ambient policy resume\n")
    policy_path = _write_policy(
        sandbox.root / "orig-policy.json",
        {"schemaVersion": 1, "maxAttempts": 2, "providers": ["codex"]},
    )

    # 1. Paused with policy in wf-orig/t-orig, resumed under ambient other scope/file.
    did_pol = str(uuid.uuid4())
    orig_env = sandbox.environment(
        PITWALL_AGENTS_DISPATCH_ID=did_pol,
        PITWALL_AGENTS_ASK_SUPPORT="1",
        PITWALL_AGENTS_WORKFLOW_ID="wf-orig",
        PITWALL_AGENTS_TASK_ID="t-orig",
    )
    p1 = subprocess.run(
        [
            str(PITWALL),
            "agents",
            "dispatch",
            "codex",
            str(prompt),
            "--routing-policy",
            str(policy_path),
        ],
        capture_output=True,
        env={**orig_env, "FAKE_RESUME_MODE": "ask"},
        check=False,
    )
    assert p1.returncode == 75, p1.stderr
    Mailbox(sandbox.state / "pitwall" / "agents" / "runs" / did_pol, did_pol).write_answer(
        "0001", choice="a", answered_by="operator"
    )

    other_policy = _write_policy(sandbox.root / "other-policy.json", {"schemaVersion": 1})
    r1 = subprocess.run(
        [str(PITWALL), "agents", "runs", "resume", did_pol],
        capture_output=True,
        env={
            **sandbox.environment(
                PITWALL_AGENTS_POLICY_SCOPE="workflow/wf-other/t-other",
                PITWALL_AGENTS_POLICY_FILE=str(other_policy),
            ),
            "FAKE_RESUME_MODE": "done",
        },
        check=False,
    )
    assert r1.returncode == 0, r1.stderr

    # 2. Paused WITHOUT policy, resumed under ambient policy env vars -> clears inherited policy.
    did_nopol = str(uuid.uuid4())
    nopol_env = sandbox.environment(
        PITWALL_AGENTS_DISPATCH_ID=did_nopol,
        PITWALL_AGENTS_ASK_SUPPORT="1",
    )
    p2 = subprocess.run(
        [str(PITWALL), "agents", "dispatch", "codex", str(prompt)],
        capture_output=True,
        env={**nopol_env, "FAKE_RESUME_MODE": "ask"},
        check=False,
    )
    assert p2.returncode == 75, p2.stderr
    Mailbox(sandbox.state / "pitwall" / "agents" / "runs" / did_nopol, did_nopol).write_answer(
        "0001", choice="a", answered_by="operator"
    )

    r2 = subprocess.run(
        [str(PITWALL), "agents", "runs", "resume", did_nopol],
        capture_output=True,
        env={
            **sandbox.environment(
                PITWALL_AGENTS_POLICY_SCOPE="workflow/wf-other/t-other",
                PITWALL_AGENTS_POLICY_FILE=str(other_policy),
            ),
            "FAKE_RESUME_MODE": "done",
        },
        check=False,
    )
    assert r2.returncode == 0, r2.stderr


def test_nested_child_strips_queue_id_and_task_id(sandbox: ShimSandbox) -> None:
    import sys

    nested_policy = _write_policy(
        sandbox.root / "nested-queue-strip.json",
        {"schemaVersion": 1, "providers": ["codex"]},
    )
    env_capture = sandbox.root / "child-queue-env.json"
    nested_prompt = sandbox.prompt("nested work\n")
    harness_script = f"""#!{sys.executable}
import json
import os
import subprocess
import sys

if os.environ.get("FAKE_PARENT") == "1":
    with open({str(env_capture)!r}, "w", encoding="utf-8") as handle:
        json.dump(
            {{
                "queue_id": os.environ.get("PITWALL_AGENTS_QUEUE_ID"),
                "queue_task_id": os.environ.get("PITWALL_AGENTS_QUEUE_TASK_ID"),
            }},
            handle,
        )
    child_env = dict(os.environ)
    child_env.pop("FAKE_PARENT", None)
    completed = subprocess.run(
        [
            {str(PITWALL)!r},
            "agents",
            "dispatch",
            "codex",
            {str(nested_prompt)!r},
            "--routing-policy",
            {str(nested_policy)!r},
        ],
        env=child_env,
        capture_output=True,
        check=False,
    )
    sys.stderr.buffer.write(completed.stderr)
    if completed.returncode == 0:
        print("parent ok")
    sys.exit(completed.returncode)
print("child ok")
"""
    target = sandbox.bin / "codex"
    target.write_text(harness_script, encoding="utf-8")
    target.chmod(0o755)

    parent_prompt = sandbox.prompt("parent queue work\n")
    parent_run = sandbox.run(
        "codex",
        [str(parent_prompt)],
        env=sandbox.environment(
            PITWALL_AGENTS_UNRESTRICTED="1",
            PITWALL_AGENTS_QUEUE_ID="q-123",
            PITWALL_AGENTS_QUEUE_TASK_ID="T-001",
            FAKE_PARENT="1",
        ),
    )
    assert parent_run.returncode == 0, parent_run.stderr
    captured = json.loads(env_capture.read_text(encoding="utf-8"))
    assert captured == {"queue_id": None, "queue_task_id": None}


def test_resume_elapsed_exhausted_does_not_leave_reservation_reserved(
    sandbox: ShimSandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = sandbox.bin / "codex"
    target.write_text(
        RESUME_FAKE_HARNESS.format(runtime=str(Path(__file__).resolve().parents[2] / "src")),
        encoding="utf-8",
    )
    target.chmod(0o755)
    prompt = sandbox.prompt("resume elapsed\n")
    policy_path = _write_policy(
        sandbox.root / "resume-elapsed.json",
        {"schemaVersion": 1, "maxElapsedMs": 5000, "providers": ["codex"]},
    )
    dispatch_id = str(uuid.uuid4())
    env_base = sandbox.environment(
        PITWALL_AGENTS_DISPATCH_ID=dispatch_id,
        PITWALL_AGENTS_ASK_SUPPORT="1",
        PITWALL_AGENTS_WORKFLOW_ID="wf-resume-elapsed",
        PITWALL_AGENTS_TASK_ID="t-elapsed",
    )
    paused = subprocess.run(
        [
            str(PITWALL),
            "agents",
            "dispatch",
            "codex",
            str(prompt),
            "--routing-policy",
            str(policy_path),
        ],
        capture_output=True,
        env={**env_base, "FAKE_RESUME_MODE": "ask"},
        check=False,
    )
    assert paused.returncode == 75, paused.stderr
    Mailbox(sandbox.state / "pitwall" / "agents" / "runs" / dispatch_id, dispatch_id).write_answer(
        "0001", choice="a", answered_by="operator"
    )

    # Deterministic clock past maxElapsedMs so scope.resume() refuses with exit 78.
    created_at = datetime.fromisoformat(
        PolicyScope(env_base, scope_key(workflow_id="wf-resume-elapsed", task_id="t-elapsed"))
        .open(load_policy(policy_path))
        .snapshot()["createdAt"]
        .replace("Z", "+00:00")
    )

    def _expired_now(now: Any = None) -> datetime:
        if now is not None:
            return now if isinstance(now, datetime) else datetime.fromtimestamp(float(now), tz=UTC)
        return created_at + timedelta(milliseconds=5000)

    with monkeypatch.context() as patch:
        patch.setattr(policy, "_coerce_now", _expired_now)
        patch.setattr("sys.stdout", _CaptureStdout())
        with contextlib.redirect_stderr(io.StringIO()):
            code = dispatch.resume_legacy(
                dispatch_id, environ={**env_base, "FAKE_RESUME_MODE": "done"}
            )

    key = scope_key(workflow_id="wf-resume-elapsed", task_id="t-elapsed")
    scope = PolicyScope(env_base, key).open(load_policy(policy_path))
    snap = scope.snapshot()
    assert code == 78
    assert snap["reservations"][0]["state"] == "settled"


def test_refused_resume_settles_reservation_and_clears_reserved_state(
    sandbox: ShimSandbox,
) -> None:
    _install_qwen_pause_harness(sandbox)
    prompt = sandbox.prompt("refused resume settles\n")
    policy_path = _write_policy(
        sandbox.root / "resume-refuse-settle.json",
        {
            "schemaVersion": 1,
            "maxAttempts": 3,
            "tokens": {"limit": 1000, "mode": "advisory"},
            "spendUsd": {"limit": 1.0, "mode": "advisory"},
        },
    )
    did = str(uuid.uuid4())
    env_base = sandbox.environment(
        PITWALL_AGENTS_DISPATCH_ID=did,
        PITWALL_AGENTS_ASK_SUPPORT="1",
        PITWALL_AGENTS_WORKFLOW_ID="wf-resume-settle",
        PITWALL_AGENTS_TASK_ID="t-settle",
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
        env=env_base,
        check=False,
    )
    assert paused.returncode == 75, paused.stderr

    run_dir = sandbox.state / "pitwall" / "agents" / "runs" / did
    Mailbox(run_dir, did).write_answer("0001", choice="a", answered_by="operator")

    refused = subprocess.run(
        [str(PITWALL), "agents", "runs", "resume", did],
        capture_output=True,
        env={**env_base, "FAKE_RESUME_MODE": "done"},
        check=False,
    )
    assert refused.returncode == 78, refused.stderr
    run_doc = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
    assert run_doc["state"] == "preflight_failed"

    key = scope_key(workflow_id="wf-resume-settle", task_id="t-settle")
    scope = PolicyScope(env_base, key).open(load_policy(policy_path))
    snap = scope.snapshot()
    assert snap["totals"]["reserved"] == 0
    assert snap["totals"]["settled"] == 1
    assert snap["totals"]["uncertain"] == 0
    assert snap["reservations"][0]["state"] == "settled"
    assert snap["reservations"][0]["settledAt"] is not None
    assert snap["reservations"][0]["tokens"] == 2000
    assert snap["reservations"][0]["spendUsd"] == 2.5

    # Subsequent check reports exhaustion, never uncertain/unknown from an un-settled reservation.
    d_after = scope.check(
        policy.RouteFacts(harness="qwen", route=None, model="qwen-default", local=None)
    )
    assert d_after.allowed is False
    assert d_after.code == "policy.tokens_exhausted"
