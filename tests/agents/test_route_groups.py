"""route-shim runs a route group member by member and records each attempt."""

from __future__ import annotations

import json
import subprocess
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import mock

import pytest

from pitwall.agents import profiles, profiles_resolve, rests
from pitwall.agents.errors import ProfileConfigError
from pitwall.agents.failure import Failure
from pitwall.agents.paths import state_root
from pitwall.agents.registry import load_registry
from tests.agents.shim_test_support import ShimSandbox
from tests.agents.test_dispatch_rests import git_repository
from tests.agents.test_failure import F1_CODEX

GROUP = "cheap-read"
PROMPT_TEXT = "test prompt\n"


@pytest.fixture
def sandbox() -> Iterator[ShimSandbox]:
    value = ShimSandbox()
    try:
        yield value
    finally:
        value.cleanup()


def routes(*, a_env: dict[str, str] | None = None, b_env: dict[str, str] | None = None) -> dict:
    """Two members on distinct endpoints, so each attempt has its own rest subject."""
    return {
        "schemaVersion": 1,
        "defaults": {"harness": "opencode", "endpointHarness": "qwen"},
        "endpoints": {
            "ea": {"baseUrl": "http://gpu-1:8000/v1", "apiKeyEnv": "ROUTE_A_KEY"},
            "eb": {"baseUrl": "http://gpu-2:8000/v1", "apiKeyEnv": "ROUTE_B_KEY"},
        },
        "models": {
            "a": {
                "model": "meta-models/Muse-Glimmer-30B",
                "endpoint": "ea",
                "env": a_env or {},
            },
            "b": {
                "model": "meta-models/Muse-Glimmer-30B",
                "endpoint": "eb",
                "env": b_env or {},
            },
        },
        "groups": {GROUP: {"members": ["a", "b"]}},
    }


def environment(sandbox: ShimSandbox) -> dict[str, str]:
    return sandbox.environment(ROUTE_A_KEY="sk-a", ROUTE_B_KEY="sk-b")


def start(sandbox: ShimSandbox, data: dict) -> dict[str, str]:
    sandbox.write_routes(data)
    sandbox.install_harness("qwen")
    return environment(sandbox)


def single_run(sandbox: ShimSandbox) -> Path:
    runs = sandbox.run_directories()
    assert len(runs) == 1, runs
    return runs[0]


def result_document(run: Path) -> dict:
    return json.loads((run / "result.json").read_text(encoding="utf-8"))


def rest_subject(env: dict[str, str], sandbox: ShimSandbox, endpoint: str) -> str:
    return rests.subject_for(
        harness="qwen",
        model="meta-models/Muse-Glimmer-30B",
        endpoint=endpoint,
        env=env,
        home=sandbox.home,
    )


def write_rest(env: dict[str, str], sandbox: ShimSandbox, endpoint: str) -> str:
    subject = rest_subject(env, sandbox, endpoint)
    now = datetime.now(UTC)
    rests.record_failure(
        env,
        subject,
        Failure("quota", now + timedelta(minutes=60), "usage limit"),
        now=now,
        dispatch_id=str(uuid.uuid4()),
        harness="qwen",
        route=None,
    )
    return subject


def test_first_member_success_stops(sandbox: ShimSandbox) -> None:
    env = start(sandbox, routes())
    completed = sandbox.run_route([GROUP, str(sandbox.prompt(PROMPT_TEXT))], env=env)

    assert completed.returncode == 0, completed.stderr
    document = result_document(single_run(sandbox))
    assert document["group"]["member"] == "a"
    assert document["group"]["position"] == 1
    assert document["group"]["attempts"] == []
    assert completed.stdout.count(b"SHIM-DONE") == 1


def test_quota_on_read_task_fails_over(sandbox: ShimSandbox) -> None:
    env = start(sandbox, routes(a_env={"FAKE_STDOUT": F1_CODEX, "FAKE_EXIT": "1"}))
    completed = isolated_group(sandbox, env)

    assert completed.returncode == 0, completed.stderr
    runs = sandbox.run_directories()
    assert len(runs) == 2, runs
    second = next(run for run in runs if result_document(run)["group"]["member"] == "b")
    group = result_document(second)["group"]
    assert group["attempts"] == [
        {
            "route": "a",
            "dispatchId": group["attempts"][0]["dispatchId"],
            "exitCode": 1,
            "failureKind": "quota",
        }
    ]
    assert group["attempts"][0]["dispatchId"] != result_document(second)["dispatchId"]
    lines = [line for line in completed.stdout.decode().splitlines() if "SHIM-DONE" in line]
    assert lines == ["SHIM-DONE exit=1", "SHIM-DONE exit=0"]
    assert b"route-shim: group cheap-read: try b (2/2)" in completed.stderr


def test_shared_write_failure_does_not_fail_over(sandbox: ShimSandbox) -> None:
    env = start(sandbox, routes(a_env={"FAKE_STDOUT": F1_CODEX, "FAKE_EXIT": "1"}))
    completed = sandbox.run_route(
        [GROUP, str(sandbox.prompt(PROMPT_TEXT)), "--routing-workspace=shared"],
        env=env,
    )

    assert completed.returncode == 1, completed.stderr
    document = result_document(single_run(sandbox))
    assert document["group"]["member"] == "a"
    assert b"try b" not in completed.stderr


def test_auth_failure_does_not_fail_over(sandbox: ShimSandbox) -> None:
    env = start(
        sandbox,
        routes(a_env={"FAKE_STDERR": "401 Unauthorized\n", "FAKE_EXIT": "1"}),
    )
    completed = sandbox.run_route(
        [GROUP, str(sandbox.prompt(PROMPT_TEXT)), "--routing-task-mode=read"], env=env
    )

    assert completed.returncode == 1, completed.stderr
    document = result_document(single_run(sandbox))
    assert document["failure"]["kind"] == "auth"
    assert b"try b" not in completed.stderr


def test_unresolvable_member_is_skipped(sandbox: ShimSandbox) -> None:
    data = routes()
    data["models"]["a"]["endpoint"] = "missing"
    data["endpoints"]["missing"] = {"baseUrl": "http://gpu-3:8000/v1", "apiKeyEnv": "ABSENT_KEY"}
    env = start(sandbox, data)
    completed = sandbox.run_route([GROUP, str(sandbox.prompt(PROMPT_TEXT))], env=env)

    assert completed.returncode == 0, completed.stderr
    document = result_document(single_run(sandbox))
    assert document["group"]["member"] == "b"
    assert document["group"]["skipped"][0]["route"] == "a"
    assert document["group"]["skipped"][0]["reason"] == "unavailable"
    assert b"skip a (unavailable" in completed.stderr


def test_resting_member_is_demoted_when_a_non_resting_member_succeeds(sandbox: ShimSandbox) -> None:
    env = start(sandbox, routes())
    subject = write_rest(env, sandbox, "ea")
    completed = sandbox.run_route([GROUP, str(sandbox.prompt(PROMPT_TEXT))], env=env)

    assert completed.returncode == 0, completed.stderr
    assert rests.rest_path(env, subject).is_file()
    document = result_document(single_run(sandbox))
    assert document["group"]["member"] == "b"
    assert document["group"]["position"] == 1
    assert document["group"]["skipped"] == []
    assert b"try b (1/2)" in completed.stderr


def test_all_resting_is_attempted_in_order_until_first_success(sandbox: ShimSandbox) -> None:
    env = start(sandbox, routes(a_env={"FAKE_STDOUT": F1_CODEX, "FAKE_EXIT": "1"}))
    env["PITWALL_AGENTS_DISPATCH_ID"] = group_id = str(uuid.uuid4())
    write_rest(env, sandbox, "ea")
    write_rest(env, sandbox, "eb")
    completed = isolated_group(sandbox, env)

    assert completed.returncode == 0, completed.stderr
    group = profiles_resolve.read_group_decision(state_root(env), group_id)
    assert group is not None
    assert group["chosen"]["route"] == "b"
    assert [(member["route"], member["exitCode"]) for member in group["members"]] == [
        ("a", 1),
        ("b", 0),
    ]
    assert all(member["rest"]["kind"] == "quota" for member in group["members"])
    assert all(member["skipReasons"] == [] for member in group["members"])


def test_last_member_failing_over_safely_returns_its_exit_code(sandbox: ShimSandbox) -> None:
    # Both members run out in a read task; the last one's code is the group's.
    env = start(
        sandbox,
        routes(
            a_env={"FAKE_STDOUT": F1_CODEX, "FAKE_EXIT": "1"},
            b_env={"FAKE_STDOUT": F1_CODEX, "FAKE_EXIT": "3"},
        ),
    )
    completed = isolated_group(sandbox, env)

    assert completed.returncode == 3, completed.stderr
    lines = [line for line in completed.stdout.decode().splitlines() if "SHIM-DONE" in line]
    assert lines == ["SHIM-DONE exit=1", "SHIM-DONE exit=3"]
    assert b"b ran out" not in completed.stderr


def test_stdin_prompt_refused_for_group(sandbox: ShimSandbox) -> None:
    env = start(sandbox, routes())
    completed = sandbox.run_route([GROUP, "-"], env=env, input_bytes=b"piped prompt\n")

    assert completed.returncode == 64, completed.stderr
    assert completed.stdout == b"SHIM-DONE exit=64\n"
    assert b"stdin prompts cannot be replayed; pass a prompt file" in completed.stderr
    assert sandbox.run_directories() == []


def test_stdin_prompt_refusal_returns_64_from_dispatch_profile(
    sandbox: ShimSandbox, capsys: pytest.CaptureFixture[str]
) -> None:
    # The shim must receive 64 as the function's own return value, not only as the
    # printed sentinel the shell wrapper happens to exit with.
    env = start(sandbox, routes())

    code = profiles_resolve.dispatch_profile([GROUP, "-"], environ=env)

    assert code == 64
    assert "stdin prompts cannot be replayed; pass a prompt file" in capsys.readouterr().err


def test_usage_error_returns_64_from_dispatch_profile(
    sandbox: ShimSandbox, capsys: pytest.CaptureFixture[str]
) -> None:
    # A too-short invocation is a usage error, and dispatch_profile itself reports 64
    # rather than leaving the wrapper to derive an exit code from the sentinel.
    env = start(sandbox, routes())

    code = profiles_resolve.dispatch_profile([GROUP], environ=env)

    assert code == 64
    assert "route-shim: usage:" in capsys.readouterr().err


def test_attempted_resting_member_records_the_rest_end(sandbox: ShimSandbox) -> None:
    env = start(sandbox, routes(b_env={"FAKE_STDOUT": F1_CODEX, "FAKE_EXIT": "1"}))
    env["PITWALL_AGENTS_DISPATCH_ID"] = group_id = str(uuid.uuid4())
    subject = write_rest(env, sandbox, "ea")
    rest = rests.read_rest(env, subject)
    assert rest is not None
    completed = isolated_group(sandbox, env)

    assert completed.returncode == 0, completed.stderr
    group = profiles_resolve.read_group_decision(state_root(env), group_id)
    assert group is not None
    first, last = group["members"]
    assert first["route"] == "b" and first["rest"] is None
    assert last["route"] == "a" and last["eligible"]
    assert last["skipReasons"] == []
    assert last["outcome"] == "usable"
    assert last["rest"] == {
        "until": rest.until.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
        "kind": rest.kind,
        "reason": "quota: usage limit",
    }
    assert (
        f"route-shim: group {GROUP}: trying a although it reported resting until "
        f"{rest.until.isoformat()}"
    ).encode() in completed.stderr


def test_failover_to_a_resting_member_returns_its_real_exit_code(
    sandbox: ShimSandbox,
) -> None:
    env = start(
        sandbox,
        routes(
            a_env={"FAKE_STDOUT": F1_CODEX, "FAKE_EXIT": "1"},
            b_env={"FAKE_STDERR": "401 Unauthorized", "FAKE_EXIT": "7"},
        ),
    )
    write_rest(env, sandbox, "eb")
    completed = isolated_group(sandbox, env)

    assert completed.returncode == 7, completed.stderr
    runs = {
        result_document(run)["group"]["member"]: result_document(run)
        for run in sandbox.run_directories()
    }
    assert set(runs) == {"a", "b"}
    assert runs["a"]["failure"]["kind"] == "quota"
    assert runs["a"]["failure"]["failoverSafe"] is True
    assert runs["b"]["failure"]["kind"] == "auth"
    assert runs["b"]["group"]["skipped"] == []
    assert b"a ran out (quota); trying the next member" in completed.stderr
    assert b"trying b although it reported resting" in completed.stderr


def test_missing_result_stops_the_group_at_that_exit_code(sandbox: ShimSandbox) -> None:
    env = start(sandbox, routes())
    with mock.patch.object(profiles_resolve, "_dispatch_resolved", return_value=7) as attempt:
        code = profiles_resolve.dispatch_profile(
            [GROUP, str(sandbox.prompt(PROMPT_TEXT))], environ=env
        )

    assert code == 7
    assert attempt.call_count == 1


def test_group_name_refused_by_resolve_profile(sandbox: ShimSandbox) -> None:
    start(sandbox, routes())
    registry = load_registry()
    config = profiles.load_profiles(environment(sandbox), registry=registry)
    with pytest.raises(ProfileConfigError) as refusal:
        profiles_resolve.resolve_profile(
            GROUP,
            registry=registry,
            routes=config,
            env=environment(sandbox),
            home=sandbox.home,
            prompt_source=str(sandbox.prompt(PROMPT_TEXT)),
            caller_args=(),
        )
    assert "route group" in str(refusal.value)


def test_group_demotes_only_the_resting_login(sandbox: ShimSandbox) -> None:
    data = routes()
    data["models"] = {
        name: {
            "model": "gpt-6.2-sol",
            "harness": "codex",
            "env": {"CODEX_HOME": str(sandbox.root / name)},
        }
        for name in ("a", "b")
    }
    sandbox.write_routes(data)
    sandbox.install_harness("codex")
    env = sandbox.environment()
    subject = rests.subject_for(
        harness="codex",
        model="gpt-6.2-sol",
        endpoint=None,
        env={**env, "CODEX_HOME": str(sandbox.root / "a")},
        home=sandbox.home,
    )
    now = datetime.now(UTC)
    rests.record_failure(
        env,
        subject,
        Failure("quota", now + timedelta(hours=1), "usage limit"),
        now=now,
        dispatch_id=str(uuid.uuid4()),
        harness="codex",
        route="a",
    )

    completed = sandbox.run_route([GROUP, str(sandbox.prompt(PROMPT_TEXT))], env=env)

    assert completed.returncode == 0, completed.stderr
    group = result_document(single_run(sandbox))["group"]
    assert group["member"] == "b"
    assert group["position"] == 1
    assert group["skipped"] == []


def isolated_group(sandbox, env):
    repo = git_repository(sandbox)
    base = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    env["PITWALL_AGENTS_REPLAY_BASE"] = base
    return subprocess.run(
        [
            str(sandbox.bin / "pitwall"),
            "agents",
            "_shim",
            "route",
            GROUP,
            str(sandbox.prompt(PROMPT_TEXT)),
            "--routing-task-mode=read",
            "--routing-workspace=isolated",
            f"--routing-base={base}",
        ],
        cwd=repo,
        env=env,
        capture_output=True,
        check=False,
    )


def test_changed_shared_read_preserves_marker_without_replay(sandbox, monkeypatch):
    monkeypatch.chdir(sandbox.root)
    env = start(
        sandbox,
        routes(a_env={"FAKE_WRITE_RELATIVE": "marker", "FAKE_STDOUT": F1_CODEX, "FAKE_EXIT": "1"}),
    )
    completed = sandbox.run_route(
        [GROUP, str(sandbox.prompt()), "--routing-task-mode=read"], env=env
    )
    assert completed.returncode == 1
    assert (sandbox.root / "marker").read_text() == "fake edit\n"
    assert result_document(single_run(sandbox))["failure"]["failoverSafe"] is False
    assert b"try b" not in completed.stderr


@pytest.mark.parametrize("change", ["ignored", "dirty", "staged", "untracked", "commit"])
def test_replay_snapshot_refuses_mutation(sandbox, change):
    from pitwall.agents.replay import clean_snapshot

    repo = git_repository(sandbox)
    base = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    assert clean_snapshot(repo, base)
    if change == "ignored":
        (repo / ".git/info/exclude").write_text("marker\n")
    if change == "commit":
        subprocess.run(["git", "commit", "--allow-empty", "-qm", "changed"], cwd=repo, check=True)
    else:
        target = repo / ("base.txt" if change in {"dirty", "staged"} else "marker")
        target.write_text("first")
        if change == "staged":
            subprocess.run(["git", "add", "base.txt"], cwd=repo, check=True)
        assert clean_snapshot(repo, base) is None
        target.write_text("other")
    assert clean_snapshot(repo, base) is None
