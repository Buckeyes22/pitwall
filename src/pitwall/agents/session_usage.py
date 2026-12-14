"""Aggregate finished dispatch usage by launching session."""

from __future__ import annotations

import json
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any

from .paths import ledger_path
from .token_usage import TokenUsage


@dataclass(slots=True)
class SessionTotals:
    session: str
    dispatches: int
    with_usage: int
    without_usage: int
    usage: TokenUsage | None
    first_ts: str
    last_ts: str
    by_model: dict[tuple[str, str], TokenUsage] = field(default_factory=dict)
    model_dispatches: dict[tuple[str, str], int] = field(default_factory=dict)
    cost_known: int = 0


def _session_key(row: Mapping[str, Any]) -> str:
    key = row.get("session")
    return key if isinstance(key, str) and key else "unattributed"


def _row_timestamp(row: Mapping[str, Any]) -> str:
    timestamp = row.get("ts")
    return timestamp if isinstance(timestamp, str) else ""


def _matches_filters(
    row: Mapping[str, Any], *, session: str | None = None, since: str | None = None
) -> tuple[str, str] | None:
    if row.get("event") != "finished":
        return None
    key = _session_key(row)
    if session is not None and key != session:
        return None
    timestamp = _row_timestamp(row)
    if since is not None and timestamp[:10] < since:
        return None
    return key, timestamp


def iter_finished(
    env: Mapping[str, str], *, session: str | None = None, since: str | None = None
) -> Iterator[dict[str, Any]]:
    """Stream valid finished rows from the configured observations ledger."""
    path = ledger_path(env)
    try:
        with path.open("rb") as handle:
            for raw_line in handle:
                if not raw_line.strip():
                    continue
                try:
                    value = json.loads(raw_line)
                except UnicodeDecodeError, json.JSONDecodeError:
                    continue
                if (
                    isinstance(value, dict)
                    and _matches_filters(value, session=session, since=since) is not None
                ):
                    yield value
    except OSError:
        return


def load_finished(env: Mapping[str, str]) -> list[dict[str, Any]]:
    """Load valid finished rows from the configured observations ledger."""
    return list(iter_finished(env))


def summarize(
    rows: Iterable[Mapping[str, Any]], *, session: str | None = None, since: str | None = None
) -> list[SessionTotals]:
    """Summarize finished ledger records, newest session first."""
    sessions: dict[str, SessionTotals] = {}
    for row in rows:
        matched = _matches_filters(row, session=session, since=since)
        if matched is None:
            continue
        key, timestamp = matched
        acc = sessions.get(key)
        if acc is None:
            acc = SessionTotals(
                session=key,
                dispatches=0,
                with_usage=0,
                without_usage=0,
                usage=None,
                first_ts="",
                last_ts="",
            )
            sessions[key] = acc
        acc.dispatches += 1
        if timestamp:
            if not acc.first_ts or timestamp < acc.first_ts:
                acc.first_ts = timestamp
            if not acc.last_ts or timestamp > acc.last_ts:
                acc.last_ts = timestamp
        raw_usage = row.get("usage")
        try:
            usage = TokenUsage.from_public_dict(raw_usage) if isinstance(raw_usage, dict) else None
        except ValueError:
            usage = None
        if usage is None:
            acc.without_usage += 1
            continue
        acc.with_usage += 1
        acc.usage = usage if acc.usage is None else acc.usage + usage
        shim = row.get("shim")
        model = row.get("model")
        model_key = (
            shim if isinstance(shim, str) and shim else "unknown",
            model if isinstance(model, str) and model else "unknown",
        )
        acc.by_model[model_key] = (
            usage if model_key not in acc.by_model else acc.by_model[model_key] + usage
        )
        acc.model_dispatches[model_key] = acc.model_dispatches.get(model_key, 0) + 1
        if usage.cost_usd is not None:
            acc.cost_known += 1

    return sorted(sessions.values(), key=lambda item: (item.last_ts, item.session), reverse=True)


def _public_totals(totals: SessionTotals) -> dict[str, Any]:
    by_model = [
        {
            "shim": shim,
            "model": model,
            "dispatches": totals.model_dispatches[(shim, model)],
            "usage": usage.to_public_dict(),
        }
        for (shim, model), usage in sorted(totals.by_model.items())
    ]
    return {
        "session": totals.session,
        "dispatches": totals.dispatches,
        "withUsage": totals.with_usage,
        "withoutUsage": totals.without_usage,
        "usage": None if totals.usage is None else totals.usage.to_public_dict(),
        "firstTs": totals.first_ts,
        "lastTs": totals.last_ts,
        "byModel": by_model,
    }


def _number(value: int | float | None) -> str:
    return "unknown" if value is None else f"{value:,}"


def render_text(totals: list[SessionTotals]) -> str:
    """Render a compact human-readable report."""
    blocks: list[str] = []
    for item in totals:
        lines = [
            f"{item.session}  dispatches {item.dispatches} "
            f"({item.with_usage} with usage, {item.without_usage} without)  "
            f"{item.first_ts or '-'} → {item.last_ts or '-'}"
        ]
        usage = item.usage
        if usage is None:
            lines.append("  no token usage recorded")
        else:
            cost = "unknown" if usage.cost_usd is None else f"${usage.cost_usd:.2f}"
            lines.append(
                f"  tokens in {_number(usage.input_tokens)}  "
                f"cache-read {_number(usage.cache_read_tokens)}  "
                f"cache-write {_number(usage.cache_write_tokens)}  "
                f"out {_number(usage.output_tokens)}  total {_number(usage.total_tokens)}  "
                f"cost {cost} (known for {item.cost_known} of {item.with_usage})"
            )
        for (shim, model), model_usage in sorted(item.by_model.items()):
            count = item.model_dispatches[(shim, model)]
            lines.append(f"  {shim} {model}  {count}  total {_number(model_usage.total_tokens)}")
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)
