"""Kernel-handle-bound cleanup of a supervised Linux process group."""

from __future__ import annotations

import os
import select
import signal
import time
from pathlib import Path
from typing import Any


class OwnedProcesses:
    cleanup_method = "pidfd"
    # Only a subreaper rooted at itself may own its direct children whatever their group:
    # an unreaped child's PID cannot be reused, so the handle names exactly that orphan.
    adopts_children = False

    def __init__(self, leader: int) -> None:
        self.leader = leader
        self.handles: dict[int, tuple[int, str]] = {}
        self.adopted: set[int] = set()
        self.uncertain = False
        self.escaped = False
        self.signals_sent = 0
        self.identity: str | None = None
        self.capture()
        if leader in self.handles:
            self.identity = self.handles[leader][1]

    @staticmethod
    def metadata(pid: int) -> tuple[str, int, list[int]]:
        root = Path(f"/proc/{pid}")
        tail = (root / "stat").read_text().rsplit(") ", 1)[-1].split()
        children: set[int] = set()
        for task in (root / "task").iterdir():
            try:
                children.update(int(child) for child in (task / "children").read_text().split())
            except FileNotFoundError:
                try:
                    os.kill(int(task.name), 0)
                except ProcessLookupError:
                    continue  # a task exited during this owned-tree scan
                raise  # still-live task has unavailable child metadata
        return "linux:" + tail[19], int(tail[2]), sorted(children)

    @staticmethod
    def exited(fd: int) -> bool:
        poll = select.poll()
        poll.register(fd, select.POLLIN)
        return bool(poll.poll(0))

    def capture(self) -> None:
        if (
            not hasattr(os, "pidfd_open")
            or not hasattr(signal, "pidfd_send_signal")
            or not Path("/proc/self/task").is_dir()
        ):
            self.uncertain = True
            return
        pending: list[tuple[int, int | None]] = [
            (self.leader, None),
            *((pid, None) for pid in self.handles),
        ]
        seen: set[int] = set()
        while pending:
            pid, parent = pending.pop()
            if pid in seen:
                continue
            seen.add(pid)
            held = self.handles.get(pid)
            if held is not None and self.exited(held[0]):
                continue
            fd = None
            try:
                fd = held[0] if held else os.pidfd_open(pid)
                if self.exited(fd):
                    if not held:
                        os.close(fd)
                    continue
                identity, group, children = self.metadata(pid)
                if held and held[1] != identity:
                    self.uncertain = True
                    continue
                if group != self.leader and pid not in getattr(self, "adopted", ()):
                    if self.adopts_children and parent == self.leader:
                        self.adopted.add(pid)
                    else:
                        self.escaped = True
                        if not held:
                            os.close(fd)
                        continue
                # A retained kernel handle never retargets when its numeric PID
                # is reused. Metadata must agree while that handle is still live.
                if not held:
                    self.handles[pid] = (fd, identity)
                pending.extend((child, pid) for child in children)
            except ProcessLookupError, FileNotFoundError:
                if fd is not None and not self.exited(fd):
                    self.uncertain = True
                if fd is not None and not held:
                    os.close(fd)
            except OSError, ValueError, IndexError:
                if fd is not None and not held:
                    os.close(fd)
                self.uncertain = True

    @staticmethod
    def guardian(pid: int) -> bool:
        # This name grants no signaling authority. Retained identity/group
        # checks authorize the fd; the marker selects a safer cleanup request.
        return Path(f"/proc/{pid}/comm").read_text().strip() == "pitwall-guard"

    def send(self, signum: int) -> bool:
        held = self.handles.get(self.leader)
        if held is not None and not self.exited(held[0]):
            try:
                identity, group, _ = self.metadata(self.leader)
                if identity != held[1]:
                    self.uncertain = True
                    return False
                if group != self.leader:
                    self.escaped = True
                    return False
                guardian = self.guardian(self.leader)
                if guardian:
                    self.guardian_requested = True
                    # Delegate once: signaling descendants here as well could
                    # deliver duplicate TERM while a graceful handler exits.
                    delivered = signal.SIGUSR1 if signum == signal.SIGKILL else signum
                    signal.pidfd_send_signal(held[0], delivered)
                    self.signals_sent = getattr(self, "signals_sent", 0) + 1
                    # A forced-cleanup request is not evidence of a child kill.
                    return signum != signal.SIGKILL
            except ProcessLookupError:
                return False
            except OSError, ValueError, IndexError:
                self.uncertain = True
                return False  # unavailable marker never authorizes destroying a guardian
        sent = False
        # Descendants first; stopping the leader must not discard its ownership
        # handles. Escaped or unverifiable members are never signalled.
        for pid, (fd, expected) in sorted(
            self.handles.items(), key=lambda item: item[0] == self.leader
        ):
            if self.exited(fd):
                continue
            try:
                identity, group, _ = self.metadata(pid)
                if identity != expected:
                    self.uncertain = True
                    continue
                if group != self.leader and pid not in getattr(self, "adopted", ()):
                    self.escaped = True
                    continue
                signal.pidfd_send_signal(fd, signum)
                self.signals_sent = getattr(self, "signals_sent", 0) + 1
                sent = True
            except ProcessLookupError:
                continue
            except OSError, ValueError, IndexError:
                self.uncertain = True
        return sent

    def live(self) -> bool:
        return any(not self.exited(fd) for fd, _ in self.handles.values())

    def terminate(self, grace: float, stop: Any = None) -> bool:
        self.capture()
        self.send(signal.SIGTERM)
        deadline = time.monotonic() + grace
        while self.live() and time.monotonic() < deadline:
            if stop is not None and stop.is_set():
                break
            time.sleep(0.02)
            self.capture()
        return self.send(signal.SIGKILL) if self.live() else False

    def close(self) -> None:
        for fd, _ in self.handles.values():
            os.close(fd)
        self.handles.clear()
