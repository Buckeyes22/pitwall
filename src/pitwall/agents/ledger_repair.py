"""Durable per-run reporting outbox. Repair never loads a harness."""

from __future__ import annotations

import fcntl
import json
import os
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .run_store import (
    FILE_MODE,
    atomic_write_json,
    ensure_private_directory,
    ledger_path,
    state_root,
)


def _key(record: Mapping[str, Any]) -> tuple[Any, ...]:
    return tuple(record.get(k) for k in ("dispatch_id", "attempt", "event"))


def _append(path: Path, record: dict[str, Any], *, repair: bool) -> None:
    ensure_private_directory(path.parent)
    data = (json.dumps(record, separators=(",", ":"), sort_keys=True) + "\n").encode()
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_APPEND, FILE_MODE)
    with os.fdopen(fd, "a+b") as stream:
        fcntl.flock(fd, fcntl.LOCK_EX)
        if repair:
            stream.seek(0)
            for line in stream:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict) and _key(row) == _key(record):
                    os.fsync(fd)
                    return
        start = stream.seek(0, os.SEEK_END)
        if start and os.pread(fd, 1, start - 1) != b"\n":
            data = b"\n" + data
        try:
            if os.write(fd, data) != len(data):
                raise OSError("short ledger write")
        except OSError:
            os.ftruncate(fd, start)
            raise
        os.fsync(fd)


def _deliver(
    env: Mapping[str, str], run: Path, record: dict[str, Any], *, repair: bool, staged: bool = False
) -> None:
    name = f"ledger-{record['attempt']}-{record['event']}.json"
    pending = run / name
    with os.fdopen(
        os.open(run / "ledger.lock", os.O_APPEND | os.O_WRONLY | os.O_CREAT, FILE_MODE), "a"
    ) as lock:
        os.fchmod(lock.fileno(), FILE_MODE)
        fcntl.flock(lock, fcntl.LOCK_EX)
        if (repair or staged) and not pending.exists():
            return
        if not repair and not staged:
            atomic_write_json(pending, record)
        _append(ledger_path(env), record, repair=repair)
        pending.unlink()


def publish(
    env: Mapping[str, str], record: dict[str, Any], *, staged: bool = False
) -> dict[str, Any]:
    run = state_root(env) / "runs" / record["dispatch_id"]
    try:
        if run.is_dir():
            _deliver(env, run, record, repair=False, staged=staged)
        else:
            _append(ledger_path(env), record, repair=False)
    except OSError:
        pending = run / f"ledger-{record['attempt']}-{record['event']}.json"
        status = "deferred" if pending.is_file() else "failed"
        print(
            f"pitwall agents: ledger append {status} for {record['event']}, inspect the private run before repair",
            file=sys.stderr,
        )
        return {**record, "persistence": status}
    return record


def reconcile(env: Mapping[str, str], run: Path) -> None:
    for pending in sorted(run.glob("ledger-*-*.json")):
        try:
            row = json.loads(pending.read_bytes())
        except FileNotFoundError:
            continue
        if (
            not isinstance(row, dict)
            or row.get("dispatch_id") != run.name
            or type(row.get("attempt")) is not int
            or row.get("event") not in ("finished", "started", "paused")
            or pending.name != f"ledger-{row['attempt']}-{row['event']}.json"
        ):
            raise ValueError("invalid pending event")
        if row["event"] == "finished":
            from .result import validate_result

            result = json.loads((run / "result.json").read_bytes())
            validate_result(result)
            if result["dispatchId"] != run.name or row.get("exit") != result["exitCode"]:
                raise ValueError("terminal row lacks a matching result")
        _deliver(env, run, row, repair=True)
