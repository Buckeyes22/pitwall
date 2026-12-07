"""Dispatch honours the rest store: refuse, classify, and record the failure class."""

from __future__ import annotations

import json
import shlex
import uuid
from collections.abc import Iterator, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path

import jsonschema
import pytest

from pitwall.agents import rests
from pitwall.agents.failure import Failure
from pitwall.agents.paths import state_root
from pitwall.agents.resources import read_resource_json
from pitwall.agents.result import ResultError, validate_result
from tests.agents.shim_test_support import ShimSandbox
from tests.agents.test_failure import F1_CODEX, F2_OPENCODE_TOKEN_PLAN
from tests.agents.test_result import valid_result

QUOTA_EVIDENCE = "You've hit your usage limit."


@pytest.fixture
def sandbox() -> Iterator[ShimSandbox]:
    value = ShimSandbox()
    try:
        yield value
    finally:
        value.cleanup()


def codex_subject(env: Mapping[str, str], home: Path) -> str:
    return rests.subject_for(harness="codex", model=None, endpoint=None, env=env, home=home)


def write_rest(sandbox: ShimSandbox, *, minutes: int) -> str:
    """Record a codex rest that ends ``minutes`` from now and return its subject."""
    env = sandbox.environment()
    subject = codex_subject(env, sandbox.home)
    now = datetime.now(UTC)
    rests.record_failure(
        env,
        subject,
        Failure("quota", now + timedelta(minutes=minutes), QUOTA_EVIDENCE),
        now=now,
        dispatch_id=str(uuid.uuid4()),
        harness="codex",
        route=None,
    )
    return subject


def single_run(sandbox: ShimSandbox) -> Path:
    runs = sandbox.run_directories()
    assert len(runs) == 1, runs
    return runs[0]


def result_document(run: Path) -> dict[str, object]:
    return json.loads((run / "result.json").read_text())


def events(run: Path) -> list[dict[str, object]]:
    return [
        json.loads(line)
        for line in (run / "events.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def test_resting_subject_is_refused_before_binary_check(sandbox: ShimSandbox) -> None:
    env = sandbox.environment()
    subject = write_rest(sandbox, minutes=60)

    completed = sandbox.run("codex", [str(sandbox.prompt())], env=env)

    assert completed.returncode == 69, completed.stderr
    assert b"resting:" in completed.stderr
    assert str(rests.rest_path(env, subject)).encode() in completed.stderr
    run = single_run(sandbox)
    document = result_document(run)
    assert document["status"] == "preflight_failed"
    assert document["failure"] == {
        "kind": "quota",
        "source": "rest",
        "resetsAt": document["failure"]["rest"]["until"],
        "evidence": QUOTA_EVIDENCE,
        "failoverSafe": True,
        "rest": {
            "subject": subject,
            "until": document["failure"]["rest"]["until"],
            "rung": 0,
            "untilSource": "reported",
        },
    }
    validate_result(document)
    names = [event["event"] for event in events(run)]
    assert "dispatch.preflight_failed" in names
    assert "dispatch.started" not in names


def test_quota_failure_writes_rest_and_failure_member(sandbox: ShimSandbox) -> None:
    env = sandbox.environment(FAKE_STDOUT=F1_CODEX, FAKE_EXIT="1")
    sandbox.install_harness("codex")

    completed = sandbox.run("codex", [str(sandbox.prompt())], env=env)

    assert completed.returncode == 1, completed.stderr
    run = single_run(sandbox)
    document = result_document(run)
    failure = document["failure"]
    subject = codex_subject(env, sandbox.home)
    assert failure["kind"] == "quota"
    assert failure["source"] == "output"
    assert failure["failoverSafe"] is False
    assert failure["rest"]["subject"] == subject
    assert rests.rest_path(env, subject).is_file()
    validate_result(document)
    jsonschema.Draft202012Validator(
        read_resource_json("schemas/dispatch-result.schema.json")
    ).validate(document)
    terminal = next(event for event in events(run) if event["event"] == "dispatch.failed")
    assert terminal["data"]["failureKind"] == "quota"


def test_success_clears_rest(sandbox: ShimSandbox) -> None:
    env = sandbox.environment()
    subject = write_rest(sandbox, minutes=-60)
    path = rests.rest_path(env, subject)
    assert path.is_file()
    sandbox.install_harness("codex")

    completed = sandbox.run("codex", [str(sandbox.prompt())], env=env)

    assert completed.returncode == 0, completed.stderr
    assert not path.exists()


def test_auth_failure_writes_no_rest_and_is_not_failover_safe(sandbox: ShimSandbox) -> None:
    env = sandbox.environment(FAKE_STDERR="401 Unauthorized\n", FAKE_EXIT="1")
    sandbox.install_harness("codex")

    completed = sandbox.run("codex", [str(sandbox.prompt())], env=env)

    assert completed.returncode == 1, completed.stderr
    failure = result_document(single_run(sandbox))["failure"]
    assert failure["kind"] == "auth"
    assert failure["source"] == "output"
    assert failure["rest"] is None
    assert failure["failoverSafe"] is False
    assert not rests.rest_path(env, codex_subject(env, sandbox.home)).exists()


def test_shared_write_task_is_not_failover_safe(sandbox: ShimSandbox) -> None:
    env = sandbox.environment(FAKE_STDOUT=F1_CODEX, FAKE_EXIT="1")
    sandbox.install_harness("codex")

    completed = sandbox.run(
        "codex",
        [str(sandbox.prompt()), "--routing-workspace=shared", "--routing-task-mode=write"],
        env=env,
    )

    assert completed.returncode == 1, completed.stderr
    failure = result_document(single_run(sandbox))["failure"]
    assert failure["kind"] == "quota"
    assert failure["failoverSafe"] is False


def test_read_task_quota_is_failover_safe(sandbox: ShimSandbox) -> None:
    env = sandbox.environment(FAKE_STDOUT=F1_CODEX, FAKE_EXIT="1")
    sandbox.install_harness("codex")

    completed = sandbox.run("codex", [str(sandbox.prompt()), "--routing-task-mode=read"], env=env)

    assert completed.returncode == 1, completed.stderr
    document = result_document(single_run(sandbox))
    assert document["workspace"]["mode"] == "shared"
    assert document["failure"]["failoverSafe"] is True


def test_timed_out_run_is_classified(sandbox: ShimSandbox) -> None:
    harness = sandbox.install_harness("codex")
    harness.write_text(
        "#!/bin/sh\n"
        f"printf '%s\\n' {shlex.quote(F2_OPENCODE_TOKEN_PLAN)}\n"
        "exec python3 -c 'import time; time.sleep(3)'\n",
        encoding="utf-8",
    )
    harness.chmod(0o755)

    completed = sandbox.run(
        "codex",
        [str(sandbox.prompt())],
        env=sandbox.environment(PITWALL_AGENTS_TIMEOUT_SECS="1"),
    )

    assert completed.returncode == 124, completed.stderr
    document = result_document(single_run(sandbox))
    assert document["status"] == "timed_out"
    assert document["failure"]["kind"] == "quota"


def test_succeeded_result_has_no_failure_member(sandbox: ShimSandbox) -> None:
    sandbox.install_harness("codex")

    completed = sandbox.run("codex", [str(sandbox.prompt())], env=sandbox.environment())

    assert completed.returncode == 0, completed.stderr
    document = result_document(single_run(sandbox))
    assert document["status"] == "succeeded"
    assert "failure" not in document


def test_unrecordable_failure_keeps_the_result_and_notes_it(sandbox: ShimSandbox) -> None:
    env = sandbox.environment(FAKE_STDOUT=F1_CODEX, FAKE_EXIT="1")
    sandbox.install_harness("codex")
    # A file where the rest store's directory belongs makes the record attempt raise
    # OSError; the dispatch must still finish with its ordinary result.
    rest_directory = state_root(env) / "rests"
    rest_directory.parent.mkdir(parents=True, exist_ok=True)
    rest_directory.write_text("not a directory\n", encoding="utf-8")

    completed = sandbox.run("codex", [str(sandbox.prompt())], env=env)

    assert completed.returncode == 1, completed.stderr
    assert b"codex-shim: note: could not record the failure class:" in completed.stderr
    document = result_document(single_run(sandbox))
    assert document["status"] == "failed"
    assert "failure" not in document
    validate_result(document)


def test_failure_member_schema_rejects_extra_keys() -> None:
    failure = {
        "kind": "quota",
        "source": "output",
        "resetsAt": None,
        "evidence": QUOTA_EVIDENCE,
        "failoverSafe": True,
        "rest": None,
    }
    document = {**valid_result(), "failure": {**failure, "extra": True}}
    with pytest.raises(ResultError):
        validate_result(document)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.Draft202012Validator(
            read_resource_json("schemas/dispatch-result.schema.json")
        ).validate(document)
