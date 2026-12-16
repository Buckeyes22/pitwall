"""A queue task may name a route group and fail over to its next free member (T22).

The stored record keeps ``{"group": "<name>"}``; each scheduling pass rewrites
only the workflow definition, giving non-resting members first chance. A
failover-safe quota, rate or credit failure can hand the task to another subject.
"""

from __future__ import annotations

import json
import os
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from pitwall.agents import rests
from pitwall.agents.queue_runner import _normalize_queue, _runtime_config, run_queue
from pitwall.agents.queue_store import QueueError, queue_directory
from pitwall.agents.registry import load_registry
from pitwall.agents.scheduler import AttemptOutcome
from tests.agents.profiles_fixture import write_profiles
from tests.agents.test_queue_runner import QueueFixture, queue_task

GROUP = {"group": "g"}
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
        "PITWALL_AGENTS_PROFILES": str(tmp_path / "pitwall.toml"),
    }
    return QueueFixture(tmp_path, repo, env)


def configure(fixture: QueueFixture, models: dict[str, Any], groups: dict[str, Any]) -> None:
    write_profiles(
        Path(fixture.env["PITWALL_AGENTS_PROFILES"]), {"models": models, "groups": groups}
    )


def default_profiles(fixture: QueueFixture) -> None:
    configure(
        fixture,
        {
            "a": {"model": "alpha/model-a", "harness": "opencode"},
            "b": {"model": "beta/model-b", "harness": "opencode"},
        },
        {"g": {"members": ["a", "b"]}},
    )


def subject_of(fixture: QueueFixture, model: str) -> str:
    return rests.subject_for(
        harness="opencode",
        model=model,
        endpoint=None,
        env=fixture.env,
        home=Path(fixture.env["HOME"]),
    )


def write_rest(env: dict[str, str], subject: str, kind: str = "quota") -> None:
    """Leave a rest for a subject the way a failed dispatch does."""

    now = datetime.now(UTC)
    rest = rests.Rest(
        subject=subject,
        kind=kind,
        until=now + timedelta(hours=1),
        until_source="ladder",
        rung=0,
        failures=1,
        dispatch_id="dispatch-0",
        harness="opencode",
        route=None,
        evidence="out of quota",
        set_at=now,
    )
    path = rests.rest_path(env, subject)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(rest.to_dict()), encoding="utf-8")


def rest_member(fixture: QueueFixture, model: str) -> None:
    write_rest(fixture.env, subject_of(fixture, model))


class ScriptedRunner:
    """A runner that reports scripted failures and records each route it is given."""

    def __init__(self, directory: Path, script: list[dict[str, Any]]) -> None:
        self.directory = directory
        self.script = script
        self.calls: list[dict[str, Any]] = []

    def __call__(
        self,
        task_id: str,
        task_value: Any,
        prompt: bytes,
        attempt: int,
        dispatch_id: str,
        workflow_id: str,
        workflow_dir: Path,
        env: dict[str, str],
        repo_root: Path,
    ) -> AttemptOutcome:
        self.calls.append({"task": task_id, "route": dict(task_value["route"])})
        step = self.script[min(len(self.calls) - 1, len(self.script) - 1)]
        if step.get("kind") is None:
            return AttemptOutcome(dispatch_id, "succeeded", 0)
        if step["kind"] in rests.RESTING_KINDS and step.get("subject") is not None:
            write_rest(env, step["subject"], step["kind"])
        failure: dict[str, Any] = {
            "kind": step["kind"],
            "failoverSafe": step.get("failoverSafe", True),
        }
        if step.get("subject") is not None:
            failure["rest"] = {"until": step.get("until", UNTIL), "subject": step["subject"]}
        result = self.directory / f"{dispatch_id}.json"
        if step.get("marker"):
            (repo_root / "marker").write_text("retained")
        result.write_text(
            json.dumps(
                {
                    "failure": failure,
                    "dispatchId": dispatch_id,
                    "status": "failed" if step.get("marker") else "preflight_failed",
                }
            ),
            encoding="utf-8",
        )
        return AttemptOutcome(
            dispatch_id,
            str(step.get("status", "failed")),
            int(step.get("exitCode", 1)),
            result_path=str(result),
        )


def success() -> dict[str, Any]:
    return {"kind": None}


def limited(kind: str, *, failover_safe: bool = True, subject: str | None = None) -> dict[str, Any]:
    return {"kind": kind, "failoverSafe": failover_safe, "subject": subject}


def preflight_failed(kind: str, *, subject: str | None = None) -> dict[str, Any]:
    """A route-down attempt whose failure also names a non-limit kind."""

    return {
        "kind": kind,
        "failoverSafe": True,
        "subject": subject,
        "status": "preflight_failed",
        "exitCode": 78,
    }


def run(
    fixture: QueueFixture, script: list[dict[str, Any]]
) -> tuple[dict[str, Any], ScriptedRunner]:
    directory = fixture.root / "results"
    directory.mkdir(exist_ok=True)
    runner = ScriptedRunner(directory, script)
    return run_queue(fixture.env, fixture.repo, runner=runner, max_concurrency=1), runner


def events(fixture: QueueFixture) -> list[dict[str, Any]]:
    path = queue_directory(fixture.env, fixture.repo) / "events.jsonl"
    if not path.exists():
        return []
    return [
        json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()
    ]


# -- queue add validation -----------------------------------------------------


def test_add_accepts_a_configured_group(fixture: QueueFixture) -> None:
    default_profiles(fixture)

    fixture.store.add([queue_task(title="grouped", route=GROUP)])

    task = fixture.store.read()["tasks"][0]
    assert task["route"] == GROUP


def test_add_rejects_an_unknown_group(fixture: QueueFixture) -> None:
    default_profiles(fixture)

    with pytest.raises(QueueError, match="unknown route group 'ghost'"):
        fixture.store.add([queue_task(route={"group": "ghost"})])


def test_add_rejects_an_empty_group_name(fixture: QueueFixture) -> None:
    default_profiles(fixture)

    with pytest.raises(QueueError, match="non-empty group name"):
        fixture.store.add([queue_task(route={"group": "  "})])


def test_add_rejects_extra_group_keys(fixture: QueueFixture) -> None:
    default_profiles(fixture)

    with pytest.raises(QueueError, match="only a group name"):
        fixture.store.add([queue_task(route={"group": "g", "provider": "opencode", "model": "x"})])


# -- member choice in the definition -----------------------------------------


def test_definition_picks_the_first_member_when_none_rest(fixture: QueueFixture) -> None:
    default_profiles(fixture)
    fixture.store.add([queue_task(title="grouped", mode="read", route=GROUP)])

    result, runner = run(fixture, [success()])

    assert result["tasks"]["T-001"]["state"] == "succeeded", result
    assert runner.calls[0]["route"] == {
        "name": "a",
        "provider": "opencode",
        "model": "alpha/model-a",
    }


def test_definition_skips_a_resting_first_member(fixture: QueueFixture) -> None:
    default_profiles(fixture)
    rest_member(fixture, "alpha/model-a")
    fixture.store.add([queue_task(title="grouped", mode="read", route=GROUP)])

    result, runner = run(fixture, [success()])

    assert result["tasks"]["T-001"]["state"] == "succeeded", result
    assert runner.calls[0]["route"]["name"] == "b"


def test_definition_skips_an_unresolvable_member(fixture: QueueFixture) -> None:
    configure(
        fixture,
        {
            "a": {
                "model": "alpha/model-a",
                "harness": "opencode",
                "expiresAt": "2020-01-01T00:00:00Z",
            },
            "b": {"model": "beta/model-b", "harness": "opencode"},
        },
        {"g": {"members": ["a", "b"]}},
    )
    fixture.store.add([queue_task(title="grouped", mode="read", route=GROUP)])

    result, runner = run(fixture, [success()])

    assert result["tasks"]["T-001"]["state"] == "succeeded", result
    assert runner.calls[0]["route"]["name"] == "b"


def test_all_members_resting_schedules_first_configured_member(fixture: QueueFixture) -> None:
    default_profiles(fixture)
    rest_member(fixture, "alpha/model-a")
    rest_member(fixture, "beta/model-b")
    fixture.store.add([queue_task(title="grouped", mode="read", route=GROUP)])

    result, runner = run(fixture, [success()])

    task = result["tasks"]["T-001"]
    assert task["state"] == "succeeded", result
    assert "parkReason" not in task
    assert [call["route"]["name"] for call in runner.calls] == ["a"]
    assert [event for event in events(fixture) if event["event"] == "task.failed_over"] == []


# -- failover on a safe limit failure ----------------------------------------


def test_safe_limit_failure_fails_over_to_the_next_member(fixture: QueueFixture) -> None:
    default_profiles(fixture)
    fixture.store.add([queue_task(title="grouped", mode="read", route=GROUP)])

    result, runner = run(
        fixture,
        [
            limited("quota", subject=subject_of(fixture, "alpha/model-a")),
            success(),
        ],
    )

    task = result["tasks"]["T-001"]
    assert task["state"] == "succeeded", result
    assert task["route"] == GROUP
    assert "parkReason" not in task
    assert [attempt["status"] for attempt in task["attempts"]] == ["superseded", "succeeded"]
    assert task["attempts"][0]["resultPath"]
    assert [call["route"]["name"] for call in runner.calls] == ["a", "b"]
    failed_over = [event for event in events(fixture) if event["event"] == "task.failed_over"]
    assert [event["data"] for event in failed_over] == [
        {"group": "g", "kind": "quota", "restUntil": UNTIL}
    ]


def test_unsafe_limit_failure_still_parks(fixture: QueueFixture) -> None:
    default_profiles(fixture)
    fixture.store.add([queue_task(title="grouped", mode="read", route=GROUP)])

    result, runner = run(
        fixture,
        [
            limited("quota", failover_safe=False, subject=subject_of(fixture, "alpha/model-a")),
            success(),
        ],
    )

    task = result["tasks"]["T-001"]
    assert task["state"] == "parked", result
    assert task["parkReason"] == "route_down"
    assert task["attempts"][-1]["status"] == "failed"
    assert [call["route"]["name"] for call in runner.calls] == ["a"]
    assert [event for event in events(fixture) if event["event"] == "task.failed_over"] == []


def test_failover_tries_resting_member_but_excludes_all_failed_subjects(
    fixture: QueueFixture,
) -> None:
    # The third route shares a's subject; the queue must neither retry a nor use its alias.
    configure(
        fixture,
        {
            "a": {"model": "alpha/model-a", "harness": "opencode"},
            "b": {"model": "beta/model-b", "harness": "opencode"},
            "alias-a": {"model": "alpha/model-a", "harness": "opencode"},
        },
        {"g": {"members": ["a", "b", "alias-a"]}},
    )
    rest_member(fixture, "beta/model-b")
    fixture.store.add([queue_task(title="grouped", mode="read", route=GROUP)])

    result, runner = run(
        fixture,
        [
            limited("rate", subject=subject_of(fixture, "alpha/model-a")),
            limited("rate", subject=subject_of(fixture, "beta/model-b")),
            success(),
        ],
    )

    task = result["tasks"]["T-001"]
    assert task["state"] == "parked", result
    assert task["parkReason"] == "route_down"
    assert [attempt["status"] for attempt in task["attempts"]] == ["superseded", "failed"]
    assert [call["route"]["name"] for call in runner.calls] == ["a", "b"]
    assert len([event for event in events(fixture) if event["event"] == "task.failed_over"]) == 1


@pytest.mark.parametrize("kind", ["auth", "other", "restricted"])
def test_non_limit_failure_never_fails_over(fixture: QueueFixture, kind: str) -> None:
    default_profiles(fixture)
    fixture.store.add([queue_task(title="grouped", mode="read", route=GROUP)])

    result, runner = run(
        fixture,
        [limited(kind, subject=subject_of(fixture, "alpha/model-a")), success()],
    )

    task = result["tasks"]["T-001"]
    assert task["state"] == "failed", result
    assert "parkReason" not in task
    assert [call["route"]["name"] for call in runner.calls] == ["a"]
    assert [event for event in events(fixture) if event["event"] == "task.failed_over"] == []


def test_non_group_task_parks_exactly_as_before(fixture: QueueFixture) -> None:
    default_profiles(fixture)
    fixture.store.add([queue_task(title="plain route", mode="read")])

    result, _runner = run(fixture, [limited("quota")])

    task = result["tasks"]["T-001"]
    assert task["state"] == "parked", result
    assert task["parkReason"] == "route_down"
    assert "quota" in task["parkDetail"]


def test_dependents_stay_held_while_the_task_fails_over(fixture: QueueFixture) -> None:
    default_profiles(fixture)
    fixture.store.add(
        [
            queue_task(title="grouped", mode="read", route=GROUP),
            queue_task(title="dependent", mode="read", dependsOn=["T-001"], state="held"),
        ]
    )

    result, runner = run(
        fixture,
        [
            limited("credit", subject=subject_of(fixture, "alpha/model-a")),
            success(),
        ],
    )

    assert result["tasks"]["T-001"]["state"] == "succeeded", result
    dependent = result["tasks"]["T-002"]
    assert dependent["state"] == "held", result
    assert [call["route"]["name"] for call in runner.calls] == ["a", "b"]


@pytest.mark.parametrize("kind", ["auth", "other", "restricted"])
def test_non_limit_route_down_failure_parks_like_a_plain_route(
    fixture: QueueFixture, kind: str
) -> None:
    """A non-limit kind is not failover-safe even when the attempt reads route_down."""

    default_profiles(fixture)
    fixture.store.add(
        [
            queue_task(title="plain route", mode="read"),
            queue_task(title="grouped", mode="read", route=GROUP),
        ]
    )

    result, runner = run(
        fixture,
        [
            preflight_failed(kind, subject=subject_of(fixture, "alpha/model-a")),
            preflight_failed(kind, subject=subject_of(fixture, "alpha/model-a")),
            success(),
        ],
    )

    plain = result["tasks"]["T-001"]
    grouped = result["tasks"]["T-002"]
    assert plain["state"] == grouped["state"] == "parked", result
    assert plain["parkReason"] == grouped["parkReason"] == "route_down"
    assert plain["parkDetail"] == grouped["parkDetail"]
    assert f"[{kind}" in grouped["parkDetail"]
    assert grouped["attempts"][-1]["status"] == "preflight_failed"
    # ``restricted`` is a resting kind, so the rest left by the plain task makes
    # the grouped dispatch start on the second member.
    first_grouped_member = "b" if kind == "restricted" else "a"
    assert [call["route"].get("name") for call in runner.calls] == [None, first_grouped_member]
    assert [event for event in events(fixture) if event["event"] == "task.failed_over"] == []


@pytest.mark.parametrize("state", ["running", "waiting_for_answer"])
def test_live_attempt_keeps_the_definition_it_was_dispatched_with(
    fixture: QueueFixture, state: str
) -> None:
    """The scheduling pass never chooses a member again for an in-flight attempt."""

    default_profiles(fixture)
    fixture.store.add([queue_task(title="in flight", mode="read", route=GROUP, state=state)])

    store = fixture.store
    normalized, _snapshots = _normalize_queue(
        store, fixture.repo, store.read(), _runtime_config(store, None), load_registry()
    )

    definition = normalized["tasks"]["T-001"]
    assert definition["route"] == {"provider": "opencode", "model": "inactive/queue-task"}
    saved = store.read()["tasks"][0]
    assert saved["state"] == state
    assert saved["route"] == GROUP
    assert "parkReason" not in saved


def test_failover_uses_each_members_login_directory(fixture: QueueFixture) -> None:
    models = {
        name: {
            "model": "gpt-6.2-sol",
            "harness": "codex",
            "env": {"CODEX_HOME": str(fixture.root / name)},
        }
        for name in ("a", "b")
    }
    configure(fixture, models, {"g": {"members": ["a", "b"]}})
    fixture.store.add([queue_task(title="grouped", mode="read", route=GROUP)])
    subject = rests.subject_for(
        harness="codex",
        model="gpt-6.2-sol",
        endpoint=None,
        env={**fixture.env, "CODEX_HOME": str(fixture.root / "a")},
        home=Path(fixture.env["HOME"]),
    )

    result, runner = run(fixture, [limited("quota", subject=subject), success()])

    assert result["tasks"]["T-001"]["state"] == "succeeded", result
    assert [call["route"]["name"] for call in runner.calls] == ["a", "b"]


def test_shared_read_cannot_reuse_old_safe_flag(fixture: QueueFixture):
    default_profiles(fixture)
    fixture.store.add([queue_task(title="grouped", mode="read", route=GROUP)])
    result, runner = run(
        fixture,
        [
            {**limited("quota", subject=subject_of(fixture, "alpha/model-a")), "marker": True},
            success(),
        ],
    )
    assert result["tasks"]["T-001"]["state"] == "parked"
    assert len(runner.calls) == 1
    assert (fixture.store.repo_root / "marker").read_text() == "retained"


def test_queue_selects_only_the_bound_answer(fixture: QueueFixture):
    from pitwall.agents.group_result import selected_artifact

    default_profiles(fixture)
    binary = fixture.root / "fake"
    binary.write_text("#!/bin/sh\nprintf 'selected answer\\n'\n")
    binary.chmod(0o700)
    fixture.env["OPENCODE_BIN"] = str(binary)
    fixture.store.add([queue_task(title="grouped", mode="read", route=GROUP)])
    result = run_queue(fixture.env, fixture.repo, max_concurrency=1)
    task = result["tasks"]["T-001"]
    assert task["state"] == "succeeded", task
    path = Path(task["groupResultPath"])
    answer = selected_artifact(path)
    assert answer and answer.read_text().strip() == "selected answer"
    from pitwall.agents.board_api import _queue
    from pitwall.agents.result import inspect_decision

    assert inspect_decision(answer.parent) == "usable"
    assert _queue(fixture.env, fixture.repo)["tasks"][0]["decision"] == "usable"
    answer.write_text("wrong")
    assert _queue(fixture.env, fixture.repo)["tasks"][0]["decision"] == "awaiting-review"
    assert selected_artifact(path) is None
