"""Usage rows: the shape every reader reduces to, and the status rules (stdlib only)."""

from __future__ import annotations

import json
import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib import error, request

from .accounts import PLAN_ORDER

STATUSES = ("ok", "warn", "limit", "error", "stale", "unknown")
WARN_AT = 80
LIMIT_AT = 100
DETAIL_MAX = 120
RESPONSE_CAP = 1024 * 1024
WINDOW_SECONDS = {"5h": 18000, "7d": 604800, "30d": 2592000}
HINT_WITHIN = timedelta(hours=24)
HINT_UNDER = 85
BAND_LOW = 90
BAND_HIGH = 98
_UNORDERED = {"unknown", "error", "stale"}
Opener = Callable[..., Any]


class ReadError(Exception):
    """A read failed. The message is fixed wording plus a status code, never a response body."""


class Unmeasured(Exception):
    """The plan is configured but its usage cannot be measured."""


@dataclass(frozen=True, slots=True)
class Window:
    name: str
    used_pct: int | None
    resets_at: str | None

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "used_pct": self.used_pct, "resets_at": self.resets_at}


@dataclass(frozen=True, slots=True)
class Reading:
    tier: str
    windows: tuple[Window, ...]
    detail: str = ""
    limit_reached: bool = False


@dataclass(frozen=True, slots=True)
class Row:
    plan: str
    account: str
    routes: tuple[str, ...]
    label: str
    tier: str
    windows: tuple[Window, ...]
    status: str
    detail: str
    observed_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "plan": self.plan,
            "account": self.account,
            "routes": list(self.routes),
            "label": self.label,
            "tier": self.tier,
            "windows": [window.to_dict() for window in self.windows],
            "status": self.status,
            "detail": self.detail,
            "observed_at": self.observed_at,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> Row:
        windows = tuple(
            Window(str(item["name"]), item.get("used_pct"), item.get("resets_at"))
            for item in value.get("windows", [])
        )
        status = str(value["status"])
        if status not in STATUSES:
            raise ValueError(f"unknown status {status!r}")
        return cls(
            plan=str(value["plan"]),
            account=str(value.get("account", "")),
            routes=tuple(str(name) for name in value.get("routes", [])),
            label=str(value["label"]),
            tier=str(value.get("tier", "")),
            windows=windows,
            status=status,
            detail=str(value.get("detail", "")),
            observed_at=str(value["observed_at"]),
        )


def iso_utc(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_instant(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def from_epoch(seconds: float) -> str:
    return iso_utc(datetime.fromtimestamp(seconds, tz=UTC))


def pace(window: Window, now: datetime) -> float | None:
    """Percentage points ahead of an even burn through the window; None when unknown."""
    length = WINDOW_SECONDS.get(window.name)
    if length is None or window.used_pct is None or window.resets_at is None:
        return None
    try:
        resets = parse_instant(window.resets_at)
    except ValueError:
        return None
    elapsed_pct = 100 * (1 - (resets - now).total_seconds() / length)
    clamped = min(100.0, max(0.0, elapsed_pct))
    return round(window.used_pct - clamped, 1)


def renewal_hint(window: Window, now: datetime) -> str | None:
    """A hint for a long window that renews within a day with room to spare."""
    if window.name not in ("7d", "30d"):
        return None
    if window.used_pct is None or window.used_pct >= HINT_UNDER or window.resets_at is None:
        return None
    try:
        resets = parse_instant(window.resets_at)
    except ValueError:
        return None
    remaining = resets - now
    if not timedelta(0) < remaining <= HINT_WITHIN:
        return None
    hours = max(1, int(remaining.total_seconds() // 3600))
    return f"{window.name} renews in {hours}h with {round(100 - window.used_pct)}% unused"


def row_detail(row: Row, now: datetime) -> str:
    """The row's detail with any renewal hints appended."""
    parts = [row.detail] if row.detail else []
    for window in row.windows:
        hint = renewal_hint(window, now)
        if hint is not None:
            parts.append(hint)
    return "; ".join(parts)


def percent(value: Any) -> int | None:
    """Round half up to a whole percent; anything that is not a finite number is None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value):
        return None
    return int(math.floor(value + 0.5))


def derive_status(windows: Sequence[Window], *, limit_reached: bool = False) -> str:
    worst = max((window.used_pct for window in windows if window.used_pct is not None), default=0)
    if limit_reached or worst >= LIMIT_AT:
        return "limit"
    if worst >= WARN_AT:
        return "warn"
    return "ok"


def _fullest(row: Row) -> int | None:
    return max(
        (window.used_pct for window in row.windows if window.used_pct is not None), default=None
    )


def band(row: Row) -> int:
    """The row's rank band: 0 for room, 3 for exhausted, 1 for no information."""
    fullest = _fullest(row)
    if row.status == "limit" or (fullest is not None and fullest >= BAND_HIGH):
        return 3
    if fullest is not None and fullest >= BAND_LOW:
        return 2
    if row.status in _UNORDERED or fullest is None:
        return 1
    return 0


def _plan_order(row: Row) -> int:
    try:
        return PLAN_ORDER.index(row.plan)
    except ValueError:
        return len(PLAN_ORDER)


def _longest_reset(row: Row) -> float:
    """The longest window's reset, truncated to the hour; infinity when there is none."""
    candidates: list[tuple[int, datetime]] = []
    for window in row.windows:
        length = WINDOW_SECONDS.get(window.name)
        if length is None or window.resets_at is None:
            continue
        try:
            resets = parse_instant(window.resets_at).astimezone(UTC)
        except ValueError:
            continue
        candidates.append((length, resets.replace(minute=0, second=0, microsecond=0)))
    if not candidates:
        return math.inf
    return max(candidates, key=lambda item: item[0])[1].timestamp()


def _sort_key(row: Row, index: int) -> tuple[int, float, float, int]:
    row_band = band(row)
    if row_band == 0:
        return (0, _longest_reset(row), _plan_order(row), index)
    if row_band == 1:
        return (1, float(_plan_order(row)), index, 0)
    return (row_band, 1 if row.status == "limit" else 0, float(_fullest(row) or 0), index)


def rank(rows: Sequence[Row], now: datetime) -> list[tuple[int, int]]:
    """``(rank, band)`` per row in input order, computed after the rest overlay."""
    del now  # The reset comparison is absolute; the caller's clock is not needed.
    order = sorted(range(len(rows)), key=lambda index: _sort_key(rows[index], index))
    result = [(0, 0) for _ in rows]
    for position, index in enumerate(order, start=1):
        result[index] = (position, band(rows[index]))
    return result


def fetch_json(outbound: request.Request, opener: Opener, *, timeout: float = 15.0) -> Any:
    try:
        with opener(outbound, timeout=timeout) as response:
            body = response.read(RESPONSE_CAP)
    except error.HTTPError as exc:
        code = exc.code
        exc.close()
        raise ReadError(f"HTTP {code}") from None
    except error.URLError, OSError:
        raise ReadError("network failure") from None
    try:
        return json.loads(body.decode("utf-8"))
    except UnicodeDecodeError, ValueError:
        raise ReadError("unexpected response") from None


def _when(resets_at: str | None, now: datetime) -> str:
    if resets_at is None:
        return ""
    try:
        moment = parse_instant(resets_at)
    except ValueError:
        return ""
    if moment.date() == now.date():
        return moment.strftime("%H:%M")
    if 0 <= (moment - now).days < 7:
        return moment.strftime("%a %H:%M")
    return moment.strftime("%Y-%m-%d")


def _window_text(window: Window, now: datetime) -> str:
    used = "—" if window.used_pct is None else f"{window.used_pct}%"
    when = _when(window.resets_at, now)
    verb = "renews" if window.name == "30d" else "resets"
    return f"{window.name} {used}" + (f" {verb} {when}" if when else "")


def _usage_cell(row: Row, now: datetime) -> str:
    windows = "   ".join(_window_text(window, now) for window in row.windows)
    detail = row_detail(row, now)
    if windows and detail:
        return f"{windows}  {detail}"
    return windows or detail or "-"


def render_table(rows: Sequence[Row], *, now: datetime) -> str:
    if not rows:
        return "no subscriptions found on this machine\n"
    header = ("plan", "account", "tier", "usage (times are UTC)", "status", "reached by")
    cells = [
        (
            row.plan,
            row.account or "-",
            row.tier or "-",
            _usage_cell(row, now),
            row.status,
            ("route " + ", ".join(row.routes)) if row.routes else "(default)",
        )
        for row in rows
    ]
    widths = [
        max(len(header[index]), *(len(cell[index]) for cell in cells))
        for index in range(len(header))
    ]
    lines = ["  ".join(text.ljust(widths[index]) for index, text in enumerate(header)).rstrip()]
    lines.extend(
        "  ".join(text.ljust(widths[index]) for index, text in enumerate(cell)).rstrip()
        for cell in cells
    )
    return "\n".join(lines) + "\n"
