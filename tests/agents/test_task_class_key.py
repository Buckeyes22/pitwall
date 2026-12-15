"""Optional taskClass on workflow tasks and queue tasks (F5)."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from pitwall.agents.outcome_labels import TASK_CLASSES
from pitwall.agents.profiles_resolve import TASK_CLASS_ENV_VAR
from pitwall.agents.queue_cli import _SETTABLE
from pitwall.agents.queue_runner import _task_launch_env, run_queue
from pitwall.agents.queue_store import QueueCorruptError, QueueError, QueueStore, queue_directory
from pitwall.agents.scheduler import AttemptOutcome, _ProductionRunner
from pitwall.agents.workflow import WorkflowError
from tests.agents.test_queue_runner import queue_task
from tests.agents.test_workflow import make_registry, minimal_task, validate

ROOT = Path(__file__).resolve().parents[2]
SCHEMA = ROOT / "src/pitwall/agents/resources/schemas/workflow.schema.json"
QUEUED_AT = "2026-12-15T00:00:00Z"


def _workflow(task: dict[str, Any]) -> dict[str, Any]:
    return {"schemaVersion": 1, "name": "smoke", "tasks": {"repair": task}}


def _child(tmp_path: Path, task: dict[str, Any], parent: dict[str, str]) -> dict[str, str]:
    runner = _ProductionRunner(make_registry(), parent)
    return runner._child_env(
        task,
        parent,
        "00000000-0000-4000-8000-000000000001",
        "wf-1",
        "repair",
        1,
        repo_root=tmp_path,
    )


def _repo(path: Path) -> Path:
    path.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(path)], check=True)
    subprocess.run(["git", "-C", str(path), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(path), "config", "user.name", "Test"], check=True)
    (path / "seed.txt").write_text("seed\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(path), "add", "seed.txt"], check=True)
    subprocess.run(["git", "-C", str(path), "commit", "-qm", "seed"], check=True)
    return path


def _store(tmp_path: Path) -> QueueStore:
    env = {
        "PITWALL_AGENTS_STATE_HOME": str(tmp_path / "state"),
        "HOME": str(tmp_path / "home"),
        "PATH": os.environ.get("PATH", ""),
    }
    return QueueStore(env, _repo(tmp_path / "repo"))


def test_schema_enum_matches_the_outcome_label_classes() -> None:
    schema = json.loads(SCHEMA.read_text(encoding="utf-8"))
    assert schema["$defs"]["task"]["properties"]["taskClass"]["enum"] == list(TASK_CLASSES)


def test_workflow_accepts_a_known_class_and_omits_an_unset_one(tmp_path: Path) -> None:
    kept, _warnings = validate(
        _workflow(minimal_task(taskClass="code-repair")),
        tmp_path=tmp_path,
        registry=make_registry(),
    )
    assert kept["tasks"]["repair"]["taskClass"] == "code-repair"

    omitted, _warnings = validate(
        _workflow(minimal_task()), tmp_path=tmp_path, registry=make_registry()
    )
    assert "taskClass" not in omitted["tasks"]["repair"]


@pytest.mark.parametrize("value", ["not-a-class", 1, None])
def test_workflow_refuses_an_unknown_task_class(tmp_path: Path, value: object) -> None:
    with pytest.raises(WorkflowError, match=r"tasks\.repair\.taskClass must be one of"):
        validate(
            _workflow(minimal_task(taskClass=value)),
            tmp_path=tmp_path,
            registry=make_registry(),
        )


def test_workflow_still_refuses_an_unknown_task_key(tmp_path: Path) -> None:
    with pytest.raises(WorkflowError, match="unknown fields: extra"):
        validate(
            _workflow({**minimal_task(), "extra": True}),
            tmp_path=tmp_path,
            registry=make_registry(),
        )


def test_unset_workflow_class_leaves_the_child_environment_unchanged(tmp_path: Path) -> None:
    task = {
        "route": {"provider": "opencode", "model": "test/model-1"},
        "mode": "read",
        "timeoutSeconds": 60,
    }
    inherited = {"HOME": str(tmp_path / "home"), TASK_CLASS_ENV_VAR: "extraction", "PATH": "/bin"}
    child = _child(tmp_path, task, inherited)
    assert child[TASK_CLASS_ENV_VAR] == "extraction"

    bare = {"HOME": str(tmp_path / "home"), "PATH": "/bin"}
    assert TASK_CLASS_ENV_VAR not in _child(tmp_path, task, bare)


def test_workflow_class_overrides_an_inherited_value(tmp_path: Path) -> None:
    task = {
        "route": {"provider": "opencode", "model": "test/model-1"},
        "mode": "read",
        "timeoutSeconds": 60,
        "taskClass": "code-repair",
    }
    parent = {"HOME": str(tmp_path / "home"), TASK_CLASS_ENV_VAR: "extraction", "PATH": "/bin"}
    assert _child(tmp_path, task, parent)[TASK_CLASS_ENV_VAR] == "code-repair"


def test_queue_add_and_set_accept_a_known_class(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.add([{"title": "one", "taskClass": "code-repair"}])
    assert store.read()["tasks"][0]["taskClass"] == "code-repair"

    store.set("T-001", taskClass="extraction")
    assert store.read()["tasks"][0]["taskClass"] == "extraction"
    assert "taskClass" in _SETTABLE


def test_queue_without_a_class_stores_no_key(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.add([{"title": "one"}])
    assert "taskClass" not in store.read()["tasks"][0]


@pytest.mark.parametrize("value", ["not-a-class", 1, None])
def test_queue_add_and_set_refuse_an_unknown_class(tmp_path: Path, value: object) -> None:
    store = _store(tmp_path)
    with pytest.raises(QueueError, match=r"T-001\.taskClass must be one of"):
        store.add([{"title": "one", "taskClass": value}])
    store.add([{"title": "one"}])
    with pytest.raises(QueueError, match=r"T-001\.taskClass must be one of"):
        store.set("T-001", taskClass=value)


def test_a_hand_edited_class_is_refused_on_load(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.add([{"title": "one", "taskClass": "code-repair"}])
    document = json.loads(store.path.read_text(encoding="utf-8"))
    document["tasks"][0]["taskClass"] = "not-a-class"
    store.path.write_text(json.dumps(document), encoding="utf-8")
    with pytest.raises(QueueCorruptError, match=r"task T-001\.taskClass must be one of"):
        store.read()


def test_unset_queue_class_leaves_the_launch_environment_unchanged() -> None:
    parent = {"HOME": "/tmp/queue-home", TASK_CLASS_ENV_VAR: "extraction", "PATH": "/bin"}
    bare = _task_launch_env(parent, queue_id="q123", task_id="T-001", queued_at=QUEUED_AT)
    unset = _task_launch_env(
        parent,
        queue_id="q123",
        task_id="T-001",
        queued_at=QUEUED_AT,
        task={"id": "T-001", "title": "one"},
    )
    assert unset == bare
    assert unset[TASK_CLASS_ENV_VAR] == "extraction"

    no_inherit = {"HOME": "/tmp/queue-home", "PATH": "/bin"}
    launched = _task_launch_env(
        no_inherit, queue_id="q123", task_id="T-001", queued_at=QUEUED_AT, task={"id": "T-001"}
    )
    assert TASK_CLASS_ENV_VAR not in launched


def test_queue_class_overrides_an_inherited_launch_value() -> None:
    parent = {"HOME": "/tmp/queue-home", TASK_CLASS_ENV_VAR: "extraction"}
    launched = _task_launch_env(
        parent,
        queue_id="q123",
        task_id="T-001",
        queued_at=QUEUED_AT,
        task={"taskClass": "tool-use"},
    )
    assert launched[TASK_CLASS_ENV_VAR] == "tool-use"


def _capture(env: dict[str, str], repo: Path, **task: object) -> dict[str, str]:
    store = QueueStore(env, repo)
    store.add([queue_task(title="check class", mode="read", **task)])
    seen: list[dict[str, str]] = []

    class CaptureEnvRunner:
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
            seen.append(dict(run_env))
            return AttemptOutcome(dispatch_id, "succeeded", 0)

    result = run_queue(env, repo, runner=CaptureEnvRunner(), max_concurrency=1)
    assert result["tasks"]["T-001"]["state"] == "succeeded"
    assert len(seen) == 1
    return seen[0]


def test_a_queue_run_propagates_task_class_and_leaves_an_unset_class_alone(tmp_path: Path) -> None:
    repo = _repo(tmp_path / "repo")
    env = {
        "PITWALL_AGENTS_STATE_HOME": str(tmp_path / "state"),
        "HOME": str(tmp_path / "home"),
        "PATH": os.environ.get("PATH", ""),
        TASK_CLASS_ENV_VAR: "extraction",
    }
    unset = _capture(env, repo)
    assert unset[TASK_CLASS_ENV_VAR] == "extraction"
    assert unset["PITWALL_AGENTS_QUEUE_TASK_ID"] == "T-001"
    assert unset["PITWALL_AGENTS_QUEUE_ID"] == queue_directory(env, repo).name[:12]

    other = _repo(tmp_path / "other")
    forced = _capture(env, other, taskClass="code-repair")
    assert forced[TASK_CLASS_ENV_VAR] == "code-repair"
