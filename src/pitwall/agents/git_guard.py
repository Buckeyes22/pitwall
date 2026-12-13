"""Refuse accidental pushes from an executor's environment (spec 5.6).

The guard injects ``GIT_CONFIG_COUNT``/``GIT_CONFIG_KEY_n``/``GIT_CONFIG_VALUE_n`` so
``core.hooksPath`` points at a queue-owned directory whose ``pre-push`` hook exits 1.
It changes no repository configuration. It is not a boundary: ``git push --no-verify``
or dropping the variables gets past it; a real boundary needs credentials the executor
does not hold.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from .run_store import atomic_write_bytes, ensure_private_directory

HOOK_DIRECTORY = "queue-hooks"
PRE_PUSH_SCRIPT = """#!/bin/sh
echo "pitwall: git push is blocked by the queue guard (pre-push hook)" >&2
exit 1
"""


def _existing_config_count(env: Mapping[str, str]) -> int:
    """The number of ``GIT_CONFIG_KEY_n``/``GIT_CONFIG_VALUE_n`` pairs already in *env*."""
    raw = env.get("GIT_CONFIG_COUNT", "").strip()
    if not raw:
        return 0
    try:
        count = int(raw)
    except ValueError as exc:
        raise ValueError(f"GIT_CONFIG_COUNT is not an integer: {raw!r}") from exc
    if count < 0:
        raise ValueError(f"GIT_CONFIG_COUNT is negative: {count}")
    return count


def push_block_env(env: Mapping[str, str], *, state_dir: Path) -> dict[str, str]:
    """Create the queue's pre-push hook and return the environment additions that use it.

    Existing ``GIT_CONFIG_COUNT`` pairs are preserved: the hook is appended at the next
    index instead of replacing the count.
    """
    hook_dir = state_dir / HOOK_DIRECTORY
    ensure_private_directory(hook_dir)
    script = hook_dir / "pre-push"
    atomic_write_bytes(script, PRE_PUSH_SCRIPT.encode("utf-8"))
    script.chmod(0o700)

    index = _existing_config_count(env)
    return {
        "GIT_CONFIG_COUNT": str(index + 1),
        f"GIT_CONFIG_KEY_{index}": "core.hooksPath",
        f"GIT_CONFIG_VALUE_{index}": str(hook_dir),
    }
