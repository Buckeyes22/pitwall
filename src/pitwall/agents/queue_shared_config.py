"""Committed queue configuration shared through ``.pitwall/queue.json`` (audit C10).

The private queue configuration lives beside ``queue.json`` in the state root,
outside the working tree. This module reads the small document a maintainer
commits at ``<repo root>/.pitwall/queue.json`` so a team can share gates, push
thresholds, inspection settings and concurrency limits without sharing the
queue itself. Only those four sections are accepted: ``run.json``, evidence,
merge state and locks can never travel through this file.

``gates`` is the one section that names commands that run, so it is trusted
only when its command argv matches the queue's current setup hash or the caller
passes ``trust=True``. ``inspection`` holds paths and thresholds, not argv, so
it is applied like the other data sections.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .gate_config import GateConfigError, parse_gate_config
from .queue_store import _DEFAULT_PUSH, QueueError, QueueStore

__all__ = ["load_shared", "status", "sync"]

_SCHEMA_VERSION = 1
_SECTIONS = ("gates", "push", "inspection", "concurrency")
_RELATIVE_PATH = Path(".pitwall") / "queue.json"


def _path(repo_root: Path) -> Path:
    return Path(repo_root) / _RELATIVE_PATH


def load_shared(repo_root: Path) -> dict[str, Any] | None:
    """Read the committed configuration, or ``None`` when the file is absent.

    Every structural problem names the file: invalid JSON, a document that is
    not an object, an unknown top-level key and a section that is not an object
    all raise :class:`QueueError`.
    """

    path = _path(repo_root)
    if not path.is_file():
        return None
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise QueueError(f"cannot read {path}: {exc}") from exc
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise QueueError(f"{path} is not valid JSON: {exc}") from exc
    if not isinstance(document, dict):
        raise QueueError(f"{path} must be a JSON object")
    unknown = set(document) - {"schemaVersion", *_SECTIONS}
    if unknown:
        key = sorted(str(item) for item in unknown)[0]
        raise QueueError(f"{path} has unknown top-level key {key}")
    if "schemaVersion" in document and document["schemaVersion"] != _SCHEMA_VERSION:
        raise QueueError(f"{path} must have schemaVersion {_SCHEMA_VERSION}")
    for section in _SECTIONS:
        if section in document and not isinstance(document[section], Mapping):
            raise QueueError(f"{path}: configuration section {section} must be an object")
    return dict(document)


def _gate_hash(path: Path, value: Mapping[str, Any]) -> str:
    try:
        return parse_gate_config(value).setup_hash()
    except GateConfigError as exc:
        raise QueueError(f"{path}: {exc}") from exc


def status(store: QueueStore, repo_root: Path) -> dict[str, Any]:
    """Compare the committed configuration with this queue's private one."""

    path = _path(repo_root)
    current = store.config()
    current_hash = str(current["setupHash"])
    shared = load_shared(repo_root)
    if shared is None:
        return {
            "present": False,
            "path": str(path),
            "drift": [],
            "untrusted": False,
            "committedSetupHash": None,
            "currentSetupHash": current_hash,
        }

    committed_hash: str | None = None
    untrusted = False
    if "gates" in shared:
        committed_hash = _gate_hash(path, shared["gates"])
        untrusted = committed_hash != current_hash

    drift: list[str] = []
    for section in _SECTIONS:
        if section not in shared:
            continue
        value = shared[section]
        if section == "push":
            expected: Any = {**_DEFAULT_PUSH, **dict(value)}
        else:
            expected = dict(value)
        if expected != current[section]:
            drift.append(section)

    return {
        "present": True,
        "path": str(path),
        "drift": drift,
        "untrusted": untrusted,
        "committedSetupHash": committed_hash,
        "currentSetupHash": current_hash,
    }


def sync(store: QueueStore, repo_root: Path, *, trust: bool) -> dict[str, Any]:
    """Apply the committed sections to this queue's private configuration.

    ``gates`` is applied only when ``trust`` is true or the committed command
    argv already matches the current setup hash. A gate change that would run
    different commands is reported in ``skipped`` and never applied.
    """

    path = _path(repo_root)
    shared = load_shared(repo_root)
    if shared is None:
        return {"applied": [], "skipped": [], "path": str(path), "present": False}

    current_hash = str(store.config()["setupHash"])
    applied: list[str] = []
    skipped: list[dict[str, str]] = []
    for section in _SECTIONS:
        if section not in shared:
            continue
        value = shared[section]
        if section == "gates":
            committed_hash = _gate_hash(path, value)
            if not trust and committed_hash != current_hash:
                skipped.append(
                    {
                        "section": "gates",
                        "reason": (
                            f"gate commands changed (setup {current_hash[:12]}"
                            f" -> {committed_hash[:12]}); rerun with --trust"
                        ),
                    }
                )
                continue
            store.set_config(section, value)
        else:
            store.set_config(section, value)
        applied.append(section)

    return {"applied": applied, "skipped": skipped, "path": str(path)}
