"""The issuer process boundary: identity arrives only over a socket its parent created."""

from __future__ import annotations

import contextlib
import io
import json
import os
import socket
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from pitwall.agents.mcp_tools import build_server
from pitwall.agents.pids import process_identity
from pitwall.agents.project_host import HostIdentityResolver, _principal, ancestor

CHILD = (
    "import json, os, sys\n"
    "from pitwall.agents.project_host import HostIdentityResolver\n"
    "try:\n"
    "    resolver = HostIdentityResolver(int(sys.argv[1]), timeout=float(sys.argv[2]))\n"
    "except ValueError as exc:\n"
    "    print(json.dumps({'refused': str(exc)}))\n"
    "    raise SystemExit(0)\n"
    "principal = resolver()\n"
    "print(json.dumps({'principal': principal.subject_key if principal else None}))\n"
)


def principal_fields(**changes: object) -> dict[str, object]:
    return {
        "subject_key": "issuer-A",
        "generation": 1,
        "role": "orchestrator-A",
        "native_session": "native-A",
        "process_id": os.getpid(),
        "process_started_at": process_identity(os.getpid()),
        "project_id": "A",
        "controller_id": "run-A",
        "binding_hash": "a" * 64,
        "scope_hash": "b" * 64,
        **changes,
    }


def ask_child(answer: bytes | None, *, timeout: float = 5.0) -> dict[str, object]:
    """A real child process asks this test (its parent) over an inherited socketpair."""
    ours, theirs = socket.socketpair()
    process = subprocess.Popen(
        [sys.executable, "-c", CHILD, str(theirs.fileno()), str(timeout)],
        stdout=subprocess.PIPE,
        pass_fds=(theirs.fileno(),),
    )
    theirs.close()

    def serve() -> None:
        with ours:
            if answer is None:
                return
            assert ours.recv(4096) == b'{"method":"current"}\n'
            ours.sendall(answer)
            # Stay open until the child has read the answer and exited.
            ours.recv(4096)

    worker = threading.Thread(target=serve, daemon=True)
    worker.start()
    stdout, _ = process.communicate(timeout=60)
    worker.join(10)
    return json.loads(stdout)


def test_parent_answer_is_the_principal():
    answer = json.dumps(principal_fields()).encode() + b"\n"
    assert ask_child(answer) == {"principal": "issuer-A"}


@pytest.mark.parametrize(
    "answer",
    [
        lambda: None,
        lambda: b"null\n",
        lambda: b"not json\n",
        lambda: b"[]\n",
        lambda: json.dumps({"subject_key": "only"}).encode() + b"\n",
        lambda: json.dumps(principal_fields(generation=True)).encode() + b"\n",
        lambda: json.dumps(principal_fields(process_started_at="linux:0")).encode() + b"\n",
        lambda: json.dumps(principal_fields(role="")).encode() + b"\n",
    ],
    ids=["closed", "null", "not-json", "not-object", "partial", "bool", "stale", "empty-role"],
)
def test_anything_else_from_the_host_is_no_principal(answer):
    assert ask_child(answer()) == {"principal": None}


def test_silent_host_is_no_principal():
    # The child's bounded wait expires; the host stays open and says nothing.
    ours, theirs = socket.socketpair()
    process = subprocess.Popen(
        [sys.executable, "-c", CHILD, str(theirs.fileno()), "0.2"],
        stdout=subprocess.PIPE,
        pass_fds=(theirs.fileno(),),
    )
    theirs.close()
    stdout, _ = process.communicate(timeout=60)
    ours.close()
    assert json.loads(stdout) == {"principal": None}


def test_named_actor_must_be_a_live_ancestor():
    bystander = subprocess.Popen(["sleep", "30"])
    try:
        answer = principal_fields(
            process_id=bystander.pid, process_started_at=process_identity(bystander.pid)
        )
        assert ask_child(json.dumps(answer).encode() + b"\n") == {"principal": None}
    finally:
        bystander.kill()
        bystander.wait()


def test_socket_created_by_another_process_is_refused():
    """A socket the caller did not create is not the host's channel."""
    ours, theirs = socket.socketpair()
    with ours, pytest.raises(ValueError, match="parent host"):
        HostIdentityResolver(theirs.detach())


def test_a_file_is_not_an_identity_channel(tmp_path):
    descriptor = os.open(tmp_path / "file", os.O_CREAT | os.O_RDWR)
    try:
        with pytest.raises(OSError):
            HostIdentityResolver(descriptor)
    finally:
        with contextlib.suppress(OSError):
            os.close(descriptor)


def test_principal_requires_exact_fields():
    assert _principal(principal_fields()) is not None
    assert _principal({**principal_fields(), "extra": "x"}) is None
    assert _principal(principal_fields(process_id="1")) is None


def test_ancestor_rejects_this_process_itself():
    assert ancestor(os.getppid()) is True
    assert ancestor(os.getpid()) is False


def serve(env: dict[str, str], frames: list[dict], **kwargs: object) -> list[dict]:
    stdin = io.BytesIO(b"".join(json.dumps(frame).encode() + b"\n" for frame in frames))
    stdout = io.BytesIO()
    build_server(env, stdin, stdout, **kwargs).serve()  # type: ignore[arg-type]  # reason: BytesIO is the stdio surface these tests drive
    return [json.loads(line) for line in stdout.getvalue().splitlines()]


LIST = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}


def test_stock_server_never_offers_the_issuer_tool(tmp_path):
    env = {"PITWALL_AGENTS_STATE_HOME": str(tmp_path), "PITWALL_AGENTS_PROJECT_CONTROL": "1"}
    names = {tool["name"] for tool in serve(env, [LIST])[0]["result"]["tools"]}
    assert "project_control" in names
    assert "project_dispatch" not in names


def test_issuer_server_offers_only_the_issuer_tool(tmp_path):
    env = {"PITWALL_AGENTS_STATE_HOME": str(tmp_path), "PITWALL_AGENTS_PROJECT_CONTROL": "1"}
    replies = serve(env, [LIST], project_identity=lambda: None)
    assert [tool["name"] for tool in replies[0]["result"]["tools"]] == ["project_dispatch"]


def test_issuer_server_without_project_control_offers_nothing(tmp_path):
    env = {"PITWALL_AGENTS_STATE_HOME": str(tmp_path)}
    assert serve(env, [LIST], project_identity=lambda: None)[0]["result"]["tools"] == []


def test_unauthenticated_call_is_refused_and_launches_nothing(tmp_path):
    env = {"PITWALL_AGENTS_STATE_HOME": str(tmp_path), "PITWALL_AGENTS_PROJECT_CONTROL": "1"}
    call = {
        "jsonrpc": "2.0",
        "id": 2,
        "method": "tools/call",
        "params": {
            "name": "project_dispatch",
            "arguments": {
                "controller_id": "run-A",
                "binding_hash": "a" * 64,
                "key": "k",
                "request_hash": "b" * 64,
            },
        },
    }
    result = serve(env, [call], project_identity=lambda: None)[0]["result"]
    assert result["isError"] is True
    assert "not an authenticated" in result["content"][0]["text"]
    assert not (Path(tmp_path) / "launches").exists()


def _cli(tmp_path: Path, *arguments: str, env: dict[str, str] | None = None, **kwargs: object):
    return subprocess.run(
        [sys.executable, "-m", "pitwall.agents", *arguments],
        env={
            "HOME": str(tmp_path),
            "PATH": os.environ["PATH"],
            "PITWALL_AGENTS_STATE_HOME": str(tmp_path / "state"),
            **(env or {}),
        },
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        **kwargs,  # type: ignore[call-overload]  # reason: thin subprocess wrapper for these tests
    )


def test_cli_requires_project_control_enabled(tmp_path):
    ours, theirs = socket.socketpair()
    result = _cli(
        tmp_path,
        "project-issuer",
        "--identity-fd",
        str(theirs.fileno()),
        pass_fds=(theirs.fileno(),),
    )
    ours.close()
    theirs.close()
    assert result.returncode == 78
    assert "project control is not enabled" in result.stderr


def test_cli_refuses_a_closed_identity_descriptor(tmp_path):
    result = _cli(
        tmp_path,
        "project-issuer",
        "--identity-fd",
        "99",
        env={"PITWALL_AGENTS_PROJECT_CONTROL": "1"},
    )
    assert result.returncode == 78
    assert "identity channel refused" in result.stderr


ROUTE = """
[agents.profiles.endpoints.local]
baseUrl = "http://127.0.0.1:9/v1"
apiKeyEnv = "FIXTURE_KEY"
[agents.profiles.models.fixture-route]
harness = "qwen"
model = "fixture-model"
endpoint = "local"
seat = "local"
[agents.profiles.models.fixture-route.limits]
output = 8192
"""


def test_resolve_prints_env_values_only_when_asked(tmp_path):
    config = tmp_path / "pitwall.toml"
    config.write_text(ROUTE)
    env = {"PITWALL_CONFIG_FILE": str(config), "FIXTURE_KEY": "inert-credential"}
    command = ("profiles", "resolve", "fixture-route", "--json")
    named = json.loads(_cli(tmp_path, *command, env=env).stdout)
    assert "inert-credential" not in json.dumps(named)
    assert "env" not in named
    assert "OPENAI_API_KEY" in named["envKeys"]
    valued = json.loads(_cli(tmp_path, *command, "--env-values", env=env).stdout)
    assert valued["env"] == {
        "OPENAI_API_KEY": "inert-credential",
        "OPENAI_BASE_URL": "http://127.0.0.1:9/v1",
        "QWEN_MODEL": "fixture-model",
        "QWEN_CODE_MAX_OUTPUT_TOKENS": "8192",
    }
    assert set(valued["env"]) == set(valued["envKeys"])


def test_ancestor_walks_through_a_non_dumpable_host():
    """The forked issuer turns dumping off; the actor above it must still be found."""
    host = (
        "import ctypes, subprocess, sys\n"
        "assert ctypes.CDLL(None).prctl(4, 0, 0, 0, 0) == 0\n"
        "code = 'import sys; from pitwall.agents.project_host import ancestor; "
        "print(ancestor(int(sys.argv[1])))'\n"
        "print(subprocess.run([sys.executable, '-c', code, sys.argv[1]], "
        "capture_output=True, text=True, check=True).stdout, end='')\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", host, str(os.getpid())],
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    assert result.stdout.strip() == "True"
