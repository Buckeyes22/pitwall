"""Host-authenticated identity for one project issuer, across a process boundary.

The trusted parent host authenticates its actor against the live
enrollment, then starts ``pitwall agents project-issuer`` with one end of a socketpair.
Every identity check inside ``issue`` asks the host over that socket, so revocation at any
launch boundary still stops the launch. Tool arguments and environment role labels never
authenticate anyone, and this process independently checks that the named actor is its own
live ancestor. A closed, slow or malformed host answers "no principal", which refuses.
"""

from __future__ import annotations

import json
import os
import socket
import struct
import sys
import time
from pathlib import Path
from typing import Any

from .pids import process_identity
from .project_dispatch import ProjectDispatchPrincipal

MAX_BYTES = 65536
#: Upper bound on one host answer; a stuck host must not hold the controller lock open.
IDENTITY_TIMEOUT_SECONDS = 30.0


def ancestor(actor: int) -> bool:
    """Bind this process to the owned actor, independently of anything the host says."""
    if not sys.platform.startswith("linux"):
        return False
    deadline = time.monotonic() + 2
    pid = os.getppid()
    for _ in range(64):
        if pid <= 1 or time.monotonic() >= deadline:
            return False
        root = Path(f"/proc/{pid}")
        if root.stat().st_uid != os.getuid():
            return False
        tail = (root / "stat").read_text().rsplit(") ", 1)[-1].split()
        if tail[0] == "Z":
            return False
        parent = int(tail[1])
        if pid == actor:
            return True
        if parent == pid:
            return False
        pid = parent
    return False


PRINCIPAL_FIELDS = {
    "subject_key",
    "generation",
    "role",
    "native_session",
    "process_id",
    "process_started_at",
    "project_id",
    "controller_id",
    "binding_hash",
    "scope_hash",
}


def _principal(value: Any) -> ProjectDispatchPrincipal | None:
    if not isinstance(value, dict) or set(value) != PRINCIPAL_FIELDS:
        return None
    if type(value["generation"]) is not int or type(value["process_id"]) is not int:
        return None
    if any(
        not isinstance(value[field], str) or not value[field]
        for field in PRINCIPAL_FIELDS - {"generation", "process_id"}
    ):
        return None
    return ProjectDispatchPrincipal(**value)


class HostIdentityResolver:
    """Ask the host that started this process who its authenticated caller is, right now."""

    def __init__(self, descriptor: int, *, timeout: float = IDENTITY_TIMEOUT_SECONDS) -> None:
        self.socket = socket.socket(fileno=descriptor)
        self.socket.set_inheritable(False)
        self.timeout = timeout
        self._buffer = b""
        try:
            if self.socket.family != socket.AF_UNIX or self.socket.type != socket.SOCK_STREAM:
                raise ValueError("project identity channel must be a local stream socket")
            if sys.platform.startswith("linux"):
                pid, uid, _ = struct.unpack(
                    "3i", self.socket.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
                )
                if pid != os.getppid() or uid != os.getuid():
                    raise ValueError("project identity channel does not belong to the parent host")
        except BaseException:
            self.socket.close()
            raise

    def _ask(self) -> Any:
        deadline = time.monotonic() + self.timeout
        self.socket.settimeout(self.timeout)
        self.socket.sendall(b'{"method":"current"}\n')
        while b"\n" not in self._buffer:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or len(self._buffer) > MAX_BYTES:
                raise TimeoutError("project identity host did not answer")
            self.socket.settimeout(remaining)
            chunk = self.socket.recv(4096)
            if not chunk:
                raise ConnectionError("project identity host closed")
            self._buffer += chunk
        line, self._buffer = self._buffer.split(b"\n", 1)
        return json.loads(line)

    def __call__(self) -> ProjectDispatchPrincipal | None:
        try:
            principal = _principal(self._ask())
            if (
                principal is None
                or principal.process_id <= 1
                or process_identity(principal.process_id) != principal.process_started_at
                or not ancestor(principal.process_id)
            ):
                return None
            return principal
        except OSError, ValueError, KeyError, TypeError:
            return None
