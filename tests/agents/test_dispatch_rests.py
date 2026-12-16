"""Dispatch reports recorded rests and updates them after a real attempt."""

from __future__ import annotations

import json
import shlex
import subprocess
import uuid
from collections.abc import Iterator, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import jsonschema
import pytest

from pitwall.agents import dispatch, rests
from pitwall.agents.failure import Failure, classify_text
from pitwall.agents.paths import state_root
from pitwall.agents.resources import read_resource_json
from pitwall.agents.result import ResultError, validate_result
from tests.agents.shim_test_support import SHIMS, ShimSandbox
from tests.agents.test_failure import F1_CODEX, F2_OPENCODE_TOKEN_PLAN
from tests.agents.test_result import valid_result

QUOTA_EVIDENCE = "You've hit your usage limit."
CREDIT_EVIDENCE = "Your credit balance is too low to access the API"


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


def test_active_rest_is_advisory_and_harness_exit_is_preserved(sandbox: ShimSandbox) -> None:
    env = sandbox.environment(FAKE_STDOUT="harness ran\n", FAKE_EXIT="7")
    sandbox.install_harness("codex")
    subject = write_rest(sandbox, minutes=60)
    rest = rests.read_rest(env, subject)
    assert rest is not None

    completed = sandbox.run("codex", [str(sandbox.prompt()), "-m", "gpt-6.3-astra"], env=env)

    assert completed.returncode == 7, completed.stderr
    assert b"harness ran" in completed.stdout
    note = (
        f"codex-shim: note: {subject} reported running out (quota) until {rest.until.isoformat()}; "
        "source: reported. Dispatching anyway because this model was requested."
    )
    assert completed.stderr.decode().splitlines().count(note) == 1
    run = single_run(sandbox)
    document = result_document(run)
    assert document["status"] == "failed"
    assert document["failure"]["source"] == "output"
    validate_result(document)
    names = [event["event"] for event in events(run)]
    assert "dispatch.preflight_failed" not in names
    assert "dispatch.started" in names
    decision, error = dispatch.read_decision(run)
    assert error is None and decision is not None
    assert "refusal" not in decision
    trace = decision["trace"]
    assert trace["abstained"] is None
    assert trace["chosen"]["model"] == "gpt-6.3-astra"
    (candidate,) = trace["candidates"]
    assert candidate["skipReasons"] == []
    assert QUOTA_EVIDENCE in candidate["rest"]["reason"]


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


def test_success_clears_an_active_rest_set_before_launch(sandbox: ShimSandbox) -> None:
    env = sandbox.environment()
    subject = write_rest(sandbox, minutes=60)
    assert rests.active_rest(env, subject, now=datetime.now(UTC)) is not None
    sandbox.install_harness("codex")

    completed = sandbox.run("codex", [str(sandbox.prompt())], env=env)

    assert completed.returncode == 0, completed.stderr
    assert result_document(single_run(sandbox))["status"] == "succeeded"
    assert not rests.rest_path(env, subject).exists()


def test_success_preserves_an_active_rest_set_during_the_attempt(
    sandbox: ShimSandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = sandbox.environment()
    subject = write_rest(sandbox, minutes=60)
    sandbox.install_harness("codex")
    finish_attempt = dispatch._LegacyDispatch._failure_member

    def record_concurrent_failure(attempt: dispatch._LegacyDispatch, state: str) -> dict | None:
        started = datetime.fromisoformat(attempt.started_at)
        failure_time = started + timedelta(seconds=2)
        rest = rests.record_failure(
            env,
            subject,
            Failure("quota", failure_time + timedelta(hours=2), QUOTA_EVIDENCE),
            now=failure_time,
            started_at=started + timedelta(seconds=1),
            dispatch_id="later-failure",
            harness="codex",
            route=None,
        )
        assert rest is not None and rest.set_at > started
        return finish_attempt(attempt, state)

    monkeypatch.setattr(dispatch._LegacyDispatch, "_failure_member", record_concurrent_failure)
    completed = dispatch.dispatch_legacy("codex", [str(sandbox.prompt())], environ=env)

    assert completed == 0
    assert result_document(single_run(sandbox))["status"] == "succeeded"
    rest = rests.read_rest(env, subject)
    assert rest is not None and rest.dispatch_id == "later-failure"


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


def test_shared_read_quota_is_not_failover_safe(sandbox: ShimSandbox) -> None:
    env = sandbox.environment(FAKE_STDOUT=F1_CODEX, FAKE_EXIT="1")
    sandbox.install_harness("codex")

    completed = sandbox.run("codex", [str(sandbox.prompt()), "--routing-task-mode=read"], env=env)

    assert completed.returncode == 1, completed.stderr
    document = result_document(single_run(sandbox))
    assert document["workspace"]["mode"] == "shared"
    assert document["failure"]["failoverSafe"] is False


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


def git_repository(sandbox: ShimSandbox) -> Path:
    """A committed git repository to dispatch an isolated write task from."""
    repository = sandbox.root / "repository"
    repository.mkdir()
    for argv in (
        ["git", "init", "-q", "-b", "main"],
        ["git", "config", "user.email", "tests@example.com"],
        ["git", "config", "user.name", "Rest Tests"],
    ):
        subprocess.run(argv, cwd=repository, check=True)
    (repository / "base.txt").write_text("base\n", encoding="utf-8")
    subprocess.run(["git", "add", "base.txt"], cwd=repository, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "initial"], cwd=repository, check=True)
    return repository


def run_isolated_write(
    sandbox: ShimSandbox, repository: Path, env: Mapping[str, str]
) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        [
            "/bin/bash",
            str(SHIMS["codex"]),
            str(sandbox.prompt()),
            "--routing-workspace=isolated",
            "--routing-task-mode=write",
        ],
        cwd=repository,
        capture_output=True,
        env=env,
        check=False,
    )


def install_commit_harness(sandbox: ShimSandbox, *, commit_file: bool) -> None:
    """A codex harness that commits, then reports a quota failure."""
    harness = sandbox.install_harness("codex")
    if commit_file:
        commit = "printf 'committed\\n' > committed.txt\ngit add committed.txt\n"
        commit += "git commit -q -m 'harness commit'"
    else:
        commit = "git commit -q --allow-empty -m 'harness commit'"
    harness.write_text(
        f"#!/bin/sh\n{commit}\nprintf '%s\\n' {shlex.quote(F1_CODEX)}\nexit 1\n",
        encoding="utf-8",
    )
    harness.chmod(0o755)


def test_shared_read_credit_is_not_failover_safe(sandbox: ShimSandbox) -> None:
    env = sandbox.environment(FAKE_STDOUT=CREDIT_EVIDENCE, FAKE_EXIT="1")
    sandbox.install_harness("codex")

    completed = sandbox.run("codex", [str(sandbox.prompt()), "--routing-task-mode=read"], env=env)

    assert completed.returncode == 1, completed.stderr
    failure = result_document(single_run(sandbox))["failure"]
    assert failure["kind"] == "credit"
    assert failure["source"] == "output"
    assert failure["failoverSafe"] is False


def test_isolated_write_without_external_effect_proof_is_unsafe(sandbox: ShimSandbox) -> None:
    repository = git_repository(sandbox)
    env = sandbox.environment(FAKE_STDOUT=F1_CODEX, FAKE_EXIT="1")
    sandbox.install_harness("codex")

    completed = run_isolated_write(sandbox, repository, env)

    assert completed.returncode == 1, completed.stderr
    document = result_document(single_run(sandbox))
    assert document["workspace"]["mode"] == "isolated"
    assert document["failure"]["kind"] == "quota"
    assert document["failure"]["failoverSafe"] is False


def test_isolated_write_task_that_leaves_a_file_is_not_failover_safe(
    sandbox: ShimSandbox,
) -> None:
    repository = git_repository(sandbox)
    env = sandbox.environment(
        FAKE_STDOUT=F1_CODEX, FAKE_EXIT="1", FAKE_WRITE_RELATIVE="partial.txt"
    )
    sandbox.install_harness("codex")

    completed = run_isolated_write(sandbox, repository, env)

    assert completed.returncode == 1, completed.stderr
    document = result_document(single_run(sandbox))
    assert document["workspace"]["mode"] == "isolated"
    assert document["failure"]["failoverSafe"] is False


def test_isolated_write_task_that_commits_a_file_is_not_failover_safe(
    sandbox: ShimSandbox,
) -> None:
    repository = git_repository(sandbox)
    env = sandbox.environment()
    install_commit_harness(sandbox, commit_file=True)

    completed = run_isolated_write(sandbox, repository, env)

    assert completed.returncode == 1, completed.stderr
    document = result_document(single_run(sandbox))
    assert document["failure"]["kind"] == "quota"
    assert document["failure"]["failoverSafe"] is False


def test_isolated_write_task_that_only_commits_is_not_failover_safe(
    sandbox: ShimSandbox,
) -> None:
    """A commit is enough to make the attempt unsafe, even with a clean working tree."""
    repository = git_repository(sandbox)
    env = sandbox.environment()
    install_commit_harness(sandbox, commit_file=False)

    completed = run_isolated_write(sandbox, repository, env)

    assert completed.returncode == 1, completed.stderr
    document = result_document(single_run(sandbox))
    assert document["failure"]["kind"] == "quota"
    assert document["failure"]["failoverSafe"] is False


def test_stated_reset_time_is_recorded_iso(sandbox: ShimSandbox) -> None:
    reset = (datetime.now(UTC) + timedelta(days=1)).replace(microsecond=0)
    text = f"usage limit, resets at {reset.strftime('%Y-%m-%dT%H:%M:%SZ')}"
    env = sandbox.environment(FAKE_STDOUT=text, FAKE_EXIT="1")
    sandbox.install_harness("codex")

    completed = sandbox.run("codex", [str(sandbox.prompt())], env=env)

    assert completed.returncode == 1, completed.stderr
    failure = result_document(single_run(sandbox))["failure"]
    assert failure["kind"] == "quota"
    assert failure["resetsAt"] == reset.isoformat()


def test_f1_reset_time_matches_the_classifier(sandbox: ShimSandbox) -> None:
    env = sandbox.environment(FAKE_STDOUT=F1_CODEX, FAKE_EXIT="1")
    sandbox.install_harness("codex")

    completed = sandbox.run("codex", [str(sandbox.prompt())], env=env)

    assert completed.returncode == 1, completed.stderr
    failure = result_document(single_run(sandbox))["failure"]
    expected = classify_text(F1_CODEX, now=datetime.now(UTC)).resets_at
    assert failure["resetsAt"] == (expected.isoformat() if expected is not None else None)


def test_unstated_reset_time_is_null(sandbox: ShimSandbox) -> None:
    env = sandbox.environment(FAKE_STDOUT=QUOTA_EVIDENCE, FAKE_EXIT="1")
    sandbox.install_harness("codex")

    completed = sandbox.run("codex", [str(sandbox.prompt())], env=env)

    assert completed.returncode == 1, completed.stderr
    failure = result_document(single_run(sandbox))["failure"]
    assert failure["kind"] == "quota"
    assert failure["resetsAt"] is None


def test_route_rest_records_the_route_and_endpoint_subject(sandbox: ShimSandbox) -> None:
    models = {
        "glimmer": {
            "model": "meta-models/Muse-Glimmer-30B",
            "endpoint": {"baseUrl": "http://gpu-1:8000/v1", "apiKeyEnv": "GLIMMER_API_KEY"},
        }
    }
    sandbox.write_routes(
        {
            "schemaVersion": 1,
            "defaults": {"harness": "opencode", "endpointHarness": "qwen"},
            "models": models,
        }
    )
    sandbox.install_harness("qwen")
    env = sandbox.environment(FAKE_STDOUT=F1_CODEX, FAKE_EXIT="1", GLIMMER_API_KEY="sk-test")

    completed = sandbox.run_route(["glimmer", str(sandbox.prompt())], env=env)

    assert completed.returncode == 1, completed.stderr
    run = single_run(sandbox)
    document = result_document(run)
    assert document["failure"]["kind"] == "quota"
    entry = models["glimmer"]
    route = SimpleNamespace(name="glimmer", entry=entry)
    subject = rests.subject_for(
        harness="qwen",
        model=entry["model"],
        endpoint=rests.endpoint_name(route),
        env=env,
        home=sandbox.home,
    )
    assert subject == "endpoint-glimmer"
    stored = json.loads(rests.rest_path(env, subject).read_text(encoding="utf-8"))
    assert stored["route"] == "glimmer"
    assert stored["subject"] == subject
    assert stored["dispatchId"] == document["dispatchId"] == run.name


def test_opencode_model_folds_into_the_rest_subject(sandbox: ShimSandbox) -> None:
    sandbox.install_harness("opencode")
    env = sandbox.environment(FAKE_STDOUT=F1_CODEX, FAKE_EXIT="1")

    completed = sandbox.run("opencode", ["acme/widget", str(sandbox.prompt())], env=env)

    assert completed.returncode == 1, completed.stderr
    run = single_run(sandbox)
    subject = "opencode-acme"
    stored = json.loads(rests.rest_path(env, subject).read_text(encoding="utf-8"))
    assert stored["subject"] == subject
    assert stored["dispatchId"] == result_document(run)["dispatchId"]


def test_value_error_while_classifying_keeps_the_result(
    sandbox: ShimSandbox, capsys: pytest.CaptureFixture[str]
) -> None:
    env = sandbox.environment(FAKE_STDOUT=F1_CODEX, FAKE_EXIT="1")
    sandbox.install_harness("codex")

    with mock.patch.object(dispatch, "classify_run", side_effect=ValueError("boom")):
        code = dispatch.dispatch_legacy("codex", [str(sandbox.prompt())], environ=env)

    assert code == 1
    assert "could not record the failure class: boom" in capsys.readouterr().err
    document = result_document(single_run(sandbox))
    assert document["status"] == "failed"
    assert "failure" not in document
    validate_result(document)
