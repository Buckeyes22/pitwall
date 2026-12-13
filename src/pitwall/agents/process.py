"""Process-group supervision with streamed and retained output."""

from __future__ import annotations

import contextlib
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .owned_processes import OwnedProcesses
from .pids import process_identity
from .run_store import FILE_MODE

OutputCallback = Callable[[str, int], None]


@dataclass(slots=True)
class ProcessResult:
    exit_code: int
    signal: int | None
    timed_out: bool
    cancelled: bool
    wall_ms: int
    stdout_bytes: int
    stderr_bytes: int
    aborted: bool = False
    killed: bool = False
    cleanup: dict[str, Any] | None = None


def _guardian_receipt(process: subprocess.Popen[bytes]) -> dict[str, Any] | None:
    control = getattr(process, "_pitwall_guardian_control", None)
    if control is None:
        return None
    if hasattr(process, "_pitwall_guardian_receipt"):
        return process._pitwall_guardian_receipt  # type: ignore[no-any-return]  # reason: private validated receipt
    receipt = None
    try:
        control.setblocking(False)
        data = bytearray()
        while len(data) <= 4096:
            chunk = control.recv(4097 - len(data))
            if not chunk:
                break
            data.extend(chunk)
            if b"\n" in data:
                break
        candidate = json.loads(data)
        group = getattr(process, "_pitwall_owned_group", None)
        if (
            isinstance(candidate, dict)
            and candidate.get("nonce") == getattr(process, "_pitwall_guardian_nonce", None)
            and isinstance(group, OwnedProcesses)
            and candidate.get("guardian_identity") == group.identity
            and type(candidate.get("harness_returncode")) is int
            and -128 <= candidate["harness_returncode"] <= 255
            and all(
                type(candidate.get(k)) is bool
                for k in ("cleanup_complete", "uncertain", "escaped", "killed")
            )
            and (
                candidate.get("phase") == "complete"
                and (
                    type(candidate.get("harness_pid")) is int
                    and candidate["harness_pid"] > 0
                    and isinstance(candidate.get("harness_identity"), str)
                    and candidate["harness_identity"].startswith("linux:")
                )
                or candidate.get("phase") == "launch_error"
                and (
                    type(candidate.get("launch_errno")) is int
                    and 0 < candidate["launch_errno"] <= 4095
                    and candidate["harness_returncode"] == 127
                    and "harness_pid" not in candidate
                    and "harness_identity" not in candidate
                    and candidate["killed"] is False
                )
            )
        ):
            receipt = candidate
    except OSError, ValueError, TypeError:
        pass
    process._pitwall_guardian_receipt = receipt  # type: ignore[attr-defined]  # reason: private lifetime-correlated control receipt
    group = getattr(process, "_pitwall_owned_group", None)
    if isinstance(group, OwnedProcesses):
        group.uncertain |= (
            receipt is None or bool(receipt["uncertain"]) or not receipt["cleanup_complete"]
        )
        group.escaped |= receipt is not None and bool(receipt["escaped"])
    return receipt


def _harness_returncode(process: subprocess.Popen[bytes]) -> int:
    if getattr(process, "_pitwall_guardian_control", None) is None:
        return process.returncode if process.returncode is not None else 1
    receipt = _guardian_receipt(process)
    return int(receipt["harness_returncode"]) if receipt is not None else 125


def _escaped_descendants(leader: int) -> bool:
    """Notice surviving descendants outside the owned group on Linux.

    This is a conservative observation, not a claim to track every descendant.
    The cleanup scope remains exactly the recorded process group.
    """
    if not Path("/proc/self/task").is_dir():
        return True
    pending = [leader]
    seen: set[int] = set()
    try:
        while pending:
            pid = pending.pop()
            if pid in seen:
                continue
            seen.add(pid)
            try:
                proc = Path(f"/proc/{pid}")
                _, _, children = OwnedProcesses.metadata(pid)
                pending.extend(children)
                if pid != leader:
                    fields = (proc / "stat").read_text().rsplit(") ", 1)[-1].split()
                    if int(fields[2]) != leader:
                        return True
            except FileNotFoundError, ProcessLookupError:
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    continue
                except PermissionError:
                    return True
                return True  # live/reused PID with missing tree metadata
        return False
    except OSError, ValueError, IndexError:
        return True  # unreadable descendants cannot exclude known escapes


def _cleanup_proof(
    process: subprocess.Popen[bytes], identity: str | None, escaped: bool
) -> dict[str, Any]:
    proof: dict[str, Any] = {
        "pgid": process.pid,
        "pidStartIdentity": identity,
        "termination_scope": "recorded_process_group",
        "group_absent": False,
        "known_escaped_descendants": escaped,
        "leader_reaped": process.returncode is not None,
    }
    if not identity or escaped or process.returncode is None:
        return proof
    try:
        os.killpg(process.pid, 0)
    except ProcessLookupError:
        proof["group_absent"] = True
    except PermissionError:
        pass
    return proof


def _reconcile_cleanup(
    process: subprocess.Popen[bytes], identity: str | None, escaped: bool, wait_seconds: float = 2.0
) -> dict[str, Any]:
    """Bounded disappearance observation after handle-bound cleanup; no signals."""
    receipt = _guardian_receipt(process)
    group = getattr(process, "_pitwall_owned_group", None)
    trusted = (
        isinstance(group, OwnedProcesses) and not group.uncertain and group.identity == identity
    )
    escaped = escaped or (isinstance(group, OwnedProcesses) and group.escaped)
    if receipt is not None and receipt["cleanup_complete"] and not receipt["escaped"]:
        # The guardian is the run's subreaper and reached ECHILD: what left the group
        # earlier has ended, so it is no longer a known escaped descendant.
        escaped = False
    deadline = time.monotonic() + wait_seconds
    while True:
        proof = _cleanup_proof(process, identity, escaped)
        proof["cleanup_method"] = getattr(group, "cleanup_method", "unsupported")
        proof["identity_bound_cleanup"] = bool(trusted)
        if not trusted:
            proof["group_absent"] = False
        if proof["group_absent"] or not trusted or escaped or time.monotonic() >= deadline:
            return proof
        time.sleep(0.02)


@dataclass(slots=True)
class BoundedCaptureResult:
    returncode: int
    stdout: bytes
    stderr: bytes
    stdout_bytes: int
    stderr_bytes: int
    stdout_truncated: bool
    stderr_truncated: bool
    timed_out: bool


def _write_all(descriptor: int, content: bytes) -> None:
    view = memoryview(content)
    while view:
        try:
            written = os.write(descriptor, view)
            view = view[written:]
        except BrokenPipeError, OSError:
            return


def _pump(
    pipe: object,
    log_path: Path,
    terminal_fd: int | None,
    channel: str,
    callback: OutputCallback | None,
    counts: dict[str, int],
) -> None:
    descriptor = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, FILE_MODE)
    try:
        while True:
            # Buffered read(n) waits for n bytes or EOF; read1 forwards available
            # progress immediately while still draining large output in chunks.
            chunk = pipe.read1(65536)  # type: ignore[attr-defined]  # reason: the pipe is typed as object; callers pass binary file objects
            if not chunk:
                break
            _write_all(descriptor, chunk)
            if terminal_fd is not None:
                _write_all(terminal_fd, chunk)
            counts[channel] += len(chunk)
            if callback is not None:
                # Output events are additive observability and must never
                # stop pipe drainage or deadlock the harness process.
                with contextlib.suppress(OSError, RuntimeError, TypeError, ValueError):
                    callback(channel, len(chunk))
    finally:
        os.close(descriptor)
        pipe.close()  # type: ignore[attr-defined]  # reason: the pipe is typed as object; callers pass binary file objects


def _feed(pipe: object, content: bytes) -> None:
    try:
        pipe.write(content)  # type: ignore[attr-defined]  # reason: the pipe is typed as object; callers pass binary file objects
        pipe.flush()  # type: ignore[attr-defined]  # reason: the pipe is typed as object; callers pass binary file objects
    except BrokenPipeError, OSError:
        pass
    finally:
        with contextlib.suppress(BrokenPipeError, OSError):
            pipe.close()  # type: ignore[attr-defined]  # reason: pipe is a file-like object typed as object by the caller


def _capture_bounded(
    pipe: object,
    buffer: bytearray,
    maximum: int,
    counts: dict[str, int],
    channel: str,
) -> None:
    try:
        while True:
            chunk = pipe.read(65536)  # type: ignore[attr-defined]  # reason: the pipe is typed as object; callers pass binary file objects
            if not chunk:
                break
            counts[channel] += len(chunk)
            remaining = maximum - len(buffer)
            if remaining > 0:
                buffer.extend(chunk[:remaining])
    finally:
        pipe.close()  # type: ignore[attr-defined]  # reason: the pipe is typed as object; callers pass binary file objects


def _signal_group(process_group: int, signum: int) -> bool:
    """Send *signum* to a process group; False when there is nothing left to signal.

    ``ProcessLookupError`` means the group is gone. macOS also answers ``EPERM``
    (``PermissionError``) for a group whose members are exiting or already zombies,
    which is the same situation for our purposes: the group cannot be signalled
    any further, and treating it as an execution failure would misreport a run
    that completed normally as exit 127.
    """
    try:
        os.killpg(process_group, signum)
    except ProcessLookupError, PermissionError:
        return False
    return True


def _terminate_group(
    process: subprocess.Popen[bytes],
    grace_seconds: float = 2.0,
    *,
    stop: threading.Event | None = None,
) -> bool:
    """SIGTERM the group, wait up to *grace_seconds*, then SIGKILL; True when SIGKILL was sent.

    When *stop* is set during the grace (a Ctrl+C), the wait ends at once and SIGKILL follows.
    An owned run signals only through its retained kernel handles, never a numeric group.
    """
    group = getattr(process, "_pitwall_owned_group", None)
    if isinstance(group, OwnedProcesses):
        return group.terminate(grace_seconds, stop)
    if process.poll() is not None:
        return False
    if not _signal_group(process.pid, signal.SIGTERM):
        return False
    deadline = time.monotonic() + grace_seconds
    while process.poll() is None and time.monotonic() < deadline:
        if stop is not None and stop.is_set():
            break
        time.sleep(0.02)
    if process.poll() is None:
        return _signal_group(process.pid, signal.SIGKILL)
    return False


def _terminate_remaining_group(process_group: int, grace_seconds: float = 2.0) -> None:
    """Reap grandchildren that outlive a normally exiting group leader."""
    if not _signal_group(process_group, signal.SIGTERM):
        return
    deadline = time.monotonic() + grace_seconds
    while time.monotonic() < deadline:
        if not _signal_group(process_group, 0):
            return
        time.sleep(0.02)
    _signal_group(process_group, signal.SIGKILL)


def _finish_group(process: subprocess.Popen[bytes]) -> None:
    """After the leader exits: reap stragglers, by retained handle when the run owns them."""
    group = getattr(process, "_pitwall_owned_group", None)
    if isinstance(group, OwnedProcesses):
        group.terminate(2.0)
    else:
        _terminate_remaining_group(process.pid)


def _close_owned_group(process: subprocess.Popen[bytes]) -> None:
    control = getattr(process, "_pitwall_guardian_control", None)
    if control is not None:
        if process.returncode is not None:
            _guardian_receipt(process)
        control.close()
    group = getattr(process, "_pitwall_owned_group", None)
    if isinstance(group, OwnedProcesses):
        group.close()


def _reap_group(process: subprocess.Popen[bytes]) -> None:
    """Terminate the child's group (SIGTERM, grace, SIGKILL), reap it, then its stragglers."""
    _terminate_group(process)
    if getattr(process, "_pitwall_owned_group", None) is not None:
        try:
            process.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            # Keep the owned Popen alive and reap its eventual exit without blocking the caller.
            threading.Thread(target=process.wait, daemon=True).start()
            _close_owned_group(process)
            return
    else:
        process.wait()
    _finish_group(process)
    _close_owned_group(process)


class _SigintDeferral:
    """The SIGINT handler installed while a deferral is active; it only records the signal.

    The recorded state lives on the installed handler itself, so ``interrupt_pending`` can
    read it from anywhere in the process without module-level state.
    """

    def __init__(self, event: threading.Event) -> None:
        self.event = event

    def __call__(self, _signum: int, _frame: object) -> None:
        self.event.set()


def interrupt_pending() -> bool:
    """True when an active deferral has recorded a Ctrl+C its supervisor has not acted on.

    Work that runs inside a supervised run (``watch`` callbacks such as user hooks) checks
    this between steps so the supervisor can act on the Ctrl+C as soon as the current
    step ends. Outside a deferral, and on any thread but the main one, it is always False.
    """

    if threading.current_thread() is not threading.main_thread():
        # A deferral only ever belongs to the main thread's run (see below); work on
        # another thread must not act on that run's Ctrl+C.
        return False
    handler = signal.getsignal(signal.SIGINT)
    return isinstance(handler, _SigintDeferral) and handler.event.is_set()


def _defer_interactive_sigint(deferred: threading.Event) -> Callable[[], None] | None:
    """Record SIGINT in *deferred* instead of raising, and return the undo callable.

    Only the main thread with Python's default handler is changed: KeyboardInterrupt
    never reaches another thread, and an inherited SIG_IGN or a caller's own handler
    is left alone. Python handlers reset to SIG_DFL across exec, so the child is unaffected.
    """

    if threading.current_thread() is not threading.main_thread():
        return None
    if signal.getsignal(signal.SIGINT) is not signal.default_int_handler:
        return None
    previous = signal.signal(signal.SIGINT, _SigintDeferral(deferred))

    def restore() -> None:
        signal.signal(signal.SIGINT, previous)

    return restore


@contextlib.contextmanager
def _sigint_deferred() -> Iterator[threading.Event]:
    """While active, an interactive Ctrl+C only sets the yielded event (see above)."""
    deferred = threading.Event()
    restore = _defer_interactive_sigint(deferred)
    try:
        yield deferred
    finally:
        if restore is not None:
            restore()


def _start_supervised(
    argv: list[str],
    *,
    env: Mapping[str, str],
    cwd: Path | None,
    stdin_pipe: bool,
    make_threads: Callable[[subprocess.Popen[bytes]], list[threading.Thread]],
    owned: bool = False,
) -> tuple[subprocess.Popen[bytes], list[threading.Thread]]:
    """Start the child in its own process group, then its I/O threads.

    With *owned*, on Linux the group leader is a per-run guardian (linux_guardian.py) holding
    pidfds for the whole tree, so the run can later prove which processes it cleaned up.

    Callers hold ``_sigint_deferred`` around this, because a Ctrl+C between fork and
    exec would otherwise escape Popen with the child already running. If anything
    fails once the child exists (Thread.start can raise RuntimeError when threads
    run out), the child's group is reaped before the error propagates.
    """

    child_env = dict(env)
    if cwd is not None:
        # Popen changes the directory but not PWD. A harness that reads PWD (opencode
        # does) would otherwise work in the caller's checkout instead of *cwd*.
        child_env["PWD"] = str(cwd)
    control = child_control = None
    nonce = uuid.uuid4().hex
    command = argv
    if owned and sys.platform == "linux":
        control, child_control = socket.socketpair()
        command = [
            sys.executable,
            "-I",
            str(Path(__file__).with_name("linux_guardian.py")),
            str(child_control.fileno()),
            nonce,
            *argv,
        ]
    try:
        process = subprocess.Popen(
            command,
            stdin=subprocess.PIPE if stdin_pipe else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=child_env,
            cwd=cwd,
            # A dedicated process group is the cancellation boundary.  A new
            # session is unnecessary and macOS can reject setsid() with EPERM;
            # setpgid(0, 0) preserves group supervision without that constraint.
            process_group=0,
            pass_fds=() if child_control is None else (child_control.fileno(),),
        )
    except BaseException:
        if control is not None:
            control.close()
        raise
    finally:
        if child_control is not None:
            child_control.close()
    if control is not None:
        owned_group = OwnedProcesses(process.pid)
        process._pitwall_owned_group = owned_group  # type: ignore[attr-defined]  # reason: private lifetime-bound cleanup handles
        process._pitwall_guardian_control = control  # type: ignore[attr-defined]  # reason: private per-run channel; never inherited by harness
        process._pitwall_guardian_nonce = nonce  # type: ignore[attr-defined]  # reason: bind control receipt to this launch
        try:
            control.settimeout(5.0)
            data = bytearray()
            while len(data) <= 4096:
                chunk = control.recv(1)
                if not chunk:
                    break
                data.extend(chunk)
                if chunk == b"\n":
                    break
            ready = json.loads(data)
            if (
                ready
                != {"phase": "ready", "nonce": nonce, "guardian_identity": owned_group.identity}
                or owned_group.uncertain
                or owned_group.identity is None
            ):
                raise RuntimeError("owned guardian startup refused")
        except OSError, ValueError, RuntimeError:
            _reap_group(process)
            raise RuntimeError("owned guardian startup refused") from None
    try:
        threads = make_threads(process)
        for thread in threads:
            thread.start()
        if control is not None:
            control.sendall(b"S")
    except BaseException:  # reason: any failure after the child exists must not orphan it
        _reap_group(process)
        raise
    return process, threads


def run_bounded_capture(
    argv: list[str],
    *,
    env: Mapping[str, str],
    timeout_seconds: float,
    max_bytes: int,
    cwd: Path | None = None,
    stdin: bytes | None = None,
) -> BoundedCaptureResult:
    """Run a command while draining both streams and retaining at most ``max_bytes`` each."""

    if max_bytes < 0:
        raise ValueError("max_bytes must be non-negative")
    stdout = bytearray()
    stderr = bytearray()
    counts = {"stdout": 0, "stderr": 0}

    def make_threads(process: subprocess.Popen[bytes]) -> list[threading.Thread]:
        assert process.stdout is not None and process.stderr is not None
        threads = [
            threading.Thread(
                target=_capture_bounded,
                args=(process.stdout, stdout, max_bytes, counts, "stdout"),
                daemon=True,
            ),
            threading.Thread(
                target=_capture_bounded,
                args=(process.stderr, stderr, max_bytes, counts, "stderr"),
                daemon=True,
            ),
        ]
        if stdin is not None:
            assert process.stdin is not None
            threads.append(threading.Thread(target=_feed, args=(process.stdin, stdin), daemon=True))
        return threads

    process: subprocess.Popen[bytes] | None = None
    timed_out = False
    try:
        with _sigint_deferred() as deferred:
            process, threads = _start_supervised(
                argv, env=env, cwd=cwd, stdin_pipe=stdin is not None, make_threads=make_threads
            )
        if deferred.is_set():
            raise KeyboardInterrupt
        try:
            process.wait(timeout=timeout_seconds)
        except subprocess.TimeoutExpired:
            timed_out = True
            _terminate_group(process)
            process.wait()
    except KeyboardInterrupt:
        if process is None:
            raise
        # The child runs in its own group, so the terminal's SIGINT never reaches it.
        # Reap it before the interrupt continues; these callers have no 130 contract.
        _reap_group(process)
        raise
    _terminate_remaining_group(process.pid)
    for thread in threads:
        thread.join(timeout=5)
    return BoundedCaptureResult(
        returncode=process.returncode,
        stdout=bytes(stdout),
        stderr=bytes(stderr),
        stdout_bytes=counts["stdout"],
        stderr_bytes=counts["stderr"],
        stdout_truncated=counts["stdout"] > len(stdout),
        stderr_truncated=counts["stderr"] > len(stderr),
        timed_out=timed_out,
    )


def run_process(
    argv: list[str],
    *,
    env: Mapping[str, str],
    stdin: bytes | None,
    stdout_path: Path,
    stderr_path: Path,
    timeout_seconds: float,
    cwd: Path,
    output_callback: OutputCallback | None = None,
    terminal_stdout_fd: int | None = 1,
    terminal_stderr_fd: int | None = 2,
    abort_event: threading.Event | None = None,
    abort_grace_seconds: float = 10.0,
    watch: Callable[[], None] | None = None,
    on_start: Callable[[int], None] | None = None,
    capture_cleanup: bool = False,
) -> ProcessResult:
    """Run *argv* in its own process group until it exits, times out, or is aborted.

    *on_start*, when given, receives the child's pid (also its process-group id) once it runs.
    *capture_cleanup* runs the child under an owned guardian and returns cleanup evidence.
    """
    started = time.monotonic()
    counts = {"stdout": 0, "stderr": 0}
    timed_out = False
    cancelled = False
    aborted = False
    killed = False
    cleanup: dict[str, Any] | None = None

    def make_threads(process: subprocess.Popen[bytes]) -> list[threading.Thread]:
        assert process.stdout is not None and process.stderr is not None
        threads = [
            threading.Thread(
                target=_pump,
                args=(
                    process.stdout,
                    stdout_path,
                    terminal_stdout_fd,
                    "stdout",
                    output_callback,
                    counts,
                ),
                daemon=True,
            ),
            threading.Thread(
                target=_pump,
                args=(
                    process.stderr,
                    stderr_path,
                    terminal_stderr_fd,
                    "stderr",
                    output_callback,
                    counts,
                ),
                daemon=True,
            ),
        ]
        if stdin is not None:
            assert process.stdin is not None
            threads.append(threading.Thread(target=_feed, args=(process.stdin, stdin), daemon=True))
        return threads

    process: subprocess.Popen[bytes] | None = None
    # For the whole run, including the shutdown grace after a cancel, an interactive
    # Ctrl+C only sets *deferred*: the loop below turns it into a cancel, and a second
    # (held-key) Ctrl+C cannot cut the SIGTERM-grace-SIGKILL sequence short and orphan
    # the harness. A caller's own SIGINT handler can still raise KeyboardInterrupt.
    with _sigint_deferred() as deferred:
        try:
            process, threads = _start_supervised(
                argv,
                env=env,
                cwd=cwd,
                stdin_pipe=stdin is not None,
                make_threads=make_threads,
                owned=capture_cleanup,
            )
            cleanup_identity = None
            if capture_cleanup:
                # An identity probe that timed out proves nothing, and the proof then refuses.
                with contextlib.suppress(OSError):
                    cleanup_identity = process_identity(process.pid)
            escaped = _escaped_descendants(process.pid) if capture_cleanup else False
            if on_start is not None:
                try:
                    on_start(process.pid)
                except BaseException:  # reason: a failed record must not orphan the running child
                    _reap_group(process)
                    raise
            next_watch = time.monotonic()
            while process.poll() is None:
                group = getattr(process, "_pitwall_owned_group", None)
                if isinstance(group, OwnedProcesses):
                    group.capture()
                if deferred.is_set():
                    raise KeyboardInterrupt
                now = time.monotonic()
                if now - started >= timeout_seconds:
                    timed_out = True
                    escaped = escaped or (capture_cleanup and _escaped_descendants(process.pid))
                    _terminate_group(process)
                    break
                if abort_event is not None and abort_event.is_set():
                    aborted = True
                    escaped = escaped or (capture_cleanup and _escaped_descendants(process.pid))
                    # A Ctrl+C during the abort's grace ends it at once (SIGKILL) and
                    # the run reports a cancel, not the abort's 143/137.
                    killed = _terminate_group(process, abort_grace_seconds, stop=deferred)
                    cancelled = deferred.is_set()
                    break
                if watch is not None and now >= next_watch:
                    escaped = escaped or (capture_cleanup and _escaped_descendants(process.pid))
                    watch()
                    next_watch = now + 1.0
                time.sleep(0.02)
        except KeyboardInterrupt:
            if process is None:
                raise
            cancelled = True
            _terminate_group(process)
        if capture_cleanup and getattr(process, "_pitwall_guardian_control", None) is not None:
            try:
                process.wait(timeout=2.0)
                return_code = _harness_returncode(process)
            except subprocess.TimeoutExpired:
                return_code = 1
                threading.Thread(target=process.wait, daemon=True).start()
        else:
            return_code = process.wait()
        _finish_group(process)
        if capture_cleanup:
            cleanup = _reconcile_cleanup(process, cleanup_identity, escaped)
            receipt = _guardian_receipt(process)
            killed = killed or (receipt is not None and bool(receipt["killed"]))
        _close_owned_group(process)
        for thread in threads:
            thread.join(timeout=5)
    # A Ctrl+C after the loop's last check (the child exited in the same tick, or it
    # landed during the final wait, the straggler reap or the joins) still cancels the
    # run, unless the run had already ended as a timeout or an abort.
    if deferred.is_set() and not (timed_out or aborted):
        cancelled = True
    child_signal = -return_code if return_code < 0 else None
    exit_code = (
        124
        if timed_out
        else 130
        if cancelled
        else 128 + child_signal
        if child_signal
        # A child that exits 0 when told to stop (Codex does) was still cancelled.
        else 128 + int(signal.SIGTERM)
        if aborted and return_code == 0
        else return_code
    )
    return ProcessResult(
        exit_code=max(0, min(255, exit_code)),
        signal=child_signal,
        timed_out=timed_out,
        cancelled=cancelled,
        wall_ms=max(0, int((time.monotonic() - started) * 1000)),
        stdout_bytes=counts["stdout"],
        stderr_bytes=counts["stderr"],
        aborted=aborted,
        killed=killed,
        cleanup=cleanup,
    )
