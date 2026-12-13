"""Per-run Linux subreaper: retain lineage until adopted descendants are reaped.

The private control descriptor never reaches the harness. All descendant signals
use retained pidfds; the guardian remains alive through escalation and ECHILD.
"""

from __future__ import annotations

import contextlib
import ctypes
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

# This file is launched by absolute path with isolated Python (-I). Keep imports
# tied to the same checkout rather than an ambient PYTHONPATH or another install.
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from pitwall.agents.owned_processes import OwnedProcesses
from pitwall.agents.pids import process_identity

GUARDIAN_NAME = "pitwall-guard"


class OwnedChildren(OwnedProcesses):
    """Keep the root handle for traversal, but never signal or wait on ourselves.

    Orphans of any process group are reparented here, so they are owned here too.
    """

    adopts_children = True

    def send(self, signum: int) -> bool:
        root = self.handles.pop(self.leader, None)
        try:
            return super().send(signum)
        finally:
            if root is not None:
                self.handles[self.leader] = root

    def live(self) -> bool:
        return any(
            pid != self.leader and not self.exited(fd) for pid, (fd, _) in self.handles.items()
        )


def configure_subreaper() -> None:
    libc = ctypes.CDLL(None, use_errno=True)
    # These prctl settings apply only to this disposable guardian process.
    if libc.prctl(36, 1, 0, 0, 0) != 0:  # PR_SET_CHILD_SUBREAPER
        raise OSError(ctypes.get_errno(), "cannot establish owned subreaper")
    name = ctypes.create_string_buffer(GUARDIAN_NAME.encode())
    if libc.prctl(15, ctypes.byref(name), 0, 0, 0) != 0:  # PR_SET_NAME
        raise OSError(ctypes.get_errno(), "cannot identify owned guardian")


def reap_adopted() -> bool:
    """ECHILD is the kernel completion condition; an empty snapshot is not enough."""
    while True:
        try:
            pid, _ = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            return True
        if pid == 0:
            return False


def supervise(control: socket.socket, nonce: str, argv: list[str]) -> int:
    stop = threading.Event()
    force = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())

    def force_stop(*_: object) -> None:
        stop.set()
        force.set()

    signal.signal(signal.SIGUSR1, force_stop)
    configure_subreaper()
    identity = process_identity(os.getpid())
    owned = OwnedChildren(os.getpid())
    if identity is None or owned.identity != identity or owned.uncertain:
        owned.close()
        raise RuntimeError("owned guardian identity unavailable")
    control.sendall(
        (
            json.dumps({"phase": "ready", "nonce": nonce, "guardian_identity": identity}) + "\n"
        ).encode()
    )
    control.settimeout(0.02)
    while not stop.is_set():
        try:
            command = control.recv(1)
        except TimeoutError:
            continue
        if command != b"S":
            owned.close()
            return 125  # parent disappeared/refused before a harness was launched
        break
    else:
        owned.close()
        return 125
    control.settimeout(None)

    def commands() -> None:
        try:
            while True:
                command = control.recv(1)
                if not command:
                    stop.set()  # parent lifetime ended: still clean owned children
                    return
                if command == b"K":
                    stop.set()
                    force.set()
                else:
                    owned.uncertain = True
                    stop.set()
        except OSError:
            stop.set()

    threading.Thread(target=commands, daemon=True).start()
    harness: subprocess.Popen[bytes] | None = None
    killed = False
    try:
        # Default close_fds excludes control, including across arbitrary harness exec.
        try:
            harness = subprocess.Popen(argv)
        except OSError as exc:
            # A real exec failure created no harness. Keep it distinct from a
            # completion packet: no invented executable PID or start identity.
            complete = reap_adopted()
            receipt = {
                "phase": "launch_error",
                "nonce": nonce,
                "guardian_identity": identity,
                "launch_errno": exc.errno,
                "harness_returncode": 127,  # dispatch's existing OSError policy
                "cleanup_complete": complete and not owned.uncertain,
                "uncertain": owned.uncertain or not complete,
                "escaped": owned.escaped and not complete,
                "killed": False,
            }
            with contextlib.suppress(OSError):
                control.sendall((json.dumps(receipt) + "\n").encode())
            return 127
        harness_identity = process_identity(harness.pid)
        if harness_identity is None:
            owned.uncertain = True
        owned.capture()
        while harness.poll() is None and not stop.is_set():
            owned.capture()
            time.sleep(0.02)
        if harness.poll() is None:
            killed = owned.terminate(2.0, force)
            try:
                harness.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                owned.uncertain = True
        # Reaping the harness does not end lineage: orphans adopt into this root.
        killed = owned.terminate(2.0, force) or killed
        deadline = time.monotonic() + 2.0
        complete = False
        while time.monotonic() < deadline:
            owned.capture()
            killed = owned.send(signal.SIGKILL) or killed
            if harness.returncode is not None and reap_adopted():
                complete = True
                break
            time.sleep(0.02)
        receipt = {
            "phase": "complete",
            "nonce": nonce,
            "guardian_identity": identity,
            "harness_pid": harness.pid,
            "harness_identity": harness_identity,
            "harness_returncode": harness.returncode,
            # ECHILD under this subreaper: no descendant of any process group survives,
            # so a command that left the group earlier is not a survivor.
            "cleanup_complete": complete and not owned.uncertain,
            "uncertain": owned.uncertain or not complete,
            "escaped": owned.escaped and not complete,
            "killed": killed,
        }
        # The departed parent receives no acknowledgement.
        with contextlib.suppress(OSError):
            control.sendall((json.dumps(receipt) + "\n").encode())
        code = harness.returncode
        return 125 if code is None else code
    finally:
        owned.close()
        control.close()


def main() -> int:
    descriptor, nonce, *argv = sys.argv[1:]
    if not argv or len(nonce) != 32:
        return 125
    try:
        code = supervise(socket.socket(fileno=int(descriptor)), nonce, argv)
        if code < 0:
            # The harness status is propagated only after descendant reaping.
            # This is a signal to this owned process itself, never to a PGID.
            if -code not in (signal.SIGKILL, signal.SIGSTOP):
                signal.signal(-code, signal.SIG_DFL)
            os.kill(os.getpid(), -code)
            return 128 - code
        return code
    except OSError, RuntimeError, ValueError:
        return 125


if __name__ == "__main__":
    raise SystemExit(main())
