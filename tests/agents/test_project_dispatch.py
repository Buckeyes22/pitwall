"""Inert authenticated-session doubles with actual local process identity."""

from __future__ import annotations

import os
import threading
from dataclasses import replace

import pytest

from pitwall.agents import project_control
from pitwall.agents.mcp_server import ToolError
from pitwall.agents.pids import process_identity
from pitwall.agents.project_control import ProjectControl, digest
from pitwall.agents.project_dispatch import ProjectDispatchPrincipal, issue
from tests.agents.test_project_control import Orchestrator, acquire, call


@pytest.fixture
def scoped(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    launches = []

    def launch(env, request):
        launches.append(request.dispatch_id)
        (tmp_path / "state" / "launches" / request.dispatch_id).mkdir(parents=True)
        return {"dispatch_id": request.dispatch_id}

    monkeypatch.setattr(project_control, "start_dispatch", launch)
    control = ProjectControl({"PITWALL_AGENTS_STATE_HOME": str(tmp_path / "state")}, Orchestrator())
    acquire(control)
    scope = {"include_paths": ["example.py"], "exclude_paths": [], "max_changed_files": 1}
    intent = {
        "mission_id": "mission-A",
        "run_id": "project-a",
        "project_id": "A",
        "binding_hash": "a" * 64,
        "scope": scope,
        "action_key": "build-1",
        "action": {"kind": "builder", "issuer_role": "orchestrator-A", "issuer_epoch": 1},
        "request": {"route": "fixture", "prompt": "inert build", "task_mode": "write"},
        "session_ref": "owner-1",
        "decision_ref": "decision-A",
        "decision_hash": "d" * 64,
    }
    principal = ProjectDispatchPrincipal(
        "inert-orchestrator",
        1,
        "orchestrator-A",
        "inert-session",
        os.getpid(),
        process_identity(os.getpid()),
        "A",
        "project-a",
        "a" * 64,
        digest(scope),
    )
    request = {
        "intent": intent,
        "issuer": {"subject_key": principal.subject_key, "generation": 1, "role": principal.role},
    }
    lookup = {
        "controller_id": "project-a",
        "binding_hash": "a" * 64,
        "key": "build-1",
        "request_hash": digest(intent),
    }
    return control, principal, request, lookup, launches


def prepare(scoped):
    control, principal, request, lookup, launches = scoped
    return call(control, "prepare_dispatch", request=request)


def issue_once(scoped, *, principal=None, cancel=None):
    control, actual, request, lookup, launches = scoped
    return issue(
        control, lambda: principal or actual, lookup, cancel or threading.Event(), lambda _: None
    )


def test_durable_receipt_replay_and_restart_without_duplicate(scoped):
    control, principal, request, lookup, launches = scoped
    prepare(scoped)
    first = issue_once(scoped)
    fresh = ProjectControl(control.env, Orchestrator())
    assert issue(fresh, lambda: principal, lookup, threading.Event(), lambda _: None) == first
    assert (
        call(fresh, "dispatch_receipt", request={"request_hash": lookup["request_hash"]}) == first
    )
    assert launches == [first["receipt"]["dispatch_id"]]
    assert first["receipt"]["issuer"]["process_id"] == os.getpid()
    assert call(fresh, "acquire", owner="owner-2")["epoch"] == 2
    assert (
        call(
            fresh,
            "dispatch_receipt",
            owner="owner-2",
            epoch=2,
            request={"request_hash": lookup["request_hash"]},
        )
        == first
    )
    with pytest.raises(ToolError, match="cannot substitute"):
        call(
            fresh,
            "dispatch",
            owner="owner-2",
            epoch=2,
            key="other",
            request={"route": "fixture", "prompt": "controller"},
        )


@pytest.mark.parametrize(
    "fault", ["subject", "generation", "role", "project", "scope", "binding", "process", "unbound"]
)
def test_rejects_substitution_and_foreign_authenticated_identity(scoped, fault):
    control, principal, request, lookup, launches = scoped
    prepare(scoped)
    changes = {
        "subject": {"subject_key": "controller"},
        "generation": {"generation": 2},
        "role": {"role": "controller"},
        "project": {"project_id": "B"},
        "scope": {"scope_hash": "b" * 64},
        "binding": {"binding_hash": "b" * 64},
        "process": {"process_started_at": "stale"},
    }
    with pytest.raises(ToolError):
        if fault == "unbound":
            issue(control, None, lookup, threading.Event(), lambda _: None)
        else:
            issue_once(scoped, principal=replace(principal, **changes[fault]))
    assert launches == []


def test_stale_epoch_cannot_issue_new_effect(scoped):
    control, principal, request, lookup, launches = scoped
    prepare(scoped)
    call(control, "acquire", owner="owner-2")
    with pytest.raises(ToolError, match="stale"):
        issue_once(scoped)
    assert launches == []


def test_interrupted_reserved_launch_is_unknown_and_never_relaunched(scoped, monkeypatch):
    control, principal, request, lookup, launches = scoped
    prepare(scoped)

    def crash(*args):
        raise RuntimeError("inert launch interruption")

    monkeypatch.setattr(project_control, "start_dispatch", crash)
    with pytest.raises(RuntimeError):
        issue_once(scoped)
    first = call(control, "dispatch_receipt", request={"request_hash": lookup["request_hash"]})
    assert first["status"] == "admitted"
    assert issue_once(scoped) == first
    assert call(control, "observe")["event"] == "unknown"
    assert launches == []


@pytest.mark.parametrize("before_prepare", [False, True])
def test_cancel_fences_delayed_issuer_across_restart(scoped, before_prepare):
    control, principal, request, lookup, launches = scoped
    if not before_prepare:
        prepare(scoped)
    assert call(control, "cancel_dispatch", request={"request_hash": lookup["request_hash"]}) == {
        "status": "cancelled"
    }
    if before_prepare:
        assert prepare(scoped) == {"status": "cancelled"}
    fresh = ProjectControl(control.env, Orchestrator())
    with pytest.raises(ToolError):
        issue(fresh, lambda: principal, lookup, threading.Event(), lambda _: None)
    assert call(fresh, "dispatch_receipt", request={"request_hash": lookup["request_hash"]}) == {
        "status": "cancelled"
    }
    assert launches == []


def test_cancel_after_reservation_retains_original_child_for_stop(scoped):
    control, principal, request, lookup, launches = scoped
    prepare(scoped)
    first = issue_once(scoped)
    assert (
        call(control, "cancel_dispatch", request={"request_hash": lookup["request_hash"]}) == first
    )
    assert len(launches) == 1


def test_host_identity_session_exposes_only_scoped_tool(scoped):
    import io

    from pitwall.agents.mcp_tools import build_server

    control, principal, request, lookup, launches = scoped
    env = {**control.env, "PITWALL_AGENTS_PROJECT_CONTROL": "1"}
    bound = build_server(env, io.BytesIO(), io.BytesIO(), project_identity=lambda: principal)
    assert set(bound._visible()) == {"project_dispatch"}
    unbound = build_server(env, io.BytesIO(), io.BytesIO())
    assert "project_dispatch" not in unbound._visible()


@pytest.mark.parametrize("field", ["spend_binding", "spend_policy_sha256", "spend_receipt"])
def test_unsupported_spending_intent_cannot_launch(scoped, field):
    _, _, request, _, launches = scoped
    request["intent"][field] = "fixture"
    with pytest.raises(ToolError, match="spending owner"):
        prepare(scoped)
    assert launches == []


@pytest.mark.parametrize(
    "name", ["PITWALL_NATIVE_SPENDING_POLICY", "PITWALL_NATIVE_SPENDING_SHA256"]
)
def test_unsupported_spending_policy_cannot_fall_back_to_unmanaged_launch(name):
    with pytest.raises(ToolError, match="spending owner"):
        ProjectControl({name: "fixture"}, Orchestrator())


def test_issuer_never_exposes_specialist_tools(scoped):
    import io

    from pitwall.agents.mcp_server import CHANNEL_DISPATCH_ENV
    from pitwall.agents.mcp_tools import build_server

    control, principal, *_ = scoped
    env = {
        **control.env,
        "PITWALL_AGENTS_PROJECT_CONTROL": "1",
        CHANNEL_DISPATCH_ENV: "83ed0da0-aeb3-49ca-a3a4-413b56462064",
    }
    server = build_server(env, io.BytesIO(), io.BytesIO(), project_identity=lambda: principal)
    assert server._visible() == {}
