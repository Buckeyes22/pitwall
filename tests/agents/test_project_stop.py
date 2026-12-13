"""Fenced stop effects use disposable state; no provider calls."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from pitwall.agents import project_control, project_stop
from pitwall.agents.mailbox import Mailbox
from pitwall.agents.mcp_server import ToolError
from pitwall.agents.pids import process_identity
from pitwall.agents.process import _cleanup_proof
from pitwall.agents.project_control import ProjectControl
from pitwall.agents.run_store import atomic_write_json
from tests.agents.test_project_control import Orchestrator, call


@pytest.fixture
def stop(tmp_path, monkeypatch):
    def launch(env, request):
        run = tmp_path / "runs" / request.dispatch_id
        run.mkdir(parents=True)
        atomic_write_json(
            run / "run.json",
            {
                "dispatchId": request.dispatch_id,
                "state": "running",
                "attempt": 1,
                "harnessProcess": {"pgid": 424242, "pidStartIdentity": "linux:123"},
                "supervisor": {"pid": 424243, "pidStartIdentity": "linux:124"},
            },
        )

    monkeypatch.setattr(project_control, "start_dispatch", launch)
    tool = ProjectControl({"PITWALL_AGENTS_STATE_HOME": str(tmp_path)}, Orchestrator())
    call(tool, "acquire", epoch=0)
    admitted = call(tool, "dispatch", request={"route": "fixture", "prompt": "test"})
    args = {"key": "stop-1", "launch_key": "build-1", "dispatch_id": admitted["dispatch_id"]}
    return tool, args, tmp_path / "runs" / admitted["dispatch_id"]


def test_request_replay_and_ack_are_not_termination(stop):
    tool, args, run = stop
    first = call(tool, "stop", **args)
    assert first["stop_state"] == "requested"
    assert first["termination_confirmed"] is False
    assert call(tool, "stop", **args) == first
    assert len(Mailbox(run, args["dispatch_id"]).steers()) == 1
    Mailbox(run, args["dispatch_id"]).write_ack(first["steer_id"])
    observed = call(tool, "observe_stop", **args)
    assert observed["stop_state"] == "acknowledged"
    assert observed["termination_confirmed"] is False


@pytest.mark.parametrize(
    "changes",
    [
        {"dispatch_id": "123"},
        {"dispatch_id": "00000000-0000-4000-8000-000000000001"},
        {"launch_key": "wrong"},
        {"request": {"deadline_s": True}},
        {"request": {"deadline_s": 301}},
        {"request": {"extra": 1}},
        {"ask_id": "0001"},
    ],
)
def test_closed_correlated_admission(stop, changes):
    tool, args, run = stop
    with pytest.raises(ToolError):
        call(tool, "stop", **{**args, **changes})
    assert not (run / "mailbox").exists()


def test_conflict_and_stale_owner_write_nothing(stop):
    tool, args, run = stop
    call(tool, "stop", **args)
    with pytest.raises(ToolError, match="conflict"):
        call(tool, "stop", **args, request={"message": "different"})
    call(tool, "acquire", owner="owner-2")
    with pytest.raises(ToolError, match="stale"):
        call(tool, "stop", **{**args, "key": "stop-2"})
    assert len(Mailbox(run, args["dispatch_id"]).steers()) == 1


def test_replacement_and_stop_share_lock(stop, monkeypatch):
    tool, args, _ = stop
    entered, release = threading.Event(), threading.Event()
    original = project_stop.Mailbox.write_steer

    def write(*a, **kw):
        entered.set()
        assert release.wait(5)
        return original(*a, **kw)

    monkeypatch.setattr(project_stop.Mailbox, "write_steer", write)
    with ThreadPoolExecutor(2) as pool:
        admission = pool.submit(call, tool, "stop", **args)
        assert entered.wait(5)
        replacement = pool.submit(call, tool, "acquire", owner="owner-2")
        assert not replacement.done()
        release.set()
        assert admission.result()["stop_state"] == "requested"
        assert replacement.result()["epoch"] == 2


@pytest.mark.parametrize("published", [False, True])
def test_crash_after_reservation_never_duplicates(stop, monkeypatch, published):
    tool, args, run = stop
    original = project_stop.Mailbox.write_steer

    def crash(self, **kw):
        if published:
            original(self, **kw)
        else:
            kw["journal"]("sending", {"steer_id": "0001"})
        raise OSError("lost reply")

    monkeypatch.setattr(project_stop.Mailbox, "write_steer", crash)
    first = call(tool, "stop", **args)
    monkeypatch.setattr(project_stop.Mailbox, "write_steer", original)
    assert call(tool, "stop", **args) == first
    assert len(Mailbox(run, args["dispatch_id"]).steers()) == int(published)
    assert first["stop_state"] == ("requested" if published else "unknown")


def proof(run, dispatch):
    document = json.loads((run / "run.json").read_text())
    harness = document["harnessProcess"]
    return {
        "schemaVersion": 1,
        "dispatch_id": dispatch,
        "attempt": 1,
        "harness": harness,
        "supervisor": document["supervisor"],
        **harness,
        "termination_scope": "recorded_process_group",
        "leader_reaped": True,
        "group_absent": True,
        "known_escaped_descendants": False,
        "cleanup_method": "pidfd",
        "identity_bound_cleanup": True,
    }


@pytest.mark.parametrize(
    "change", ["missing", "identity", "attempt", "escaped", "permission", "valid"]
)
def test_only_correlated_supervisor_group_proof_confirms(stop, change):
    tool, args, run = stop
    call(tool, "stop", **args)
    receipt = proof(run, args["dispatch_id"])
    if change == "identity":
        receipt["pidStartIdentity"] = "linux:999"
    if change == "attempt":
        receipt["attempt"] = 2
    if change == "escaped":
        receipt["known_escaped_descendants"] = True
    if change == "permission":
        receipt["group_absent"] = False
    if change != "missing":
        atomic_write_json(run / "cleanup.json", receipt)
    document = json.loads((run / "run.json").read_text())
    document["state"] = "cancelled"
    atomic_write_json(run / "run.json", document)
    observed = call(tool, "observe_stop", **args)
    assert observed["termination_confirmed"] is (change == "valid")
    assert observed["stop_state"] == ("terminated" if change == "valid" else "unknown")


def test_changed_attempt_never_confirms(stop):
    tool, args, run = stop
    call(tool, "stop", **args)
    document = json.loads((run / "run.json").read_text())
    document["harnessProcess"]["pidStartIdentity"] = "linux:reused"
    atomic_write_json(run / "run.json", document)
    assert call(tool, "observe_stop", **args)["stop_state"] == "unknown"


def test_owned_disposable_process_group_proof(tmp_path):
    process = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(20)"], start_new_session=True
    )
    identity = process_identity(process.pid)
    try:
        assert _cleanup_proof(process, identity, False)["group_absent"] is False
        process.terminate()
        process.wait(timeout=5)
        assert _cleanup_proof(process, identity, False)["group_absent"] is True
        assert _cleanup_proof(process, None, False)["group_absent"] is False
        assert _cleanup_proof(process, identity, True)["group_absent"] is False
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)


def test_permission_error_never_confirms(monkeypatch):
    class Reaped:
        pid = 424242
        returncode = 0

    def denied(*args):
        raise PermissionError

    monkeypatch.setattr(os, "killpg", denied)
    assert _cleanup_proof(Reaped(), "linux:123", False)["group_absent"] is False


@pytest.mark.parametrize(
    "state_change",
    [{"attempt": 2}, {"supervisor": {"pid": 9999, "pidStartIdentity": "linux:reused"}}],
)
def test_changed_attempt_or_supervisor_never_confirms(stop, state_change):
    tool, args, run = stop
    call(tool, "stop", **args)
    atomic_write_json(run / "cleanup.json", proof(run, args["dispatch_id"]))
    document = json.loads((run / "run.json").read_text())
    document.update(state_change)
    document["state"] = "cancelled"
    atomic_write_json(run / "run.json", document)
    assert call(tool, "observe_stop", **args)["stop_state"] == "unknown"


def test_supervised_abort_emits_scoped_cleanup_proof(tmp_path):
    from pitwall.agents.process import run_process

    abort = threading.Event()
    ready = tmp_path / "ready"
    started = []
    result = run_process(
        [sys.executable, "-c", f"import time; open({str(ready)!r}, 'w').close(); time.sleep(20)"],
        env=dict(os.environ),
        stdin=None,
        stdout_path=tmp_path / "o",
        stderr_path=tmp_path / "e",
        timeout_seconds=10,
        cwd=tmp_path,
        abort_event=abort,
        abort_grace_seconds=0.2,
        terminal_stdout_fd=None,
        terminal_stderr_fd=None,
        watch=lambda: abort.set() if ready.exists() else None,
        on_start=started.append,
        capture_cleanup=True,
    )
    assert result.aborted
    assert result.cleanup["pgid"] == started[0]
    assert result.cleanup["group_absent"] is True
    assert result.cleanup["leader_reaped"] is True
    assert result.cleanup["termination_scope"] == "recorded_process_group"
    with pytest.raises(ProcessLookupError):
        os.killpg(started[0], 0)


def test_stop_schema_is_closed():
    import jsonschema

    args = {
        "operation": "stop",
        "controller_id": "fixture",
        "binding_hash": "a" * 64,
        "owner": "owner",
        "epoch": 1,
        "key": "stop",
        "launch_key": "build",
        "dispatch_id": "00000000-0000-4000-8000-000000000001",
    }
    from pitwall.agents.mcp_tools import PROJECT_CONTROL_TOOL

    schema = PROJECT_CONTROL_TOOL["inputSchema"]
    jsonschema.validate(args, schema)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({**args, "request": {"extra": 1}}, schema)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({**args, "operation": "observe_stop", "request": {}}, schema)


@pytest.mark.skipif(
    not Path("/proc/self/task").exists(), reason="Linux descendant observation contract"
)
def test_a_live_detached_descendant_is_stopped_and_the_stop_confirmed(tmp_path):
    """Qwen Code runs every shell command with setsid. When the harness is stopped, that
    command is orphaned into the guardian, which is its subreaper; the guardian stops it
    through its own unreaped child's pidfd and reaches ECHILD, so the stop is proven."""
    import time

    from pitwall.agents.pids import pid_alive
    from pitwall.agents.process import run_process

    abort = threading.Event()
    ready = tmp_path / "escaped.pid"
    child_code = "import time; time.sleep(30)"
    code = (
        "import subprocess,sys,time\n"
        + f"child=subprocess.Popen([sys.executable,'-c',{child_code!r}],start_new_session=True,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)\n"
        + f"open({str(ready)!r},'w').write(str(child.pid))\n"
        + "time.sleep(20)\n"
    )
    observed = []

    def watch():
        if ready.exists():
            pid = int(ready.read_text())
            observed.append((pid, process_identity(pid)))
            abort.set()

    started = time.monotonic()
    result = run_process(
        [sys.executable, "-c", code],
        env=dict(os.environ),
        stdin=None,
        stdout_path=tmp_path / "o",
        stderr_path=tmp_path / "e",
        timeout_seconds=10,
        cwd=tmp_path,
        abort_event=abort,
        abort_grace_seconds=0.2,
        watch=watch,
        capture_cleanup=True,
        terminal_stdout_fd=None,
        terminal_stderr_fd=None,
    )
    assert result.aborted
    assert observed
    pid, identity = observed[0]
    assert not pid_alive(pid, identity)  # stopped, not left to finish its 30 seconds
    assert time.monotonic() - started < 15
    assert result.cleanup["known_escaped_descendants"] is False
    assert result.cleanup["identity_bound_cleanup"] is True
    assert result.cleanup["group_absent"] is True


@pytest.mark.skipif(
    not Path("/proc/self/task").exists(), reason="Linux descendant observation contract"
)
def test_a_finished_detached_command_does_not_spoil_a_later_proof(tmp_path):
    """Mission L: the builder ran three shell commands, each in its own session, and finished.
    Those commands were long gone, yet the proof said a descendant had escaped, forever."""
    from pitwall.agents.process import run_process

    code = (
        "import subprocess,sys,time\n"
        "subprocess.run([sys.executable,'-c','pass'],start_new_session=True,check=True)\n"
        "time.sleep(1.5)\n"  # outlive a watch tick, as the real builder did
    )
    result = run_process(
        [sys.executable, "-c", code],
        env=dict(os.environ),
        stdin=None,
        stdout_path=tmp_path / "o",
        stderr_path=tmp_path / "e",
        timeout_seconds=10,
        cwd=tmp_path,
        watch=lambda: None,
        capture_cleanup=True,
        terminal_stdout_fd=None,
        terminal_stderr_fd=None,
    )
    assert result.exit_code == 0
    assert result.cleanup["known_escaped_descendants"] is False
    assert result.cleanup["identity_bound_cleanup"] is True
    assert result.cleanup["group_absent"] is True


def test_unsupported_tree_observation_fails_closed(monkeypatch):
    from pitwall.agents import process as process_module

    with monkeypatch.context() as patch:
        patch.setattr(process_module.Path, "is_dir", lambda self: False)
        assert process_module._escaped_descendants(os.getpid()) is True


def test_live_leader_missing_children_fails_closed(monkeypatch):
    from pitwall.agents import process as process_module

    process = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(20)"], start_new_session=True
    )
    original = Path.read_text

    def unavailable(path, *args, **kwargs):
        if str(path) == f"/proc/{process.pid}/task/{process.pid}/children":
            raise FileNotFoundError
        return original(path, *args, **kwargs)

    try:
        with monkeypatch.context() as patch:
            patch.setattr(process_module.Path, "read_text", unavailable)
            assert process_module._escaped_descendants(process.pid) is True
    finally:
        process.terminate()
        process.wait(timeout=5)


def test_ack_append_sequence_is_not_steer_identity(stop):
    tool, args, run = stop
    mailbox = Mailbox(run, args["dispatch_id"])
    earlier = mailbox.write_steer(kind="note", message="prior")
    admitted = call(tool, "stop", **args)
    mailbox.write_ack(admitted["steer_id"])
    mailbox.write_ack(earlier["steer_id"])
    assert call(tool, "observe_stop", **args)["stop_state"] == "acknowledged"
    atomic_write_json(run / "cleanup.json", proof(run, args["dispatch_id"]))
    document = json.loads((run / "run.json").read_text())
    document["state"] = "cancelled"
    atomic_write_json(run / "run.json", document)
    assert call(tool, "observe_stop", **args)["termination_confirmed"] is True


@pytest.mark.parametrize(
    "supervisor",
    [{}, {"pid": 424243, "pidStartIdentity": None}, {"pid": True, "pidStartIdentity": "linux:123"}],
)
def test_missing_supervisor_identity_never_confirms(stop, supervisor):
    tool, args, run = stop
    document = json.loads((run / "run.json").read_text())
    document["supervisor"] = supervisor
    atomic_write_json(run / "run.json", document)
    call(tool, "stop", **args)
    atomic_write_json(run / "cleanup.json", proof(run, args["dispatch_id"]))
    document["state"] = "cancelled"
    atomic_write_json(run / "run.json", document)
    assert call(tool, "observe_stop", **args)["termination_confirmed"] is False


def test_real_watcher_and_supervisor_cleanup_complete_fenced_stop(stop):
    from pitwall.agents.channel import SteerWatcher
    from pitwall.agents.dispatch import DispatchContext, Lifecycle, _write_cleanup_receipt
    from pitwall.agents.events import EventEmitter
    from pitwall.agents.process import run_process
    from pitwall.agents.run_store import RunStore

    tool, args, run = stop
    store = RunStore(run.parent.parent, args["dispatch_id"])
    emitter = EventEmitter(store, harness="fixture", model="fixture")
    lifecycle = Lifecycle(
        store,
        "fixture",
        "fixture",
        emitter,
        context=DispatchContext(args["dispatch_id"], None, None, 1, None),
    )
    lifecycle.state = "running"
    started = threading.Event()
    abort = threading.Event()
    watcher = SteerWatcher(store, EventEmitter(store, harness="fixture", model="fixture"), abort)

    def on_start(pid):
        lifecycle.record_harness(pid)
        started.set()

    def supervise():
        result = run_process(
            [sys.executable, "-c", "import time; time.sleep(20)"],
            env=dict(os.environ),
            stdin=None,
            stdout_path=run / "o",
            stderr_path=run / "e",
            timeout_seconds=10,
            cwd=run,
            abort_event=abort,
            abort_grace_seconds=0.2,
            watch=watcher,
            on_start=on_start,
            capture_cleanup=True,
            terminal_stdout_fd=None,
            terminal_stderr_fd=None,
        )
        _write_cleanup_receipt(store, lifecycle, result)
        lifecycle.transition("cancelled")
        return result

    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(supervise)
        assert started.wait(5)
        admitted = call(tool, "stop", **args, request={"deadline_s": 1})
        assert admitted["stop_state"] == "requested"
        result = future.result(timeout=15)
    assert result.aborted
    final = call(tool, "observe_stop", **args)
    assert final["termination_confirmed"] is True
    assert final["termination_scope"] == "recorded_process_group"
    with pytest.raises(ProcessLookupError):
        os.killpg(final["cleanup"]["pgid"], 0)


@pytest.mark.parametrize("has_proof", [True, False])
def test_terminal_admitted_dispatch_only_observes_cleanup(stop, has_proof):
    tool, args, run = stop
    if has_proof:
        atomic_write_json(run / "cleanup.json", proof(run, args["dispatch_id"]))
    document = json.loads((run / "run.json").read_text())
    document["state"] = "succeeded"
    atomic_write_json(run / "run.json", document)
    first = call(tool, "stop", **args)
    assert first["terminal_observation"] is True
    assert first["termination_confirmed"] is has_proof
    assert first["acknowledged"] is False
    assert not (run / "mailbox").exists()
    assert call(tool, "stop", **args) == first
    assert call(tool, "observe_stop", **args) == first


def test_stop_marker_is_reconciled_after_receipt_write_crash(stop, monkeypatch):
    tool, args, run = stop
    original = project_stop.atomic_write_json

    def fail_marker(path, document):
        if path.name == "project-stop.json":
            raise OSError("crash before resume marker")
        return original(path, document)

    monkeypatch.setattr(project_stop, "atomic_write_json", fail_marker)
    with pytest.raises(OSError):
        call(tool, "stop", **args)
    assert not (run / "project-stop.json").exists()
    monkeypatch.setattr(project_stop, "atomic_write_json", original)
    assert call(tool, "stop", **args)["stop_state"] == "requested"
    assert (run / "project-stop.json").is_file()


@pytest.mark.parametrize("admit_running", [False, True])
def test_paused_question_cleanup_and_resume_fence_use_real_process(stop, tmp_path, admit_running):
    from pitwall.agents.dispatch import (
        DispatchContext,
        Lifecycle,
        resume_legacy,
    )
    from pitwall.agents.events import EventEmitter
    from pitwall.agents.process import run_process
    from pitwall.agents.run_store import RunStore

    tool, args, run = stop
    store = RunStore(run.parent.parent, args["dispatch_id"])
    emitter = EventEmitter(store, harness="fixture", model="fixture")
    lifecycle = Lifecycle(
        store,
        "fixture",
        "fixture",
        emitter,
        context=DispatchContext(args["dispatch_id"], None, None, 1, None),
    )
    lifecycle.state = "running"
    ready = tmp_path / "pause-ready"
    first = None

    def on_start(pid):
        nonlocal first
        lifecycle.record_harness(pid)
        if admit_running:
            first = call(tool, "stop", **args)
            assert first["stop_state"] == "requested"

    result = run_process(
        [
            sys.executable,
            "-c",
            f"import time; open({str(ready)!r},'w').close(); time.sleep(.3); raise SystemExit(75)",
        ],
        env=dict(os.environ),
        stdin=None,
        stdout_path=run / "o",
        stderr_path=run / "e",
        timeout_seconds=5,
        cwd=run,
        on_start=on_start,
        capture_cleanup=True,
        terminal_stdout_fd=None,
        terminal_stderr_fd=None,
    )
    ask = store.mailbox().write_ask(
        question="Choose",
        options=[{"id": "yes", "text": "Yes"}, {"id": "no", "text": "No"}],
        default="no",
        blocked_on="choice",
        deadline_s=60,
    )
    from types import SimpleNamespace

    from pitwall.agents.dispatch import _finish_paused

    assert (
        _finish_paused(
            env={**tool.env, "HOME": str(tmp_path)},
            store=store,
            lifecycle=lifecycle,
            emitter=emitter,
            harness_id="fixture",
            request=SimpleNamespace(model="fixture"),
            process_result=result,
            wall_seconds=1,
            routing_workspace="shared",
            profile=None,
            route_spec=None,
            route_revived=False,
            receipts=False,
            worktree_metadata=None,
            workspace_result={},
        )
        == 75
    )
    admitted = call(tool, "stop", **args)
    assert admitted["terminal_observation"] is (not admit_running)
    assert admitted["termination_confirmed"] is True
    assert len(store.mailbox().steers()) == int(admit_running)
    assert store.mailbox().pending_asks()[0]["ask_id"] == ask["ask_id"]
    assert resume_legacy(args["dispatch_id"], environ=tool.env) == 1
    with pytest.raises(RuntimeError, match="stop was admitted"):
        Lifecycle.resume(
            store,
            "fixture",
            "fixture",
            emitter,
            DispatchContext(args["dispatch_id"], None, None, 2, None),
        )


@pytest.mark.parametrize("change", ["valid", "missing", "attempt", "identity", "supervisor"])
def test_running_stop_can_observe_same_attempt_paused_cleanup(stop, change):
    tool, args, run = stop
    admitted = call(tool, "stop", **args)
    assert admitted["terminal_observation"] is False
    assert admitted["stop_state"] == "requested"
    cleanup = proof(run, args["dispatch_id"])
    if change == "attempt":
        cleanup["attempt"] = 2
    if change == "identity":
        cleanup["harness"] = {**cleanup["harness"], "pidStartIdentity": "linux:other"}
    if change == "supervisor":
        cleanup["supervisor"] = {**cleanup["supervisor"], "pidStartIdentity": "linux:other"}
    if change != "missing":
        atomic_write_json(run / "cleanup.json", cleanup)
    document = json.loads((run / "run.json").read_text())
    document["state"] = "paused"
    atomic_write_json(run / "run.json", document)
    observed = call(tool, "observe_stop", **args)
    assert observed["termination_confirmed"] is (change == "valid")
    assert len(Mailbox(run, args["dispatch_id"]).steers()) == 1
    assert (run / "project-stop.json").is_file()
    assert call(tool, "stop", **args) == observed


def test_resume_is_fenced_before_controller_intent_crash_replay(stop, monkeypatch):
    from pitwall.agents.dispatch import DispatchContext, Lifecycle
    from pitwall.agents.events import EventEmitter
    from pitwall.agents.run_store import RunStore

    tool, args, run = stop
    document = json.loads((run / "run.json").read_text())
    document["state"] = "paused"
    atomic_write_json(run / "run.json", document)
    original = project_stop.atomic_write_json

    def crash_after_intent(path, document):
        original(path, document)
        if document.get("kind") == "stop":
            raise OSError("crash after controller intent")

    monkeypatch.setattr(project_stop, "atomic_write_json", crash_after_intent)
    with pytest.raises(OSError, match="controller intent"):
        call(tool, "stop", **args)
    store = RunStore(run.parent.parent, args["dispatch_id"])
    with pytest.raises(RuntimeError, match="stop was admitted"):
        Lifecycle.resume(
            store,
            "fixture",
            "fixture",
            EventEmitter(store, harness="fixture", model="fixture"),
            DispatchContext(args["dispatch_id"], None, None, 2, None),
        )
    assert json.loads((run / "run.json").read_text())["attempt"] == 1
    monkeypatch.setattr(project_stop, "atomic_write_json", original)
    observed = call(tool, "stop", **args)
    assert observed["terminal_observation"] is True
    assert observed["termination_confirmed"] is False
    assert not (run / "mailbox").exists()


@pytest.mark.parametrize("reserved", [False, True])
@pytest.mark.parametrize("has_proof", [False, True])
def test_paused_cleanup_can_confirm_without_stop_publication(
    stop, monkeypatch, reserved, has_proof
):
    tool, args, run = stop

    def pause_before_publication(self, **kw):
        if reserved:
            kw["journal"]("sending", {"steer_id": "0001"})
        document = json.loads((run / "run.json").read_text())
        document["state"] = "paused"
        atomic_write_json(run / "run.json", document)
        if has_proof:
            atomic_write_json(run / "cleanup.json", proof(run, args["dispatch_id"]))
        raise OSError("pause before publication")

    monkeypatch.setattr(project_stop.Mailbox, "write_steer", pause_before_publication)
    admitted = call(tool, "stop", **args)
    assert admitted["terminal_observation"] is False
    assert admitted["termination_confirmed"] is has_proof
    assert admitted["acknowledged"] is False
    assert not Mailbox(run, args["dispatch_id"]).steers()
    assert call(tool, "stop", **args) == admitted
    assert call(tool, "observe_stop", **args) == admitted
    assert (run / "project-stop.json").is_file()


@pytest.mark.parametrize(
    "method,identity,confirmed",
    [
        ("pidfd", "linux:123", True),
        ("darwin-audit-token", "darwin:71", False),
        ("pidfd", "darwin:71", False),
        ("darwin-audit-token", "linux:123", False),
        ("numeric-pgid", "darwin:71", False),
        ("darwin-audit-token", "ps:legacy", False),
    ],
)
def test_cleanup_backend_must_match_correlated_identity(stop, method, identity, confirmed):
    tool, args, run = stop
    document = json.loads((run / "run.json").read_text())
    document["harnessProcess"]["pidStartIdentity"] = identity
    atomic_write_json(run / "run.json", document)
    call(tool, "stop", **args)
    receipt = proof(run, args["dispatch_id"])
    receipt["cleanup_method"] = method
    atomic_write_json(run / "cleanup.json", receipt)
    document["state"] = "cancelled"
    atomic_write_json(run / "run.json", document)
    observed = call(tool, "observe_stop", **args)
    assert observed["termination_confirmed"] is confirmed


def test_detached_retained_child_never_receives_signal(monkeypatch):
    import signal

    from pitwall.agents.owned_processes import OwnedProcesses

    owned = object.__new__(OwnedProcesses)
    owned.leader = 12345
    owned.handles = {12346: (102, "linux:child")}
    owned.uncertain = owned.escaped = False
    monkeypatch.setattr(OwnedProcesses, "exited", staticmethod(lambda _: False))
    monkeypatch.setattr(
        OwnedProcesses, "metadata", staticmethod(lambda _: ("linux:child", 54321, []))
    )
    monkeypatch.setattr(
        signal,
        "pidfd_send_signal",
        lambda *_: pytest.fail("escaped child signalled"),
        raising=False,
    )
    assert owned.send(signal.SIGKILL) is False
    assert owned.escaped is True


def test_shared_caller_group_is_never_signalled(monkeypatch):
    from pitwall.agents import pids

    monkeypatch.setattr(pids.os, "getpgrp", lambda: 12345)
    monkeypatch.setattr(pids, "pid_alive", lambda *_: pytest.fail("shared group inspected"))
    assert pids.terminate_process_group(12345, "linux:original") is False


def _unrecorded_harness(run):
    document = json.loads((run / "run.json").read_text())
    harness = document.pop("harnessProcess")
    atomic_write_json(run / "run.json", document)
    return document, harness


def _record_and_finish(run, document, harness, dispatch, **changes):
    atomic_write_json(run / "run.json", {**document, "harnessProcess": harness, **changes})
    atomic_write_json(run / "cleanup.json", proof(run, dispatch))
    finished = json.loads((run / "run.json").read_text())
    atomic_write_json(run / "run.json", {**finished, "state": "cancelled"})


def test_stop_admitted_before_the_harness_starts_can_still_confirm(stop):
    tool, args, run = stop
    document, harness = _unrecorded_harness(run)
    admitted = call(tool, "stop", **args)
    assert admitted["stop_state"] == "requested"
    _record_and_finish(run, document, harness, args["dispatch_id"])
    observed = call(tool, "observe_stop", **args)
    assert observed["termination_confirmed"] is True
    assert observed["cleanup"]["harness"] == harness


def test_first_recorded_harness_is_pinned_and_a_later_change_is_refused(stop):
    tool, args, run = stop
    document, harness = _unrecorded_harness(run)
    call(tool, "stop", **args)
    atomic_write_json(run / "run.json", {**document, "harnessProcess": harness})
    assert call(tool, "observe_stop", **args)["stop_state"] == "requested"
    other = {**harness, "pidStartIdentity": "linux:other"}
    _record_and_finish(run, document, other, args["dispatch_id"])
    observed = call(tool, "observe_stop", **args)
    assert observed["termination_confirmed"] is False
    assert observed["reason"] == "recorded process identity changed"


@pytest.mark.parametrize("change", ["supervisor", "attempt"])
def test_unrecorded_harness_never_adopts_another_attempt_or_supervisor(stop, change):
    tool, args, run = stop
    document, harness = _unrecorded_harness(run)
    call(tool, "stop", **args)
    moved = (
        {"supervisor": {"pid": 9, "pidStartIdentity": "linux:9"}}
        if change == "supervisor"
        else {"attempt": 2}
    )
    _record_and_finish(run, document, harness, args["dispatch_id"], **moved)
    observed = call(tool, "observe_stop", **args)
    assert observed["termination_confirmed"] is False
    assert observed["stop_state"] == "unknown"


def _resume_paused(store, run, dispatch):
    from pitwall.agents.dispatch import DispatchContext, Lifecycle
    from pitwall.agents.events import EventEmitter

    document = json.loads((run / "run.json").read_text())
    atomic_write_json(run / "run.json", {**document, "state": "paused"})
    return Lifecycle.resume(
        store,
        "fixture",
        "fixture",
        EventEmitter(store, harness="fixture", model="fixture"),
        DispatchContext(dispatch, None, None, 2, None),
    )


def test_resume_leaves_paused_in_the_same_locked_write(stop):
    from pitwall.agents.run_store import RunStore

    tool, args, run = stop
    store = RunStore(run.parent.parent, args["dispatch_id"])
    _resume_paused(store, run, args["dispatch_id"])
    assert json.loads((run / "run.json").read_text())["state"] == "preflighting"


def test_stop_right_after_resume_reaches_the_resumed_supervisor(stop):
    """A stop in that window must steer the new attempt, not treat it as already paused."""
    from pitwall.agents.run_store import RunStore

    tool, args, run = stop
    store = RunStore(run.parent.parent, args["dispatch_id"])
    lifecycle = _resume_paused(store, run, args["dispatch_id"])
    admitted = call(tool, "stop", **args)
    assert admitted["terminal_observation"] is False
    assert admitted["stop_state"] == "requested"
    assert len(store.mailbox().steers()) == 1
    # The resumed attempt starts its harness after that stop and is still provable.
    lifecycle.harness_process = {"pgid": 424242, "pidStartIdentity": "linux:555"}
    lifecycle._write()
    document = json.loads((run / "run.json").read_text())
    cleanup = {**proof(run, args["dispatch_id"]), "attempt": 2}
    atomic_write_json(run / "cleanup.json", cleanup)
    atomic_write_json(run / "run.json", {**document, "state": "cancelled"})
    assert call(tool, "observe_stop", **args)["termination_confirmed"] is True
