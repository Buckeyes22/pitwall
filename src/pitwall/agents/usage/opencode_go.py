"""OpenCode Go usage from the Zen usage endpoint (stdlib only)."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from typing import Any, cast
from urllib import request

from ..endpoints import ENDPOINT_USER_AGENT
from .accounts import OPENCODE_GO_ENTRY, Account, opencode_key
from .rows import (
    Opener,
    ReadError,
    Reading,
    Unmeasured,
    Window,
    fetch_json,
    iso_utc,
    parse_instant,
    percent,
)

URL = "https://opencode.ai/zen/go/v1/usage"
WINDOWS = (("rolling", "5h"), ("weekly", "7d"), ("monthly", "30d"))


def _window(name: str, entry: Mapping[str, Any]) -> Window:
    used = percent(entry.get("percent"))
    # An unused window reports a reset time that means nothing; only keep it when used.
    resets = None if used == 0 else iso_utc(parse_instant(cast(str, entry.get("resetsAt"))))
    return Window(name, used, resets)


def read(
    account: Account, env: Mapping[str, str], home: Path, now: datetime, opener: Opener
) -> Reading:
    key = opencode_key(env, home, OPENCODE_GO_ENTRY)
    if key is None:
        raise Unmeasured("no OpenCode Go key")
    outbound = request.Request(
        URL,
        headers={
            "Authorization": f"Bearer {key}",
            "Accept": "application/json",
            "User-Agent": ENDPOINT_USER_AGENT,
        },
    )
    payload = fetch_json(outbound, opener)
    usage = payload.get("usage") if isinstance(payload, dict) else None
    if not isinstance(usage, dict):
        raise ReadError("unexpected response shape")
    entries = [(name, usage.get(key_name)) for key_name, name in WINDOWS]
    present = [(name, entry) for name, entry in entries if isinstance(entry, dict)]
    if not present:
        raise ReadError("unexpected response shape")
    return Reading(
        tier="",
        windows=tuple(_window(name, entry) for name, entry in present),
        limit_reached=any(entry.get("status") == "rate-limited" for _name, entry in present),
    )
