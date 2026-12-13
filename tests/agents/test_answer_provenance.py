"""An answer call says whether it wrote the answer, and echoes the caller's nonce."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from pitwall.agents import project_control
from pitwall.agents.managed_channel import answer_once, answer_once_reporting
from pitwall.agents.mcp_tools import PROJECT_CONTROL_TOOL
from pitwall.agents.run_store import RunStore, atomic_write_json
from tests.agents.test_project_control import acquire, call
from tests.agents.test_project_control import control as control

NONCE = "0123456789abcdef" * 2


def asking_run(tmp_path: Path, dispatch_id: str, *, deadline_s: int = 600) -> RunStore:
    env = {"PITWALL_AGENTS_STATE_HOME": str(tmp_path)}
    run = RunStore.create(env, dispatch_id)
    atomic_write_json(run.path / "run.json", {"dispatchId": dispatch_id, "state": "running"})
    run.mailbox().write_ask(
        blocked_on="destructive",
        question="Delete the old module?",
        options=[{"id": "delete", "text": "Delete it"}, {"id": "keep", "text": "Keep it"}],
        default="delete",
        deadline_s=deadline_s,
    )
    return run


@pytest.fixture
def env(tmp_path):
    return {"PITWALL_AGENTS_STATE_HOME": str(tmp_path)}


DISPATCH = "6f1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"


def test_a_fresh_answer_is_this_calls_write_and_keeps_its_note(tmp_path, env):
    asking_run(tmp_path, DISPATCH)
    answer, created = answer_once_reporting(env, DISPATCH, "0001", "keep", note=NONCE)
    assert created is True
    assert answer["note"] == NONCE and answer["answered_by"] == "orchestrator"


def test_an_existing_same_choice_answer_is_not_this_calls_write(tmp_path, env):
    asking_run(tmp_path, DISPATCH)
    answer_once(env, DISPATCH, "0001", "keep", answered_by="operator")
    answer, created = answer_once_reporting(env, DISPATCH, "0001", "keep", note=NONCE)
    assert created is False
    assert answer.get("note") != NONCE


def test_an_orchestrator_labelled_outside_answer_is_not_this_calls_write(tmp_path, env):
    asking_run(tmp_path, DISPATCH)
    answer_once(env, DISPATCH, "0001", "keep", note="f" * 32)
    _, created = answer_once_reporting(env, DISPATCH, "0001", "keep", note=NONCE)
    assert created is False


def test_a_retry_finds_its_own_earlier_write_by_its_note(tmp_path, env):
    asking_run(tmp_path, DISPATCH)
    answer_once_reporting(env, DISPATCH, "0001", "keep", note=NONCE)
    answer, created = answer_once_reporting(env, DISPATCH, "0001", "keep", note=NONCE)
    assert created is True and answer["note"] == NONCE


def test_a_default_that_won_the_deadline_is_not_this_calls_write(tmp_path, env):
    run = asking_run(tmp_path, DISPATCH, deadline_s=1)
    ask = run.mailbox().get_ask("0001")
    ask["created_at"] = "2000-01-01T00:00:00Z"
    atomic_write_json(run.path / "mailbox" / "asks" / "0001.json", ask)
    answer, created = answer_once_reporting(env, DISPATCH, "0001", "keep", note=NONCE)
    assert created is False and answer["answered_by"] == "default"


def test_project_control_advertises_and_reports_answer_provenance(control, monkeypatch):
    tool, _ = control
    assert call(tool, "status")["answer_provenance_versions"] == [1]
    assert "nonce" in PROJECT_CONTROL_TOOL["inputSchema"]["properties"]
    acquire(tool)
    call(tool, "dispatch", request={"route": "a", "prompt": "build"})
    seen: list[Any] = []

    def reporting(*args, **kwargs):
        seen.append(kwargs.get("note"))
        return {"choice": "keep", "note": kwargs.get("note")}, False

    monkeypatch.setattr(project_control, "answer_once_reporting", reporting)
    first = call(
        tool,
        "answer",
        key="answer-1",
        launch_key="build-1",
        ask_id="0001",
        choice="keep",
        nonce=NONCE,
    )
    assert first["created"] is False and first["nonce"] == NONCE and seen == [NONCE]
    # A replay returns the stored receipt; a different nonce on the same key conflicts.
    assert (
        call(
            tool,
            "answer",
            key="answer-1",
            launch_key="build-1",
            ask_id="0001",
            choice="keep",
            nonce=NONCE,
        )
        == first
    )
    with pytest.raises(project_control.ToolError, match="conflict"):
        call(
            tool,
            "answer",
            key="answer-1",
            launch_key="build-1",
            ask_id="0001",
            choice="keep",
            nonce="a" * 32,
        )
    with pytest.raises(project_control.ToolError, match="nonce"):
        call(
            tool,
            "answer",
            key="answer-2",
            launch_key="build-1",
            ask_id="0001",
            choice="keep",
            nonce="NOT-HEX",
        )
