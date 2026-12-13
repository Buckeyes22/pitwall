"""Run configured gate commands and record commit-bound evidence (spec 5.2).

The gate runner is a trust boundary: the commands in the snapshot are the
maintainer's own, but they execute inside a worktree an executor can write to.
A command may rewrite the evidence store, move ``HEAD`` or leave a dirty tree.
Every one of those outcomes must end as a red result; a run that was voided is
never green.
"""

from __future__ import annotations

import fcntl
import os
import time
from collections.abc import Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from .evidence import EvidenceEntry, EvidenceStore, GateRunLog
from .failure_signature import normalize_first_error, signature
from .gate_config import DEFAULT_TIMEOUT_SECONDS, GateCommand, GateConfig
from .process import run_bounded_capture
from .run_store import ensure_private_directory, utc_now

__all__ = ["GateResult", "GateSlot", "NoGatesConfigured", "run_gates"]

MAX_CAPTURE_BYTES = 1024 * 1024
_OUTPUT_TAIL_CHARS = 4000
_GIT_TIMEOUT_SECONDS = 60.0
_FILE_MODE = 0o600
_KINDS = frozenset({"quick", "full", "merge-tip"})


class NoGatesConfigured(RuntimeError):
    """No gate commands are configured for the requested kind."""


class GateSlot(AbstractContextManager[int]):
    """A per-repository gate slot held with a blocking ``flock``.

    The first free ``slot-<n>.lock`` in ``directory`` is acquired without
    blocking. When every slot is busy the caller blocks on slot zero, so runs
    never exceed ``slots`` at once.
    """

    def __init__(self, directory: Path, slots: int) -> None:
        if isinstance(slots, bool) or not isinstance(slots, int) or slots < 1:
            raise ValueError("slots must be a positive integer")
        self.directory = Path(directory)
        self.slots = slots
        self._descriptor: int | None = None
        self._index: int | None = None

    def _lock_path(self, index: int) -> Path:
        return self.directory / f"slot-{index}.lock"

    def _open(self, index: int) -> int:
        descriptor = os.open(self._lock_path(index), os.O_RDWR | os.O_CREAT, _FILE_MODE)
        try:
            os.fchmod(descriptor, _FILE_MODE)
        except OSError:
            os.close(descriptor)
            raise
        return descriptor

    def __enter__(self) -> int:
        if self._descriptor is not None:
            raise RuntimeError("gate slot is already held")
        ensure_private_directory(self.directory)
        while True:
            for index in range(self.slots):
                descriptor = self._open(index)
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    os.close(descriptor)
                    continue
                self._descriptor = descriptor
                self._index = index
                return index
            descriptor = self._open(0)
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX)
            except BaseException:
                os.close(descriptor)
                raise
            self._descriptor = descriptor
            self._index = 0
            return 0

    def __exit__(self, *exc_info: object) -> Literal[False]:
        descriptor = self._descriptor
        self._descriptor = None
        self._index = None
        if descriptor is None:
            return False
        try:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
        finally:
            os.close(descriptor)
        return False


@dataclass(frozen=True, slots=True)
class GateResult:
    """The evidence entry written by a gate run and its verdict."""

    entry: EvidenceEntry
    green: bool
    output_tail: str


def _command_name(argv: Sequence[str]) -> str:
    return " ".join(argv)


def _decode(result_stdout: bytes, result_stderr: bytes) -> tuple[str, str]:
    return (
        result_stdout.decode("utf-8", errors="replace"),
        result_stderr.decode("utf-8", errors="replace"),
    )


def _git(worktree: Path, env: Mapping[str, str], *args: str) -> tuple[int, str]:
    """Run a git command in the worktree, returning (exit code, combined output)."""

    try:
        result = run_bounded_capture(
            ["git", *args],
            cwd=worktree,
            env=env,
            timeout_seconds=_GIT_TIMEOUT_SECONDS,
            max_bytes=MAX_CAPTURE_BYTES,
        )
    except OSError as exc:
        return 127, str(exc)
    stdout, stderr = _decode(result.stdout, result.stderr)
    exit_code = 124 if result.timed_out else result.returncode
    return exit_code, stdout + stderr


def _head(worktree: Path, env: Mapping[str, str]) -> str | None:
    code, output = _git(worktree, env, "rev-parse", "HEAD")
    text = output.strip()
    return text if code == 0 and text else None


def _is_clean(worktree: Path, env: Mapping[str, str]) -> bool:
    code, output = _git(worktree, env, "status", "--porcelain", "--untracked-files=all")
    return code == 0 and not output.strip()


def _changed_paths(worktree: Path, env: Mapping[str, str], sha: str) -> tuple[str, ...]:
    code, output = _git(
        worktree,
        env,
        "diff-tree",
        "--no-commit-id",
        "--name-only",
        "-r",
        "--root",
        "--diff-merges=first-parent",
        sha,
    )
    if code != 0:
        return ()
    paths: list[str] = []
    for line in output.splitlines():
        path = line.strip()
        if path and path not in paths:
            paths.append(path)
    return tuple(paths)


def _exit_code(returncode: int, *, timed_out: bool) -> int:
    if timed_out:
        return 124
    if returncode < 0:
        return min(255, 128 + (-returncode))
    return min(255, returncode)


def _execute(
    command: GateCommand,
    worktree: Path,
    env: Mapping[str, str],
) -> tuple[dict[str, Any], str]:
    """Run one command, returning its verification record and visible output."""

    started = time.monotonic()
    try:
        result = run_bounded_capture(
            list(command.argv),
            cwd=worktree,
            env=env,
            timeout_seconds=command.timeout_seconds,
            max_bytes=MAX_CAPTURE_BYTES,
        )
        stdout, stderr = _decode(result.stdout, result.stderr)
        exit_code = _exit_code(result.returncode, timed_out=result.timed_out)
        stdout_bytes = result.stdout_bytes
        stderr_bytes = result.stderr_bytes
        stdout_truncated = result.stdout_truncated
        stderr_truncated = result.stderr_truncated
    except OSError as exc:
        exit_code, stdout, stderr = 127, "", str(exc)
        stdout_bytes, stderr_bytes = 0, len(stderr.encode("utf-8"))
        stdout_truncated = stderr_truncated = False
    record: dict[str, Any] = {
        "argv": list(command.argv),
        "exitCode": exit_code,
        "stdout": stdout,
        "stderr": stderr,
        "stdoutBytes": stdout_bytes,
        "stderrBytes": stderr_bytes,
        "stdoutTruncated": stdout_truncated,
        "stderrTruncated": stderr_truncated,
        "wallMs": max(0, int((time.monotonic() - started) * 1000)),
    }
    return record, stdout + stderr


def _top_level_paths(changed_paths: Sequence[str]) -> list[str]:
    return sorted({path.split("/", 1)[0] for path in changed_paths if path})


def _path_counts(changed_paths: Sequence[str]) -> dict[str, int]:
    """Count changed files per top-level path for the inspection scan's area rule."""

    counts: dict[str, int] = {}
    for path in changed_paths:
        if not path:
            continue
        top_level = path.split("/", 1)[0]
        counts[top_level] = counts.get(top_level, 0) + 1
    return counts


def _validated_changed_paths(changed_paths: Sequence[str]) -> tuple[str, ...]:
    """Validate caller-supplied delivery paths and de-duplicate them in order."""

    if isinstance(changed_paths, (str, bytes)) or not isinstance(changed_paths, Sequence):
        raise ValueError("changed_paths must be a sequence of relative paths")
    validated: list[str] = []
    for path in changed_paths:
        if not isinstance(path, str) or not path or Path(path).is_absolute():
            raise ValueError("changed_paths entries must be non-empty relative strings")
        if path not in validated:
            validated.append(path)
    return tuple(validated)


def run_gates(
    env: Mapping[str, str],
    *,
    worktree: Path,
    config: GateConfig,
    kind: str,
    store: EvidenceStore,
    log: GateRunLog,
    task_id: str,
    dispatch_id: str,
    round: int,
    extra: Sequence[Sequence[str]] = (),
    run_setup: bool = False,
    changed_paths: Sequence[str] | None = None,
    slot_dir: Path,
) -> GateResult:
    """Run the gates, append one evidence entry and one gate-run log row.

    Raises :class:`NoGatesConfigured` when the requested kind has no command,
    rather than reporting an unchecked green.
    """

    if kind not in _KINDS:
        raise ValueError(f"kind must be one of {sorted(_KINDS)}")
    if not isinstance(config, GateConfig):
        raise TypeError("config must be a GateConfig")
    provided_paths = None if changed_paths is None else _validated_changed_paths(changed_paths)
    effective = config.with_extra(extra, timeout_seconds=DEFAULT_TIMEOUT_SECONDS)
    commands = effective.full if kind == "full" else effective.quick
    if not commands:
        raise NoGatesConfigured(f"no {kind} gate commands are configured")

    worktree = Path(worktree)
    with GateSlot(Path(slot_dir), effective.slots):
        at = utc_now()
        before = store.snapshot()
        start_sha: str | None = None
        try:
            start_sha = _head(worktree, env)
            if start_sha is None:
                raise RuntimeError(f"cannot read HEAD in {worktree}")
            clean = _is_clean(worktree, env)

            records: list[dict[str, Any]] = []
            output_tail = ""
            failed = False
            failing_command: str | None = None
            first_error: str | None = None

            setup_commands = effective.setup if run_setup else ()
            for command in (*setup_commands, *commands):
                record, visible = _execute(command, worktree, env)
                records.append(record)
                output_tail = (output_tail + visible)[-_OUTPUT_TAIL_CHARS:]
                if record["exitCode"] != 0:
                    failed = True
                    failing_command = _command_name(command.argv)
                    first_error = normalize_first_error(visible)
                    break

            end_sha = _head(worktree, env)
            void = end_sha != start_sha
            clean = clean and _is_clean(worktree, env)
            tampered = store.reconcile(before, sha=start_sha, kind=kind)

            green = not failed and clean and not tampered and not void
            if provided_paths is None:
                changed_paths_for_run = _changed_paths(worktree, env, start_sha)
            else:
                changed_paths_for_run = provided_paths
            entry = EvidenceEntry(
                sha=start_sha,
                clean=clean,
                kind=kind,
                commands=tuple(records),
                setup_hash=effective.setup_hash(),
                writer="orchestrator",
                task_id=task_id,
                dispatch_id=dispatch_id,
                round=round,
                at=at,
                changed_paths=changed_paths_for_run,
                green=green,
                tampered=tampered,
            )
            store.append(entry)
            log.append(
                {
                    "at": at,
                    "taskId": task_id,
                    "dispatchId": dispatch_id,
                    "round": round,
                    "kind": kind,
                    "command": failing_command,
                    "error": first_error,
                    "signature": (
                        signature(failing_command, first_error)
                        if failing_command is not None
                        else None
                    ),
                    "paths": _top_level_paths(changed_paths_for_run),
                    "pathCounts": _path_counts(changed_paths_for_run),
                    "sha": start_sha,
                    "green": green,
                    "void": void,
                }
            )
            return GateResult(entry=entry, green=green, output_tail=output_tail)
        except BaseException:
            # A command that raises must still leave the store reconciled before
            # the exception propagates; an unknown HEAD cannot match a forged sha.
            store.reconcile(before, sha=start_sha or "", kind=kind)
            raise
