"""The base branch a queue pinned when it first ran (``run.json``).

``queue_runner`` records ``baseBranch`` in the queue's ``run.json`` the first time
the queue runs. ``runs land`` and ``queue push-check`` read it here so they use
the branch the queue started on, not whatever branch happens to be checked out.
A ``run.json`` that exists but is not a JSON object is never repaired silently:
it raises :class:`ValueError` naming the file.
"""

from __future__ import annotations

import json
from pathlib import Path

__all__ = ["pinned_base_branch"]

_RUN_FILE = "run.json"


def pinned_base_branch(directory: Path) -> str | None:
    """Return the queue's pinned base branch, or ``None`` when there is no pin.

    The pin is ``run.json``'s non-empty ``baseBranch`` string, except ``HEAD``
    (which names no branch). A missing file, a missing key, or a value of the
    wrong type means no pin.
    """

    path = Path(directory) / _RUN_FILE
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return None
    try:
        document = json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise ValueError(f"corrupt run record {path}: {exc}") from exc
    if not isinstance(document, dict):
        raise ValueError(f"run record {path} is not a JSON object")
    value = document.get("baseBranch")
    if not isinstance(value, str) or not value or value == "HEAD":
        return None
    return value
