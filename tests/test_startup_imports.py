"""The shim and steer-gate paths start without the service dependencies.

Harness shims and the steering hook run once per tool call, so ``pitwall agents _shim`` and
``pitwall agents _steer-gate`` must not pay for the API, database, or TUI stacks.
"""

from __future__ import annotations

import os
import select
import subprocess
import sys
import time
from pathlib import Path

FORBIDDEN = (
    "fastapi",
    "uvicorn",
    "asyncpg",
    "redis",
    "arq",
    "textual",
    "runpod",
    "mcp",
    "prometheus_client",
)


# policy stays: R19 route_explain evaluates it on every dispatch. httpx is the released baseline import line (rests -> usage.accounts -> usage -> model_studio.openapi), not a Release 2 regression.
SHIM_FORBIDDEN = (
    "pitwall.agents.doctor",
    "pitwall.agents.capability_inventory",
    "pitwall.agents.scheduler",
    "pitwall.agents.profiles_probe",
)


def _imported_modules(
    argv: list[str], home: Path, *, extra_env: dict[str, str] | None = None
) -> tuple[subprocess.CompletedProcess[str], set[str]]:
    env = {"PATH": "/usr/bin:/bin", "HOME": str(home)}
    if extra_env is not None:
        env.update(extra_env)
    result = subprocess.run(
        [sys.executable, "-X", "importtime", "-m", "pitwall", *argv],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=120,
        env=env,
        check=False,
    )
    modules = set()
    for line in result.stderr.splitlines():
        if line.startswith("import time:") and "|" in line:
            modules.add(line.rsplit("|", 1)[1].strip())
    assert modules, result.stderr[-400:]
    return result, modules


def test_shim_path_imports_no_heavy_modules(tmp_path: Path) -> None:
    for command in ("_shim", "_steer-gate"):
        _, modules = _imported_modules(["agents", command, "--help"], tmp_path)
        loaded = sorted(name for name in modules if name.split(".")[0] in FORBIDDEN)
        assert loaded == [], command
        assert "pitwall.agents.profiles" in modules, command


def test_direct_shim_dispatch_imports_no_command_only_modules(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    harness = bin_dir / "codex"
    harness.write_text("#!/bin/sh\necho ok\nexit 0\n", encoding="utf-8")
    harness.chmod(0o755)
    prompt = tmp_path / "prompt.md"
    prompt.write_text("hello\n", encoding="utf-8")
    result, modules = _imported_modules(
        ["agents", "_shim", "codex", str(prompt)],
        tmp_path,
        extra_env={
            "PATH": f"{bin_dir}:/usr/bin:/bin",
            "XDG_STATE_HOME": str(tmp_path / "state"),
            "XDG_CONFIG_HOME": str(tmp_path / "config"),
        },
    )
    assert result.returncode == 0, result.stderr[-600:]
    assert "pitwall.agents.dispatch" in modules
    loaded_service = sorted(name for name in modules if name.split(".")[0] in FORBIDDEN)
    assert loaded_service == []
    loaded_disallowed = sorted(name for name in modules if name in SHIM_FORBIDDEN)
    assert loaded_disallowed == []


def test_inbox_watch_imports_no_heavy_modules(tmp_path: Path) -> None:
    # stderr stays binary and is read straight off the fd with os.read(). A text pipe pulls a whole
    # burst of lines into a user-space buffer, select() then reports the pipe empty although the
    # marker line is sitting in that buffer, and communicate() drops the buffer when it reads the fd.
    process = subprocess.Popen(
        [sys.executable, "-X", "importtime", "-m", "pitwall", "agents", "inbox", "--watch"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path)},
    )
    stderr_bytes = bytearray()
    try:
        assert process.stderr is not None
        stderr_fd = process.stderr.fileno()
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            ready, _, _ = select.select([stderr_fd], [], [], 0.1)
            if not ready:
                continue
            chunk = os.read(stderr_fd, 65536)
            if not chunk:
                break
            stderr_bytes += chunk
            if b"| pitwall.agents.ask_watch" in stderr_bytes:
                break
    finally:
        # The watcher runs until signalled. A loaded machine can delay its SIGTERM exit, so
        # fall back to SIGKILL; a raised timeout here would leak the stderr pipe into whichever
        # test the worker runs next.
        if process.poll() is None:
            process.terminate()
        try:
            _, remaining = process.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            _, remaining = process.communicate()
        stderr_bytes += remaining
    stderr = bytes(stderr_bytes).decode("utf-8", errors="replace")
    modules = {
        line.rsplit("|", 1)[1].strip()
        for line in stderr.splitlines()
        if line.startswith("import time:") and "|" in line
    }
    assert "pitwall.agents.ask_watch" in modules, stderr[-1200:]
    loaded = sorted(name for name in modules if name.split(".")[0] in FORBIDDEN)
    assert loaded == []
