"""Quota, rate and credit failures park a queue task as route down (T20c).

A real attempt that ran out of quota left ``failed`` and blocked its dependents
for good; the attempt's ``result.json`` carries the classified failure, so the
runner parks instead. These tests use the same queue fixture and fake runners
as ``test_queue_parking`` and ``test_queue_rest_refusal``.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from pitwall.agents.decisions import _rest_timestamp, open_decisions, park
from pitwall.agents.queue_cli import _handle_explain
from pitwall.agents.queue_runner import (
    _failure_rest_until,
    _park_detail,
    _park_reason,
    run_queue,
)
from pitwall.agents.run_store import utc_now
from pitwall.agents.scheduler import AttemptOutcome
from tests.agents.test_queue_runner import QueueFixture, queue_task

UNTIL = "2026-12-10T07:27:00+00:00"


@pytest.fixture
def fixture(tmp_path: Path) -> QueueFixture:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
    (repo / "seed.txt").write_text("seed\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "seed.txt"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "seed"], check=True)
    env = {
        "PITWALL_AGENTS_STATE_HOME": str(tmp_path / "state"),
        "HOME": str(tmp_path / "home"),
        "PATH": os.environ.get("PATH", ""),
    }
    return QueueFixture(tmp_path, repo, env)


def write_result(path: Path, document: Any) -> Path:
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


def attempt_record(result_path: Path, *, stderr: Path | None = None) -> dict[str, Any]:
    attempt: dict[str, Any] = {
        "status": "failed",
        "exitCode": 1,
        "resultPath": str(result_path),
    }
    if stderr is not None:
        attempt["stderrPath"] = str(stderr)
    return {"id": "task-1", "attempts": [attempt]}


def quota_result(directory: Path, *, stderr: Path | None = None) -> dict[str, Any]:
    result = directory / "result.json"
    write_result(
        result,
        {
            "failure": {
                "kind": "quota",
                "resetsAt": UNTIL,
                "failoverSafe": True,
                "rest": {"until": UNTIL, "subject": "codex-0123456789ab"},
            }
        },
    )
    return attempt_record(result, stderr=stderr)


@pytest.mark.parametrize("kind", ["quota", "rate", "credit"])
def test_quota_rate_and_credit_park_as_route_down(tmp_path: Path, kind: str) -> None:
    result = write_result(tmp_path / "result.json", {"failure": {"kind": kind}})
    record = attempt_record(result)

    assert _park_reason(record, "failed", None) == "route_down"


def test_quota_park_detail_names_kind_and_rest(tmp_path: Path) -> None:
    stderr = tmp_path / "stderr.log"
    stderr.write_text("boom: out of quota\n", encoding="utf-8")
    record = quota_result(tmp_path, stderr=stderr)

    detail = _park_detail(
        "route_down", record, task_id="task-1", env={}, repo_root=tmp_path, failure=None
    )

    assert detail.startswith(f"attempt ended failed (exit 1) [quota; rests until {UNTIL}]")
    assert "boom: out of quota" in detail


def test_park_detail_prefers_failure_evidence_over_stderr(tmp_path: Path) -> None:
    stderr = tmp_path / "stderr.log"
    stderr.write_text(
        "2026-12-07T22:14:13Z ERROR rmcp::transport::worker: worker quit with fatal\n",
        encoding="utf-8",
    )
    result = write_result(
        tmp_path / "result.json",
        {
            "failure": {
                "kind": "quota",
                "rest": {"until": UNTIL},
                "evidence": "429 rate limit exceeded for route codex-0123456789ab\nsecond line",
            }
        },
    )
    record = attempt_record(result, stderr=stderr)

    detail = _park_detail(
        "route_down", record, task_id="task-1", env={}, repo_root=tmp_path, failure=None
    )

    assert detail == (
        f"attempt ended failed (exit 1) [quota; rests until {UNTIL}]: "
        "429 rate limit exceeded for route codex-0123456789ab"
    )
    assert "rmcp::transport" not in detail


@pytest.mark.parametrize("evidence", [None, ""], ids=["absent", "empty"])
def test_park_detail_without_evidence_keeps_stderr_tail(
    tmp_path: Path, evidence: str | None
) -> None:
    stderr = tmp_path / "stderr.log"
    stderr.write_text("boom: out of quota\n", encoding="utf-8")
    failure: dict[str, Any] = {"kind": "quota", "rest": {"until": UNTIL}}
    if evidence is not None:
        failure["evidence"] = evidence
    result = write_result(tmp_path / "result.json", {"failure": failure})
    record = attempt_record(result, stderr=stderr)

    detail = _park_detail(
        "route_down", record, task_id="task-1", env={}, repo_root=tmp_path, failure=None
    )

    assert detail == (
        f"attempt ended failed (exit 1) [quota; rests until {UNTIL}]: boom: out of quota"
    )


def test_park_detail_without_rest_omits_rests_until(tmp_path: Path) -> None:
    result = write_result(tmp_path / "result.json", {"failure": {"kind": "credit"}})
    record = attempt_record(result)

    detail = _park_detail(
        "route_down", record, task_id="task-1", env={}, repo_root=tmp_path, failure=None
    )

    assert detail == "attempt ended failed (exit 1) [credit]"


def test_park_detail_without_failure_is_unchanged(tmp_path: Path) -> None:
    stderr = tmp_path / "stderr.log"
    stderr.write_text("plain failure\n", encoding="utf-8")
    record = attempt_record(tmp_path / "missing.json", stderr=stderr)

    detail = _park_detail(
        "route_down", record, task_id="task-1", env={}, repo_root=tmp_path, failure=None
    )

    assert detail == "attempt ended failed (exit 1): plain failure"


def test_preflight_park_detail_includes_result_failure(tmp_path: Path) -> None:
    record = quota_result(tmp_path)
    record["attempts"][0].update({"status": "preflight_failed", "exitCode": 69})

    detail = _park_detail(
        "route_down", record, task_id="task-1", env={}, repo_root=tmp_path, failure=None
    )

    assert detail == (f"attempt ended preflight_failed (exit 69) [quota; rests until {UNTIL}]")


@pytest.mark.parametrize("kind", ["auth", "other", "restricted"])
def test_auth_other_and_restricted_do_not_park(tmp_path: Path, kind: str) -> None:
    result = write_result(tmp_path / "result.json", {"failure": {"kind": kind}})
    record = attempt_record(result)

    assert _park_reason(record, "failed", None) is None


def test_missing_result_file_does_not_park(tmp_path: Path) -> None:
    assert _park_reason(attempt_record(tmp_path / "absent.json"), "failed", None) is None


def test_attempt_without_result_path_does_not_park() -> None:
    record: dict[str, Any] = {"id": "task-1", "attempts": [{"status": "failed", "exitCode": 1}]}

    assert _park_reason(record, "failed", None) is None


def test_invalid_json_does_not_raise_and_does_not_park(tmp_path: Path) -> None:
    result = tmp_path / "result.json"
    result.write_text("{not json", encoding="utf-8")

    assert _park_reason(attempt_record(result), "failed", None) is None


def test_json_array_does_not_raise_and_does_not_park(tmp_path: Path) -> None:
    result = write_result(tmp_path / "result.json", ["quota"])

    assert _park_reason(attempt_record(result), "failed", None) is None


@pytest.mark.parametrize(
    "document",
    [
        {"failure": {"message": "no kind here"}},
        {"failure": "quota"},
        {"failure": None},
        {"status": "failed"},
    ],
    ids=["kindless", "failure-not-object", "failure-null", "no-failure"],
)
def test_failure_without_kind_does_not_park(tmp_path: Path, document: Any) -> None:
    result = write_result(tmp_path / "result.json", document)

    assert _park_reason(attempt_record(result), "failed", None) is None


class QuotaRunner:
    """A runner whose attempt ends failed, leaving a quota result.json behind."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.calls: list[str] = []

    def __call__(
        self,
        task_id,
        task_value,
        prompt,
        attempt,
        dispatch_id,
        workflow_id,
        workflow_dir,
        env,
        repo_root,
    ):
        self.calls.append(task_id)
        result = write_result(
            self.directory / f"{dispatch_id}.json",
            {"failure": {"kind": "quota", "rest": {"until": UNTIL}}},
        )
        return AttemptOutcome(dispatch_id, "failed", 1, result_path=str(result))


def test_quota_failure_parks_and_dependent_becomes_held(fixture: QueueFixture) -> None:
    fixture.store.add(
        [
            queue_task(title="out of quota", mode="read"),
            queue_task(title="dependent", mode="read", dependsOn=["T-001"]),
        ]
    )

    runner = QuotaRunner(fixture.root / "results")
    runner.directory.mkdir()
    result = run_queue(fixture.env, fixture.repo, runner=runner)

    parked = result["tasks"]["T-001"]
    assert parked["state"] == "parked", result
    assert parked["parkReason"] == "route_down"
    assert "quota" in parked["parkDetail"]
    assert UNTIL in parked["parkDetail"]
    dependent = result["tasks"]["T-002"]
    assert dependent["state"] == "held", result
    assert runner.calls == ["T-001"]


def test_route_down_question_names_the_rest_timestamp(fixture: QueueFixture) -> None:
    fixture.store.add([queue_task(title="resting task")])
    fixture.store.edit(
        lambda state: park(
            state,
            "T-001",
            "route_down",
            detail=f"attempt ended failed (exit 1) [quota; rests until {UNTIL}]",
        )
    )

    decision = open_decisions(fixture.store.read(), now=utc_now())[0]

    assert f"resting until {UNTIL}" in decision.question
    assert decision.question.endswith("retry after that, or cancel?")


@pytest.mark.parametrize(
    "detail",
    [
        f"attempt ended failed (exit 1) [quota; rests until {UNTIL}]: some stderr text",
        f"attempt ended failed (exit 1) [quota; rests until {UNTIL}]",
    ],
    ids=["stderr-tail", "bracket-directly-after-timestamp"],
)
def test_route_down_question_stops_at_the_closing_bracket(
    fixture: QueueFixture, detail: str
) -> None:
    fixture.store.add([queue_task(title="resting task")])
    fixture.store.edit(lambda state: park(state, "T-001", "route_down", detail=detail))

    decision = open_decisions(fixture.store.read(), now=utc_now())[0]

    assert f"resting until {UNTIL};" in decision.question
    assert "]" not in decision.question
    assert decision.question.endswith("retry after that, or cancel?")


def test_route_down_question_without_rest_keeps_old_sentence(fixture: QueueFixture) -> None:
    fixture.store.add([queue_task(title="down task")])
    fixture.store.edit(lambda state: park(state, "T-001", "route_down", detail="resting: (quota)"))

    decision = open_decisions(fixture.store.read(), now=utc_now())[0]

    assert decision.question == "The route is down for down task (T-001); retry?"


def test_route_down_recommendation_prefers_fix_route(fixture: QueueFixture) -> None:
    fixture.store.add(
        [queue_task(title="resting task", fixRoute={"provider": "p", "model": "stronger"})]
    )
    fixture.store.edit(lambda state: park(state, "T-001", "route_down", detail="down"))

    decision = open_decisions(fixture.store.read(), now=utc_now())[0]

    assert decision.recommendation.startswith("retry_stronger_route")
    assert decision.options == ("retry", "cancel")


def test_route_down_recommendation_without_fix_route_is_retry(fixture: QueueFixture) -> None:
    fixture.store.add([queue_task(title="resting task")])
    fixture.store.edit(lambda state: park(state, "T-001", "route_down", detail="down"))

    decision = open_decisions(fixture.store.read(), now=utc_now())[0]

    assert decision.recommendation.startswith("retry")


def _failed_task(fixture: QueueFixture, result_path: Path | None) -> None:
    fixture.store.add([queue_task(title="failed task", mode="read")])
    attempt: dict[str, Any] = {"status": "failed", "exitCode": 1}
    if result_path is not None:
        attempt["resultPath"] = str(result_path)
    fixture.store.set("T-001", state="failed", attempts=[attempt])


def test_explain_names_failure_kind_and_rest(
    fixture: QueueFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    result = write_result(
        fixture.root / "result.json", {"failure": {"kind": "quota", "rest": {"until": UNTIL}}}
    )
    _failed_task(fixture, result)

    assert _handle_explain(SimpleNamespace(task_id="T-001"), fixture.env, fixture.repo) == 0

    assert capsys.readouterr().out.strip() == f"task is failed: quota; rests until {UNTIL}"


def test_explain_without_failure_information_prints_plain_line(
    fixture: QueueFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    _failed_task(fixture, fixture.root / "absent.json")

    assert _handle_explain(SimpleNamespace(task_id="T-001"), fixture.env, fixture.repo) == 0

    assert capsys.readouterr().out.strip() == "task is failed"


def test_park_detail_with_empty_rest_omits_rests_until(tmp_path: Path) -> None:
    result = write_result(
        tmp_path / "result.json", {"failure": {"kind": "quota", "rest": {"until": ""}}}
    )

    detail = _park_detail(
        "route_down",
        attempt_record(result),
        task_id="task-1",
        env={},
        repo_root=tmp_path,
        failure=None,
    )

    assert detail == "attempt ended failed (exit 1) [quota]"
    assert "rests until" not in detail


def test_explain_with_empty_rest_omits_rests_until(
    fixture: QueueFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    result = write_result(
        fixture.root / "result.json", {"failure": {"kind": "quota", "rest": {"until": ""}}}
    )
    _failed_task(fixture, result)

    assert _handle_explain(SimpleNamespace(task_id="T-001"), fixture.env, fixture.repo) == 0

    assert capsys.readouterr().out.strip() == "task is failed: quota"


def test_explain_with_empty_kind_prints_plain_line(
    fixture: QueueFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    result = write_result(fixture.root / "result.json", {"failure": {"kind": ""}})
    _failed_task(fixture, result)

    assert _handle_explain(SimpleNamespace(task_id="T-001"), fixture.env, fixture.repo) == 0

    assert capsys.readouterr().out.strip() == "task is failed"


class EmptyKindRunner:
    """A runner whose attempt ends failed, leaving an empty-kind result.json behind."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory

    def __call__(
        self,
        task_id,
        task_value,
        prompt,
        attempt,
        dispatch_id,
        workflow_id,
        workflow_dir,
        env,
        repo_root,
    ):
        result = write_result(self.directory / f"{dispatch_id}.json", {"failure": {"kind": ""}})
        return AttemptOutcome(dispatch_id, "failed", 1, result_path=str(result))


def test_empty_kind_failure_stays_failed(fixture: QueueFixture) -> None:
    fixture.store.add([queue_task(title="empty kind", mode="read")])
    runner = EmptyKindRunner(fixture.root / "results")
    runner.directory.mkdir()

    result = run_queue(fixture.env, fixture.repo, runner=runner)

    task = result["tasks"]["T-001"]
    assert task["state"] == "failed", result
    assert "parkReason" not in task


def test_park_detail_strips_evidence_whitespace(tmp_path: Path) -> None:
    result = write_result(
        tmp_path / "result.json",
        {
            "failure": {
                "kind": "quota",
                "rest": {"until": UNTIL},
                "evidence": "   quota hit   \nsecond line",
            }
        },
    )

    detail = _park_detail(
        "route_down",
        attempt_record(result),
        task_id="task-1",
        env={},
        repo_root=tmp_path,
        failure=None,
    )

    assert detail == f"attempt ended failed (exit 1) [quota; rests until {UNTIL}]: quota hit"


@pytest.mark.parametrize(
    "detail",
    [
        f"rests until {UNTIL}; more",
        f"rests until {UNTIL} more text",
        f"rests until {UNTIL}]",
    ],
    ids=["semicolon", "space", "closing-bracket"],
)
def test_rest_timestamp_stops_at_each_terminator(detail: str) -> None:
    assert _rest_timestamp(detail) == UNTIL


def test_failure_rest_until_treats_empty_string_as_missing() -> None:
    assert _failure_rest_until({"rest": {"until": ""}}) is None


def test_failure_rest_until_keeps_a_timestamp() -> None:
    assert _failure_rest_until({"rest": {"until": UNTIL}}) == UNTIL
