"""Only confirmed provider failures can drive failover and rest ordering."""

from __future__ import annotations

import json
import subprocess
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from pitwall.agents import rests
from pitwall.agents.failure import Failure, classify_run
from tests.agents.shim_test_support import ShimSandbox
from tests.agents.test_dispatch_rests import git_repository
from tests.agents.test_failure import (
    F1_CODEX,
    F2_OPENCODE_TOKEN_PLAN,
    F3_OPENCODE_GO,
    F4_ZAI,
    F5_ZCODE,
    F6_MINIMAX,
    F7_DSH,
    F8_ZAI_WEEKLY,
    F9_CODEX_TURN_FAILED,
    F10_GROK,
    F11_OPENCODE_CONSOLE,
)
from tests.agents.test_route_groups import GROUP, result_document, routes, start

NOW = datetime(2026, 12, 7, 12, tzinfo=UTC)
SECOND = timedelta(seconds=1)
QUOTED = 'Test failed: expected the string "Rate limit exceeded" in README.'
RATE = "Rate limit exceeded. Please try again later."


@pytest.mark.parametrize(
    "message,kind",
    [(QUOTED, None), ("429", None), ("402", None), (RATE, "rate"), (F1_CODEX, "quota")],
)
def test_two_group_calls_only_demote_a_confirmed_limited_account(
    message: str, kind: str | None
) -> None:
    sandbox = ShimSandbox()
    try:
        env = start(
            sandbox,
            routes(
                a_env={"FAKE_STDOUT": message, "FAKE_EXIT": "1"},
                b_env={"FAKE_STDOUT": '[{"type":"result","result":"PASS"}]'},
            ),
        )
        repo = git_repository(sandbox)
        base = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
        env["PITWALL_AGENTS_REPLAY_BASE"] = base
        args = [
            str(sandbox.bin / "pitwall"),
            "agents",
            "_shim",
            "route",
            GROUP,
            str(sandbox.prompt()),
            "--routing-task-mode=read",
            "--routing-workspace=isolated",
            f"--routing-base={base}",
        ]
        for invocation in (1, 2):
            call = subprocess.run(args, cwd=repo, env=env, capture_output=True, check=False)
            assert call.returncode == (0 if kind else 1), call.stderr
            attempts = [result_document(run) for run in sandbox.run_directories()]
            members = sorted(doc["group"]["member"] for doc in attempts)
            assert members == (["a"] + ["b"] * invocation if kind else ["a"] * invocation)
            assert all(doc["group"]["skipped"] == [] for doc in attempts)
            assert not rests.rest_path(env, "endpoint-eb").exists()
            rest = rests.read_rest(env, "endpoint-ea")
            if kind:
                assert rest and rest.kind == kind
            else:
                assert rest is None
                assert all(doc["failure"]["failoverSafe"] is False for doc in attempts)
    finally:
        sandbox.cleanup()


@pytest.mark.parametrize(
    "raw,kind",
    [
        (F1_CODEX, "quota"),
        (F2_OPENCODE_TOKEN_PLAN, "quota"),
        (F3_OPENCODE_GO, "rate"),
        (F4_ZAI, "rate"),
        (F5_ZCODE, "quota"),
        (F6_MINIMAX, "quota"),
        (F7_DSH, "rate"),
        (F8_ZAI_WEEKLY, "quota"),
        (F9_CODEX_TURN_FAILED, "quota"),
        (F10_GROK, "quota"),
        (F11_OPENCODE_CONSOLE, "rate"),
        ('[{"type":"result","is_error":true,"result":"Rate limit exceeded"}]', "rate"),
        ('{"type":"error","error":{"status":429,"message":"no capacity"}}', "rate"),
        ("HTTP 429 Too Many Requests", "rate"),
        ("Your account has been suspended.", "restricted"),
    ],
)
def test_provider_signals_have_coded_provenance(tmp_path: Path, raw: str, kind: str) -> None:
    (tmp_path / "harness-output.jsonl").write_text(raw)
    (tmp_path / "stdout.log").write_text("401 Unauthorized")
    failure = classify_run(tmp_path, now=NOW)
    assert failure.kind == kind
    assert failure.cooldown_eligible
    assert failure.retryable == (kind != "restricted")
    assert failure.evidence.startswith("harness-output.")
    assert raw not in failure.evidence


@pytest.mark.parametrize(
    "raw",
    [
        QUOTED,
        "401",
        "402",
        "429",
        "1310",
        "prompt: Rate limit exceeded.",
        "Traceback (most recent call last):\nAssertionError: 429 Too Many Requests",
        "README example:\n" + RATE,
        "prompt:\n" + F1_CODEX,
        '{"type":"message","message":"usage limit reached"}',
        '{"type":"result","is_error":false,"result":"Rate limit exceeded"}',
        '{"type":"error","message":"Expected 429 in fixture"}',
        '{"type":"error","message":"file missing","prompt":"Rate limit exceeded."}',
        '{"type":"error","message":"file missing","response":{"body":"quota exceeded"}}',
        '{"type":"retry","error":{"status":429}}\n{"type":"turn.completed"}',
    ],
)
def test_hints_do_not_authorize_retries_or_rests(tmp_path: Path, raw: str) -> None:
    (tmp_path / "harness-output.jsonl").write_text(raw)
    (tmp_path / "stdout.log").write_text(RATE)
    failure = classify_run(tmp_path, now=NOW)
    assert not failure.cooldown_eligible
    assert not failure.retryable
    assert failure.resets_at is None
    assert failure.kind == "other"


@pytest.mark.parametrize(
    "reset",
    [
        "Feb 31st, 2026 1:02 PM",
        "Dec 8th, 2026 24:30 PM",
        "2026-02-31T14:00:00Z",
        "in " + "9" * 5000 + " seconds",
    ],
    ids=["invalid-day", "invalid-hour", "invalid-iso", "oversize"],
)
def test_invalid_reset_falls_back_to_ladder(tmp_path: Path, reset: str) -> None:
    (tmp_path / "stderr.log").write_text("usage limit, resets at 2026-12-09T00:00:00Z")
    message = (
        "Rate limit exceeded. Please try again "
        + ("" if reset.startswith("in ") else "at ")
        + reset
    )
    (tmp_path / "harness-output.jsonl").write_text(
        json.dumps({"type": "error", "message": message})
    )
    failure = classify_run(tmp_path, now=NOW)
    assert failure.kind == "rate" and failure.resets_at is None
    env = {"XDG_STATE_HOME": str(tmp_path)}
    rest = rests.record_failure(
        env, "one", failure, now=NOW, dispatch_id="one", harness="qwen", route=None
    )
    assert rest and rest.until_source == "ladder" and rest.until == NOW + 60 * SECOND


@pytest.mark.parametrize(
    "harness,variable", [("codex", "CODEX_HOME"), ("claude", "CLAUDE_CONFIG_DIR")]
)
def test_subject_and_attempt_order(tmp_path: Path, harness: str, variable: str) -> None:
    env = {"XDG_STATE_HOME": str(tmp_path)}

    def subject(directory: str) -> str:
        return rests.subject_for(
            harness=harness,
            model=None,
            endpoint=None,
            env={**env, variable: directory},
            home=tmp_path,
        )

    shared = subject(str(tmp_path / "one"))
    assert subject("~/one") == shared
    other = subject(str(tmp_path / "two"))
    assert other != shared

    def fail(start: int, finish: int) -> rests.Rest | None:
        return rests.record_failure(
            env,
            shared,
            Failure("rate", None, "fixture"),
            now=NOW + finish * SECOND,
            started_at=NOW + start * SECOND,
            dispatch_id=str(start),
            harness=harness,
            route=None,
        )

    first = fail(2, 4)
    assert first and rests.active_rest(env, other, now=NOW + 5 * SECOND) is None
    rests.record_success(env, shared, started_at=NOW + 3 * SECOND)
    assert rests.read_rest(env, shared) == first
    assert fail(1, 5) is None
    assert rests.read_rest(env, shared) == first
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(
            pool.map(
                lambda t: rests.record_success(env, shared, started_at=NOW + t * SECOND),
                [75, 77, 74, 76],
            )
        )
    assert rests.read_rest(env, shared) is None
    assert fail(76, 80) is None
    assert rests.read_rest(env, shared) is None
    assert fail(81, 82) is not None


@pytest.mark.parametrize("hint", [QUOTED, "429", "402", "AssertionError: usage limit"])
def test_stderr_hint_has_no_retry_or_rest_authority(tmp_path: Path, hint: str) -> None:
    (tmp_path / "stderr.log").write_text(hint)
    failure = classify_run(tmp_path, now=NOW)
    assert failure.source == "hint"
    assert failure.evidence.startswith("stderr.hint.")
    assert not failure.retryable
    env = {"XDG_STATE_HOME": str(tmp_path)}
    assert (
        rests.record_failure(
            env, "one", failure, now=NOW, dispatch_id="one", harness="codex", route=None
        )
        is None
    )
    assert rests.read_rest(env, "one") is None
