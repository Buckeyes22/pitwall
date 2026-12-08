"""DeepSeek balance from the account balance endpoint (stdlib only)."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from urllib import request

from ..endpoints import ENDPOINT_USER_AGENT
from .accounts import Account, api_key
from .rows import DETAIL_MAX, Opener, ReadError, Reading, Unmeasured, fetch_json

URL = "https://api.deepseek.com/user/balance"


def read(
    account: Account, env: Mapping[str, str], home: Path, now: datetime, opener: Opener
) -> Reading:
    key = api_key("deepseek", env, home)
    if not key:
        raise Unmeasured("no DeepSeek key")
    outbound = request.Request(
        URL,
        headers={
            "Authorization": f"Bearer {key}",
            "Accept": "application/json",
            "User-Agent": ENDPOINT_USER_AGENT,
        },
        method="GET",
    )
    payload = fetch_json(outbound, opener)
    if not isinstance(payload, dict):
        raise ReadError("unexpected response shape")
    available = payload.get("is_available")
    infos = payload.get("balance_infos")
    if (
        not isinstance(available, bool)
        or not isinstance(infos, list)
        or not all(isinstance(item, dict) for item in infos)
    ):
        raise ReadError("unexpected response shape")
    if available is False:
        return Reading(tier="", windows=(), detail="balance exhausted", limit_reached=True)
    detail = "balance " + ", ".join(
        f"{item.get('currency')} {item.get('total_balance')}" for item in infos
    )
    return Reading(tier="", windows=(), detail=detail[:DETAIL_MAX])
