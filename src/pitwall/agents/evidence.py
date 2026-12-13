"""Per-repository gate evidence store and uncapped gate-run log (spec 5.2).

The evidence store is one JSON document rewritten atomically under an advisory
lock; the gate-run log is append-only JSONL opened with ``O_APPEND``. Every
entry read back is validated: anything an executor could have written is
untrusted, and a corrupt store raises with its path instead of being repaired.
"""

from __future__ import annotations

import contextlib
import copy
import fcntl
import json
import os
import re
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from .gate_config import GateConfig
from .result import POLICY_VERSION
from .run_store import atomic_write_bytes, atomic_write_json, ensure_private_directory

__all__ = [
    "EvidenceCorruptError",
    "EvidenceEntry",
    "EvidenceError",
    "EvidenceSnapshot",
    "EvidenceStore",
    "GateRunLog",
]

_FILE_MODE = 0o600
_SCHEMA_VERSION = 1
_SHA = re.compile(r"[0-9a-f]{7,64}")
_KINDS = frozenset({"quick", "full", "merge-tip"})
_WRITER = "orchestrator"


class EvidenceError(ValueError):
    """An invalid evidence entry or store."""


class EvidenceCorruptError(EvidenceError):
    """The store on disk is not the document this module writes."""


def _moment(value: Any) -> datetime | None:
    """Parse an ISO timestamp, treating a missing offset as UTC; ``None`` if invalid."""

    if not isinstance(value, str) or not value:
        return None
    text = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise EvidenceError(message)


def _validate_commands(value: Any) -> tuple[dict[str, Any], ...]:
    _require(isinstance(value, (list, tuple)), "commands must be a list")
    commands: list[dict[str, Any]] = []
    for index, item in enumerate(value):
        label = f"commands[{index}]"
        _require(isinstance(item, Mapping), f"{label} must be an object")
        argv = item.get("argv")
        _require(
            isinstance(argv, (list, tuple))
            and bool(argv)
            and all(isinstance(argument, str) and argument for argument in argv),
            f"{label}.argv must be a non-empty list of non-empty strings",
        )
        exit_code = item.get("exitCode")
        _require(
            type(exit_code) is int and 0 <= exit_code <= 255,
            f"{label}.exitCode must be an integer between 0 and 255",
        )
        for name in ("stdout", "stderr"):
            if name in item:
                _require(isinstance(item[name], str), f"{label}.{name} must be a string")
        for name in ("stdoutBytes", "stderrBytes", "wallMs"):
            if name in item:
                _require(
                    type(item[name]) is int and item[name] >= 0,
                    f"{label}.{name} must be a non-negative integer",
                )
        for name in ("stdoutTruncated", "stderrTruncated"):
            if name in item:
                _require(isinstance(item[name], bool), f"{label}.{name} must be a boolean")
        commands.append(dict(item))
    return tuple(commands)


def _validate_changed_paths(value: Any) -> tuple[str, ...]:
    _require(isinstance(value, (list, tuple)), "changedPaths must be a list")
    changed: list[str] = []
    for path in value:
        _require(
            isinstance(path, str) and bool(path) and not Path(path).is_absolute(),
            "changedPaths entries must be non-empty relative strings",
        )
        changed.append(path)
    return tuple(changed)


@dataclass(frozen=True, slots=True)
class EvidenceEntry:
    """One gate run's verdict, as written by the orchestrator."""

    sha: str
    clean: bool
    kind: str
    commands: tuple[Mapping[str, Any], ...]
    setup_hash: str
    writer: str
    task_id: str
    dispatch_id: str
    round: int
    at: str
    changed_paths: tuple[str, ...]
    green: bool
    tampered: bool
    policy_version: int = POLICY_VERSION

    def approves(self, config: GateConfig, task_id: str, dispatch_id: str) -> bool:
        """A cached verdict must describe this exact operation, including its commands."""
        commands = config.full if self.kind == "full" else config.quick
        actual = tuple(tuple(record["argv"]) for record in self.commands)
        expected = tuple(command.argv for command in commands)
        return (
            self.green
            and self.clean
            and not self.tampered
            and self.policy_version == POLICY_VERSION
            and self.setup_hash == config.setup_hash()
            and (self.task_id, self.dispatch_id) == (task_id, dispatch_id)
            and bool(expected)
            and actual in (expected, tuple(command.argv for command in config.setup) + expected)
            and all(record["exitCode"] == 0 for record in self.commands)
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "sha": self.sha,
            "policyVersion": self.policy_version,
            "clean": self.clean,
            "kind": self.kind,
            "commands": [dict(command) for command in self.commands],
            "setupHash": self.setup_hash,
            "writer": self.writer,
            "taskId": self.task_id,
            "dispatchId": self.dispatch_id,
            "round": self.round,
            "at": self.at,
            "changedPaths": list(self.changed_paths),
            "green": self.green,
            "tampered": self.tampered,
        }

    @classmethod
    def from_dict(cls, value: Any) -> EvidenceEntry:
        _require(isinstance(value, Mapping), "evidence entry must be an object")
        expected = {
            "sha",
            "clean",
            "kind",
            "commands",
            "setupHash",
            "writer",
            "taskId",
            "dispatchId",
            "round",
            "at",
            "changedPaths",
            "green",
            "tampered",
        }
        policy = value.get("policyVersion", 1)
        _require(type(policy) is int and policy > 0, "invalid gate policy")
        if "policyVersion" in value:
            expected.add("policyVersion")
        _require(
            set(value) == expected,
            f"evidence entry fields mismatch: missing={sorted(expected - set(value))} "
            f"extra={sorted(set(value) - expected)}",
        )
        _require(
            isinstance(value["sha"], str) and _SHA.fullmatch(value["sha"]) is not None,
            "sha must be 7 to 64 lowercase hex characters",
        )
        for name in ("clean", "green", "tampered"):
            _require(isinstance(value[name], bool), f"{name} must be a boolean")
        _require(value["kind"] in _KINDS, "kind must be quick, full, or merge-tip")
        _require(
            isinstance(value["writer"], str) and value["writer"] == _WRITER,
            "writer must be orchestrator",
        )
        _require(
            isinstance(value["setupHash"], str) and bool(value["setupHash"]),
            "setupHash must be a non-empty string",
        )
        for name in ("taskId", "dispatchId"):
            _require(
                isinstance(value[name], str) and bool(value[name]),
                f"{name} must be a non-empty string",
            )
        _require(
            type(value["round"]) is int and value["round"] >= 0,
            "round must be a non-negative integer",
        )
        _require(_moment(value["at"]) is not None, "at must be an ISO timestamp")
        return cls(
            sha=value["sha"],
            policy_version=policy,
            clean=value["clean"],
            kind=value["kind"],
            commands=_validate_commands(value["commands"]),
            setup_hash=value["setupHash"],
            writer=value["writer"],
            task_id=value["taskId"],
            dispatch_id=value["dispatchId"],
            round=value["round"],
            at=value["at"],
            changed_paths=_validate_changed_paths(value["changedPaths"]),
            green=value["green"],
            tampered=value["tampered"],
        )


@dataclass(frozen=True, slots=True)
class EvidenceSnapshot:
    """The evidence store as read before a run, for later reconciliation."""

    text: str
    entries: tuple[dict[str, Any], ...]
    valid: bool


def _parse_document(raw: bytes, path: Path) -> dict[str, Any]:
    try:
        document = json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise EvidenceCorruptError(f"corrupt evidence store {path}: {exc}") from exc
    if (
        not isinstance(document, dict)
        or document.get("schemaVersion") != _SCHEMA_VERSION
        or not isinstance(document.get("entries"), list)
        or not all(isinstance(entry, Mapping) for entry in document["entries"])
    ):
        raise EvidenceCorruptError(
            f"corrupt evidence store {path}: not a schema {_SCHEMA_VERSION} document"
        )
    return document


def _align(
    before: Sequence[dict[str, Any]], after: Sequence[dict[str, Any]], *, cap: int
) -> int | None:
    """Return the smallest k where ``after`` is ``before`` with its first k entries trimmed.

    k > 0 is only legitimate when ``after`` is a full ``cap``-length document,
    which is exactly what :meth:`EvidenceStore.append` leaves after trimming the
    oldest entries. Returns ``None`` when no such alignment exists.
    """

    limit = len(before)
    for k in range(limit + 1):
        if k > 0 and len(after) != cap:
            return None
        if tuple(after[: limit - k]) == tuple(before[k:]):
            return k
    return None


class EvidenceStore:
    """The capped ``gate-evidence.json`` document for one repository."""

    FILE_NAME = "gate-evidence.json"
    LOCK_NAME = ".gate-evidence.lock"

    def __init__(self, directory: Path, *, cap: int = 200) -> None:
        _require(type(cap) is int and cap >= 1, "cap must be a positive integer")
        self.directory = Path(directory)
        self.cap = cap
        self.path = self.directory / self.FILE_NAME

    @contextmanager
    def _locked(self) -> Iterator[None]:
        ensure_private_directory(self.directory)
        descriptor = os.open(self.directory / self.LOCK_NAME, os.O_RDWR | os.O_CREAT, _FILE_MODE)
        try:
            os.fchmod(descriptor, _FILE_MODE)
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            yield
        finally:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_UN)
            finally:
                os.close(descriptor)

    def _read_document(self) -> dict[str, Any]:
        try:
            raw = self.path.read_bytes()
        except FileNotFoundError:
            return {"schemaVersion": _SCHEMA_VERSION, "entries": []}
        return _parse_document(raw, self.path)

    def append(self, entry: EvidenceEntry) -> None:
        if not isinstance(entry, EvidenceEntry):
            raise TypeError("append expects an EvidenceEntry")
        with self._locked():
            document = self._read_document()
            entries = document["entries"]
            entries.append(entry.to_dict())
            if len(entries) > self.cap:
                del entries[: len(entries) - self.cap]
            atomic_write_json(self.path, document)

    def latest(self, sha: str, kind: str, *, setup_hash: str | None = None) -> EvidenceEntry | None:
        document = self._read_document()
        for raw in reversed(document["entries"]):
            if raw.get("sha") != sha or raw.get("kind") != kind:
                continue
            if setup_hash is not None and raw.get("setupHash") != setup_hash:
                continue
            return EvidenceEntry.from_dict(raw)
        return None

    def text(self) -> str:
        """The store's exact text, or ``""`` before it has ever been written."""

        try:
            return self.path.read_bytes().decode("utf-8", errors="surrogateescape")
        except FileNotFoundError:
            return ""

    def snapshot(self) -> EvidenceSnapshot:
        """The store's exact text and raw entries for a later :meth:`reconcile`."""

        try:
            raw = self.path.read_bytes()
        except FileNotFoundError:
            return EvidenceSnapshot(text="", entries=(), valid=True)
        text = raw.decode("utf-8", errors="surrogateescape")
        try:
            document = _parse_document(raw, self.path)
        except EvidenceCorruptError:
            return EvidenceSnapshot(text=text, entries=(), valid=False)
        return EvidenceSnapshot(
            text=text,
            entries=tuple(copy.deepcopy(dict(entry)) for entry in document["entries"]),
            valid=True,
        )

    def reconcile(self, snapshot: EvidenceSnapshot, *, sha: str, kind: str) -> bool:
        """Repair a store that diverged from *snapshot*; return whether it was tampered with.

        The whole comparison and any repair happen under the store lock, so they
        never interleave with another writer's :meth:`append` or :meth:`restore`.
        A legitimate append by another writer is tolerated unless it appends a
        verdict for the very commit and kind this run is gating.
        """

        if not isinstance(snapshot, EvidenceSnapshot):
            raise TypeError("reconcile expects an EvidenceSnapshot")
        with self._locked():
            if not snapshot.valid:
                if self.text() != snapshot.text:
                    self._restore_locked(snapshot.text)
                    return True
                return False
            try:
                document = self._read_document()
            except EvidenceCorruptError:
                self._restore_locked(snapshot.text)
                return True
            before = snapshot.entries
            after = document["entries"]
            trimmed = _align(before, after, cap=self.cap)
            if trimmed is None:
                # Neither an append nor a ``cap`` trim explains the difference.
                # Fail closed: restore the snapshot exactly. Any legitimate append
                # made concurrently inside this window is lost by design.
                self._restore_locked(snapshot.text)
                return True
            appended = after[len(before) - trimmed :]
            forged = [
                entry for entry in appended if entry.get("sha") == sha and entry.get("kind") == kind
            ]
            if not forged:
                return False
            kept = list(after[: len(before) - trimmed]) + [
                entry
                for entry in appended
                if not (entry.get("sha") == sha and entry.get("kind") == kind)
            ]
            document["entries"] = kept
            atomic_write_json(self.path, document)
            return True

    def restore(self, text: str) -> None:
        """Put back the exact text taken by :meth:`text`."""

        if not isinstance(text, str):
            raise TypeError("restore expects text")
        with self._locked():
            self._restore_locked(text)

    def _restore_locked(self, text: str) -> None:
        if text == "":
            with contextlib.suppress(FileNotFoundError):
                self.path.unlink()
            return
        atomic_write_bytes(self.path, text.encode("utf-8", errors="surrogateescape"))


class GateRunLog:
    """The uncapped ``gate-runs.jsonl`` history beside the evidence store."""

    LOG_NAME = "gate-runs.jsonl"
    ARCHIVE_NAME = "gate-runs.archive.jsonl"

    def __init__(self, directory: Path) -> None:
        self.directory = Path(directory)
        self.path = self.directory / self.LOG_NAME
        self.archive_path = self.directory / self.ARCHIVE_NAME

    @staticmethod
    def _payload(row: Mapping[str, Any]) -> bytes:
        return (json.dumps(row, separators=(",", ":"), sort_keys=True) + "\n").encode("utf-8")

    @classmethod
    def _append_rows(cls, path: Path, rows: Sequence[Mapping[str, Any]]) -> None:
        ensure_private_directory(path.parent)
        descriptor = os.open(path, os.O_RDWR | os.O_CREAT | os.O_APPEND, _FILE_MODE)
        try:
            os.fchmod(descriptor, _FILE_MODE)
            size = os.fstat(descriptor).st_size
            if size and os.pread(descriptor, 1, size - 1) != b"\n":
                os.write(descriptor, b"\n")
            for row in rows:
                os.write(descriptor, cls._payload(row))
        finally:
            os.close(descriptor)

    def append(self, row: Mapping[str, Any]) -> None:
        if not isinstance(row, Mapping):
            raise TypeError("append expects a mapping")
        if not isinstance(row.get("at"), str) or not row["at"]:
            raise ValueError("gate-run row needs an at timestamp")
        self._append_rows(self.path, [row])

    def rows(self, *, since: str | None = None) -> Iterator[dict[str, Any]]:
        since_moment = _moment(since)
        try:
            with self.path.open("r", encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        row = json.loads(line)
                    except json.JSONDecodeError:
                        continue  # a half line left by a dead writer
                    if not isinstance(row, dict):
                        continue
                    if since is not None:
                        at = row.get("at")
                        if since_moment is not None:
                            moment = _moment(at)
                            if moment is None or moment < since_moment:
                                continue
                        elif not isinstance(at, str) or at < since:
                            continue
                    yield row
        except FileNotFoundError:
            return

    def rotate(self, *, now: str, keep_days: int = 400) -> int:
        """Move rows older than ``keep_days`` to the archive; return how many moved."""

        _require(type(keep_days) is int and keep_days >= 0, "keep_days must be non-negative")
        now_moment = _moment(now)
        if now_moment is None:
            raise ValueError(f"now is not an ISO timestamp: {now!r}")
        cutoff = now_moment - timedelta(days=keep_days)

        try:
            text = self.path.read_bytes().decode("utf-8", errors="replace")
        except FileNotFoundError:
            return 0
        kept: list[dict[str, Any]] = []
        moved: list[dict[str, Any]] = []
        for line in text.splitlines():
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(row, dict):
                continue
            moment = _moment(row.get("at"))
            if moment is not None and moment < cutoff:
                moved.append(row)
            else:
                kept.append(row)
        if not moved:
            return 0
        self._append_rows(self.archive_path, moved)
        atomic_write_bytes(self.path, b"".join(self._payload(row) for row in kept))
        return len(moved)
