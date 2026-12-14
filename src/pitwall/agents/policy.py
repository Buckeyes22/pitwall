"""Optional per-task routing policy, scope state, and atomic reservations (R18).

This module sits on the lightweight shim path: it imports only the Python
standard library and ``pitwall.agents`` ``paths``, ``run_store``, and
``token_usage``.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import ipaddress
import json
import math
import os
import uuid
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, TypeGuard
from urllib.parse import urlsplit

from .paths import state_root
from .run_store import atomic_write_json, ensure_private_directory
from .token_usage import TokenUsage

if TYPE_CHECKING:
    from .profiles_resolve import ResolvedProfile

SCHEMA_VERSION = 1
POLICY_ENV_VAR = "PITWALL_AGENTS_POLICY_SCOPE"

LocalityMode = Literal["local-only", "any"]
BudgetMode = Literal["hard", "advisory"]
Now = datetime | float | int

_ALLOWED_POLICY_KEYS = frozenset(
    {
        "schemaVersion",
        "providers",
        "routes",
        "locality",
        "maxAttempts",
        "maxElapsedMs",
        "maxConcurrency",
        "tokens",
        "spendUsd",
    }
)
_ALLOWED_LIMIT_KEYS = frozenset({"limit", "mode"})
_LOCALITY_VALUES = frozenset({"local-only", "any"})
_BUDGET_MODES = frozenset({"hard", "advisory"})

_LOCAL_IPV4_NETS = (
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("169.254.0.0/16"),
)
_LOCAL_IPV6_NETS = (
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),
    ipaddress.ip_network("fe80::/10"),
)

_RESERVATION_STATES = frozenset({"reserved", "settled", "released", "uncertain"})


class PolicyError(ValueError):
    """Raised when a policy document, scope key, or scope state is invalid."""


@dataclass(frozen=True, slots=True)
class TokenLimit:
    """Token allowance limit and enforcement mode."""

    limit: int
    mode: BudgetMode


@dataclass(frozen=True, slots=True)
class SpendLimit:
    """USD spend allowance limit and enforcement mode."""

    limit: float
    mode: BudgetMode


@dataclass(frozen=True, slots=True)
class Policy:
    """Validated, normalized R18 task policy document and its canonical digest."""

    schema_version: int
    providers: tuple[str, ...] | None
    routes: tuple[str, ...] | None
    locality: LocalityMode
    max_attempts: int | None
    max_elapsed_ms: int | None
    max_concurrency: int | None
    tokens: TokenLimit | None
    spend_usd: SpendLimit | None
    document: Mapping[str, Any]
    digest: str

    def to_dict(self) -> dict[str, Any]:
        """Return a fresh copy of the normalized policy document."""
        normalized: dict[str, Any] = dict(self.document)
        if "providers" in normalized:
            normalized["providers"] = list(normalized["providers"])
        if "routes" in normalized:
            normalized["routes"] = list(normalized["routes"])
        if "tokens" in normalized:
            normalized["tokens"] = dict(normalized["tokens"])
        if "spendUsd" in normalized:
            normalized["spendUsd"] = dict(normalized["spendUsd"])
        return normalized


@dataclass(frozen=True, slots=True)
class RouteFacts:
    """Policy-relevant properties of a resolved (or unresolved) target route.

    ``per_attempt_token_ceiling`` and ``per_attempt_spend_ceiling`` are ``None``
    for every harness today because no supported harness guarantees a
    per-attempt token or spend cap before or during execution.
    """

    harness: str
    route: str | None
    model: str | None
    local: bool | None
    per_attempt_token_ceiling: int | None = None
    per_attempt_spend_ceiling: float | None = None


@dataclass(frozen=True, slots=True)
class Decision:
    """Outcome of evaluating a policy against route facts and scope state."""

    allowed: bool
    code: str | None
    reason: str
    remaining: dict[str, int | float | str | None]


@dataclass(frozen=True, slots=True)
class Reservation:
    """A durable slot reserved in a policy scope before child launch."""

    id: str
    scope_key: str
    dispatch_id: str
    attempt: int
    pid: int
    harness: str
    route: str | None
    model: str | None
    started_at: str
    state: str
    decision: Decision

    @property
    def allowed(self) -> bool:
        return True


def _reject_json_constant(token: str) -> Any:
    raise PolicyError(f"policy JSON must not contain non-finite constant {token!r}")


def _is_strict_int(value: Any) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool)


def _require_positive_int(value: Any, field: str) -> int:
    if not _is_strict_int(value) or value < 1:
        raise PolicyError(f"{field} must be an integer >= 1")
    return int(value)


def _require_string_list(value: Any, field: str) -> list[str]:
    if not isinstance(value, list) or not value:
        raise PolicyError(f"{field} must be a non-empty list of strings")
    items: list[str] = []
    for index, item in enumerate(value):
        if not isinstance(item, str) or not item.strip():
            raise PolicyError(f"{field}[{index}] must be a non-empty string")
        items.append(item)
    return items


def _parse_limit_block(
    value: Any, field: str, *, integer_limit: bool
) -> tuple[int | float, BudgetMode]:
    if not isinstance(value, Mapping):
        raise PolicyError(f"{field} must be an object with limit and mode")
    unknown = set(value) - _ALLOWED_LIMIT_KEYS
    if unknown:
        raise PolicyError(f"{field} has unknown keys: {', '.join(sorted(unknown))}")
    if "limit" not in value or "mode" not in value:
        raise PolicyError(f"{field} requires both limit and mode")
    mode = value["mode"]
    if not isinstance(mode, str) or mode not in _BUDGET_MODES:
        raise PolicyError(f"{field}.mode must be 'hard' or 'advisory'")
    raw_limit = value["limit"]
    if integer_limit:
        if not _is_strict_int(raw_limit) or raw_limit <= 0:
            raise PolicyError(f"{field}.limit must be an integer > 0")
        limit: int | float = int(raw_limit)
    else:
        if (
            isinstance(raw_limit, bool)
            or not isinstance(raw_limit, (int, float))
            or not math.isfinite(raw_limit)
            or raw_limit <= 0
        ):
            raise PolicyError(f"{field}.limit must be a finite number > 0")
        limit = float(raw_limit)
    typed_mode: BudgetMode = "hard" if mode == "hard" else "advisory"
    return limit, typed_mode


def parse_policy(doc: Any) -> Policy:
    """Validate and normalize an R18 policy mapping into a ``Policy``."""
    if not isinstance(doc, Mapping):
        raise PolicyError("policy document must be a JSON object")
    for key in doc:
        if not isinstance(key, str):
            raise PolicyError("policy keys must be strings")
    unknown = set(doc) - _ALLOWED_POLICY_KEYS
    if unknown:
        raise PolicyError(f"unknown policy keys: {', '.join(sorted(unknown))}")
    schema_version = doc.get("schemaVersion")
    if not _is_strict_int(schema_version) or schema_version != SCHEMA_VERSION:
        raise PolicyError(f"policy schemaVersion must be {SCHEMA_VERSION}")

    normalized: dict[str, Any] = {"schemaVersion": SCHEMA_VERSION}

    providers: tuple[str, ...] | None = None
    if "providers" in doc:
        items = _require_string_list(doc["providers"], "providers")
        providers = tuple(items)
        normalized["providers"] = items

    routes: tuple[str, ...] | None = None
    if "routes" in doc:
        items = _require_string_list(doc["routes"], "routes")
        routes = tuple(items)
        normalized["routes"] = items

    locality: LocalityMode = "any"
    if "locality" in doc:
        raw_locality = doc["locality"]
        if not isinstance(raw_locality, str) or raw_locality not in _LOCALITY_VALUES:
            raise PolicyError("locality must be 'local-only' or 'any'")
        locality = "local-only" if raw_locality == "local-only" else "any"
        normalized["locality"] = locality

    max_attempts: int | None = None
    if "maxAttempts" in doc:
        max_attempts = _require_positive_int(doc["maxAttempts"], "maxAttempts")
        normalized["maxAttempts"] = max_attempts

    max_elapsed_ms: int | None = None
    if "maxElapsedMs" in doc:
        max_elapsed_ms = _require_positive_int(doc["maxElapsedMs"], "maxElapsedMs")
        normalized["maxElapsedMs"] = max_elapsed_ms

    max_concurrency: int | None = None
    if "maxConcurrency" in doc:
        max_concurrency = _require_positive_int(doc["maxConcurrency"], "maxConcurrency")
        normalized["maxConcurrency"] = max_concurrency

    tokens: TokenLimit | None = None
    if "tokens" in doc:
        limit, mode = _parse_limit_block(doc["tokens"], "tokens", integer_limit=True)
        tokens = TokenLimit(limit=int(limit), mode=mode)
        normalized["tokens"] = {"limit": tokens.limit, "mode": tokens.mode}

    spend_usd: SpendLimit | None = None
    if "spendUsd" in doc:
        limit, mode = _parse_limit_block(doc["spendUsd"], "spendUsd", integer_limit=False)
        spend_usd = SpendLimit(limit=float(limit), mode=mode)
        normalized["spendUsd"] = {"limit": spend_usd.limit, "mode": spend_usd.mode}

    try:
        canonical = json.dumps(normalized, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise PolicyError(f"policy document cannot be serialized as canonical JSON: {exc}") from exc
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    return Policy(
        schema_version=SCHEMA_VERSION,
        providers=providers,
        routes=routes,
        locality=locality,
        max_attempts=max_attempts,
        max_elapsed_ms=max_elapsed_ms,
        max_concurrency=max_concurrency,
        tokens=tokens,
        spend_usd=spend_usd,
        document=normalized,
        digest=digest,
    )


def load_policy(path: str | Path) -> Policy:
    """Read a JSON policy file from *path* and validate it with ``parse_policy``."""
    target = Path(path)
    try:
        text = target.read_text(encoding="utf-8")
        doc = json.loads(text, parse_constant=_reject_json_constant)
    except PolicyError:
        raise
    except (OSError, ValueError) as exc:
        raise PolicyError(f"cannot load policy from {target}: {exc}") from exc
    return parse_policy(doc)


def _entry_endpoint(entry: Mapping[str, Any]) -> Mapping[str, Any] | None:
    """Extract an entry's inline or EndpointReference-backed endpoint without importing profiles."""
    endpoint = entry.get("endpoint")
    resolved = getattr(endpoint, "resolved", None)
    if isinstance(resolved, Mapping):
        return resolved
    if isinstance(endpoint, Mapping):
        return endpoint
    return None


def _is_local_host(host: str) -> bool:
    cleaned = host.strip().lower().rstrip(".")
    if not cleaned:
        return False
    if cleaned == "localhost":
        return True
    try:
        addr = ipaddress.ip_address(cleaned)
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address):
        if addr.ipv4_mapped is not None:
            return any(addr.ipv4_mapped in net for net in _LOCAL_IPV4_NETS)
        return any(addr in net for net in _LOCAL_IPV6_NETS)
    return any(addr in net for net in _LOCAL_IPV4_NETS)


def _extract_endpoint_host(
    endpoint: Mapping[str, Any] | None, endpoint_host: str | None
) -> str | None:
    if isinstance(endpoint, Mapping):
        base_url = endpoint.get("baseUrl")
        if isinstance(base_url, str) and base_url:
            host = urlsplit(base_url).hostname
            if host:
                return host
    if isinstance(endpoint_host, str) and endpoint_host:
        return urlsplit(f"//{endpoint_host}").hostname
    return None


def _classify_entry_locality(
    entry: Mapping[str, Any], endpoint_host: str | None = None
) -> bool | None:
    endpoint = _entry_endpoint(entry)
    origin = entry.get("origin")
    seat = entry.get("seat")
    host = _extract_endpoint_host(endpoint, endpoint_host)

    if host is not None and _is_local_host(host):
        return True
    if isinstance(endpoint, Mapping) and endpoint.get("kind") == "model-studio":
        return False
    if isinstance(origin, Mapping) and origin.get("kind") == "pitwall":
        return False
    has_endpoint = bool(endpoint) or bool(endpoint_host)
    if seat == "local" and has_endpoint:
        return True
    if host is not None:
        return False
    return None


def _classify_locality(resolved: ResolvedProfile | None) -> bool | None:
    if resolved is None:
        return None
    return _classify_entry_locality(resolved.entry, resolved.endpoint_host)


def entry_route_facts(
    name: str,
    entry: Mapping[str, Any],
    *,
    harness: str,
    endpoint_host: str | None = None,
) -> RouteFacts:
    """Extract policy-relevant ``RouteFacts`` from an unresolved profile entry."""
    model = entry.get("model")
    return RouteFacts(
        harness=harness,
        route=name,
        model=str(model) if model is not None else None,
        local=_classify_entry_locality(entry, endpoint_host),
        per_attempt_token_ceiling=None,
        per_attempt_spend_ceiling=None,
    )


def route_facts(
    resolved: ResolvedProfile | None,
    harness: str,
    model: str | None,
) -> RouteFacts:
    """Extract policy-relevant ``RouteFacts`` from a resolved route (or ``None``).

    Per-attempt token and spend ceilings are always ``None`` today because no
    supported harness enforces or guarantees a per-attempt cap.
    """
    if resolved is None:
        return RouteFacts(
            harness=harness,
            route=None,
            model=model,
            local=None,
            per_attempt_token_ceiling=None,
            per_attempt_spend_ceiling=None,
        )
    return RouteFacts(
        harness=resolved.harness or harness,
        route=resolved.name,
        model=resolved.model or model,
        local=_classify_locality(resolved),
        per_attempt_token_ceiling=None,
        per_attempt_spend_ceiling=None,
    )


def _validate_scope_component(name: str, value: str) -> str:
    if not isinstance(value, str) or not value or not value.strip():
        raise PolicyError(f"scope key component {name!r} must be a non-empty string")
    if "/" in value or "\\" in value or "\x00" in value or value in {".", ".."}:
        raise PolicyError(f"scope key component {name!r} contains unsafe path characters")
    if any(ord(ch) < 32 for ch in value):
        raise PolicyError(f"scope key component {name!r} contains control characters")
    return value


def scope_key(
    *,
    workflow_id: str | None = None,
    task_id: str | None = None,
    queue_id: str | None = None,
    queue_task_id: str | None = None,
    group_id: str | None = None,
    dispatch_id: str | None = None,
) -> str:
    """Build the canonical policy scope key following workflow > queue > group > dispatch."""
    if workflow_id is not None or task_id is not None:
        if workflow_id is None or task_id is None:
            raise PolicyError("workflow scope key requires both workflow_id and task_id")
        wf = _validate_scope_component("workflow_id", workflow_id)
        task = _validate_scope_component("task_id", task_id)
        return f"workflow/{wf}/{task}"
    if queue_id is not None or queue_task_id is not None:
        if queue_id is None or queue_task_id is None:
            raise PolicyError("queue scope key requires both queue_id and queue_task_id")
        queue = _validate_scope_component("queue_id", queue_id)
        qtask = _validate_scope_component("queue_task_id", queue_task_id)
        return f"queue/{queue}/{qtask}"
    if group_id is not None:
        group = _validate_scope_component("group_id", group_id)
        return f"group/{group}"
    if dispatch_id is not None:
        dispatch = _validate_scope_component("dispatch_id", dispatch_id)
        return f"dispatch/{dispatch}"
    raise PolicyError("cannot derive policy scope key without a task, group, or dispatch id")


def _coerce_now(now: Now | None) -> datetime:
    if now is None:
        return datetime.now(UTC)
    if isinstance(now, datetime):
        if now.tzinfo is None:
            return now.replace(tzinfo=UTC)
        return now.astimezone(UTC)
    if isinstance(now, bool) or not isinstance(now, (int, float)) or not math.isfinite(now):
        raise PolicyError("now must be a datetime or finite epoch seconds")
    return datetime.fromtimestamp(float(now), tz=UTC)


def _format_timestamp(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _parse_timestamp(raw: str) -> datetime:
    text = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise PolicyError(f"invalid timestamp in policy scope state: {raw!r}") from exc
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _default_pid_alive(pid: int) -> bool:
    """Stdlib-only process liveness check (returns False for zombies and missing pids)."""
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    except OSError:
        return False
    proc_stat = Path(f"/proc/{pid}/stat")
    try:
        raw = proc_stat.read_text(encoding="utf-8")
        state = raw.rsplit(") ", 1)[-1].split()[0]
        if state in {"Z", "X"}:
            return False
    except OSError, UnicodeDecodeError, IndexError:
        pass
    return True


def _entry_records_consumption(entry: Mapping[str, Any]) -> bool:
    state = entry["state"]
    return state in {"settled", "uncertain"} or (
        state == "reserved" and (entry.get("pausedAt") is not None or bool(entry.get("priorUsage")))
    )


def _compute_totals(reservations: list[dict[str, Any]]) -> dict[str, Any]:
    counts = {"reserved": 0, "settled": 0, "released": 0, "uncertain": 0}
    tokens_total = 0
    tokens_unknown = False
    spend_parts: list[float] = []
    spend_unknown = False

    for entry in reservations:
        state = entry["state"]
        counts[state] += 1
        if _entry_records_consumption(entry):
            tokens = entry.get("tokens")
            if tokens is None:
                tokens_unknown = True
            else:
                tokens_total += int(tokens)
            spend = entry.get("spendUsd")
            if spend is None:
                spend_unknown = True
            else:
                spend_parts.append(float(spend))

    return {
        "attempts": len(reservations) - counts["released"],
        "reserved": counts["reserved"],
        "settled": counts["settled"],
        "released": counts["released"],
        "uncertain": counts["uncertain"],
        "tokens": tokens_total,
        "tokensUnknown": tokens_unknown,
        "spendUsd": round(math.fsum(spend_parts), 12),
        "spendUnknown": spend_unknown,
    }


def _elapsed_ms(state: Mapping[str, Any], now_dt: datetime) -> int:
    created = state.get("createdAt")
    if created is None:
        return 0
    created_dt = _parse_timestamp(str(created))
    delta = (now_dt - created_dt) // timedelta(milliseconds=1)
    return max(0, int(delta))


def _is_holder_alive(entry: Mapping[str, Any], alive_fn: Callable[[int], bool]) -> bool:
    pid = entry.get("pid")
    if not _is_strict_int(pid):
        return False
    return bool(alive_fn(int(pid)))


def _evaluate_policy(
    policy: Policy,
    state: Mapping[str, Any],
    facts: RouteFacts,
    *,
    now_dt: datetime,
    alive_fn: Callable[[int], bool],
    exclude_id: str | None = None,
) -> Decision:
    reservations: list[dict[str, Any]] = state["reservations"]
    eval_reservations = [
        entry
        for entry in reservations
        if entry.get("id") != exclude_id and not entry.get("resuming")
    ]
    attempt_totals = _compute_totals(eval_reservations)
    consumption_totals = (
        _compute_totals(reservations)
        if exclude_id is not None or any(entry.get("resuming") for entry in reservations)
        else attempt_totals
    )
    if any(
        entry["state"] == "reserved"
        and entry.get("pausedAt") is None
        and not _is_holder_alive(entry, alive_fn)
        for entry in reservations
    ):
        consumption_totals = {
            **consumption_totals,
            "tokensUnknown": True,
            "spendUnknown": True,
        }

    elapsed = _elapsed_ms(state, now_dt)
    attempts_used: int = attempt_totals["attempts"]
    active_concurrent = sum(
        1
        for entry in eval_reservations
        if entry["state"] in {"reserved", "uncertain"} and _is_holder_alive(entry, alive_fn)
    )
    known_tokens: int = consumption_totals["tokens"]
    tokens_unknown: bool = consumption_totals["tokensUnknown"]
    known_spend: float = consumption_totals["spendUsd"]
    spend_unknown: bool = consumption_totals["spendUnknown"]

    remaining: dict[str, int | float | str | None] = {
        "attempts": (
            max(0, policy.max_attempts - attempts_used) if policy.max_attempts is not None else None
        ),
        "elapsedMs": (
            max(0, policy.max_elapsed_ms - elapsed) if policy.max_elapsed_ms is not None else None
        ),
        "tokens": (
            None
            if policy.tokens is None
            else ("unknown" if tokens_unknown else max(0, policy.tokens.limit - known_tokens))
        ),
        "spendUsd": (
            None
            if policy.spend_usd is None
            else (
                "unknown"
                if spend_unknown
                else max(0.0, round(policy.spend_usd.limit - known_spend, 10))
            )
        ),
    }

    def refuse(code: str, reason: str) -> Decision:
        return Decision(allowed=False, code=code, reason=reason, remaining=remaining)

    if policy.providers is not None and facts.harness not in policy.providers:
        allowed_list = ", ".join(policy.providers)
        return refuse(
            "policy.provider_not_allowed",
            f"harness {facts.harness!r} is not in policy allowed providers ({allowed_list})",
        )

    if policy.routes is not None and (facts.route is None or facts.route not in policy.routes):
        allowed_list = ", ".join(policy.routes)
        if facts.route is None:
            return refuse(
                "policy.route_not_allowed",
                f"unnamed route is not in policy allowed routes ({allowed_list})",
            )
        return refuse(
            "policy.route_not_allowed",
            f"route {facts.route!r} is not in policy allowed routes ({allowed_list})",
        )

    if policy.locality == "local-only" and facts.local is not True:
        locality_label = "hosted" if facts.local is False else "unknown"
        target_label = f"route {facts.route!r}" if facts.route else f"harness {facts.harness!r}"
        return refuse(
            "policy.locality",
            f"policy requires local-only execution; {target_label} has {locality_label} locality",
        )

    if (
        policy.tokens is not None
        and policy.tokens.mode == "hard"
        and facts.per_attempt_token_ceiling is None
    ):
        return refuse(
            "policy.unsupported_hard_cap",
            "hard token cap is unsupported: no harness guarantees a per-attempt token ceiling",
        )

    if (
        policy.spend_usd is not None
        and policy.spend_usd.mode == "hard"
        and facts.per_attempt_spend_ceiling is None
    ):
        return refuse(
            "policy.unsupported_hard_cap",
            "hard spendUsd cap is unsupported: no harness guarantees a per-attempt spend ceiling",
        )

    if (
        policy.max_elapsed_ms is not None
        and state.get("createdAt") is not None
        and elapsed >= policy.max_elapsed_ms
    ):
        return refuse(
            "policy.elapsed_exhausted",
            f"elapsed budget exhausted ({elapsed} ms >= {policy.max_elapsed_ms} ms)",
        )

    if policy.max_attempts is not None and attempts_used >= policy.max_attempts:
        return refuse(
            "policy.attempts_exhausted",
            f"attempt budget exhausted ({attempts_used} >= {policy.max_attempts})",
        )

    if policy.max_concurrency is not None and active_concurrent >= policy.max_concurrency:
        return refuse(
            "policy.concurrency",
            f"concurrency limit reached ({active_concurrent} >= {policy.max_concurrency})",
        )

    if policy.tokens is not None and policy.tokens.mode == "advisory":
        if known_tokens >= policy.tokens.limit:
            return refuse(
                "policy.tokens_exhausted",
                f"advisory token budget exhausted ({known_tokens} >= {policy.tokens.limit})",
            )
        if tokens_unknown:
            return refuse(
                "policy.consumption_unknown",
                "advisory token budget blocked: prior attempt has unknown token consumption",
            )

    if policy.spend_usd is not None and policy.spend_usd.mode == "advisory":
        if known_spend >= policy.spend_usd.limit:
            return refuse(
                "policy.spend_exhausted",
                f"advisory spend budget exhausted (${known_spend:.6g} >= ${policy.spend_usd.limit:.6g})",
            )
        if spend_unknown:
            return refuse(
                "policy.consumption_unknown",
                "advisory spend budget blocked: prior attempt has unknown spend consumption",
            )

    return Decision(
        allowed=True,
        code=None,
        reason="policy check passed",
        remaining=remaining,
    )


def _extract_usage_fields(usage: TokenUsage | None) -> tuple[int | None, float | None, bool]:
    if usage is None or not usage.complete:
        return None, None, False
    tokens = (
        int(usage.total_tokens)
        if usage.total_tokens is not None
        else int(usage.input_tokens) + int(usage.output_tokens)
    )
    raw_cost = usage.cost_usd
    if (
        raw_cost is not None
        and not isinstance(raw_cost, bool)
        and math.isfinite(raw_cost)
        and raw_cost >= 0
    ):
        spend_usd: float | None = float(raw_cost)
    else:
        spend_usd = None
    usage_known = spend_usd is not None
    return tokens, spend_usd, usage_known


def _accumulate_usage(
    target: Mapping[str, Any], usage: TokenUsage | None
) -> tuple[int | None, float | None, bool]:
    """Combine *usage* with any prior paused consumption on *target*; unknown stays None."""
    new_tokens, new_spend, new_known = _extract_usage_fields(usage)
    if target.get("pausedAt") is None and not target.get("priorUsage"):
        return new_tokens, new_spend, new_known

    prev_tokens = target.get("tokens")
    if prev_tokens is None or new_tokens is None:
        combined_tokens: int | None = None
    else:
        combined_tokens = int(prev_tokens) + int(new_tokens)

    prev_spend = target.get("spendUsd")
    if prev_spend is None or new_spend is None:
        combined_spend: float | None = None
    else:
        combined_spend = round(math.fsum([float(prev_spend), float(new_spend)]), 12)

    combined_known = combined_tokens is not None and combined_spend is not None
    return combined_tokens, combined_spend, combined_known


class PolicyScope:
    """Persistent, flock-synchronized policy state for one task scope."""

    def __init__(self, env: Mapping[str, str], key: str) -> None:
        if not isinstance(key, str) or not key or not key.strip() or "\x00" in key:
            raise PolicyError("policy scope key must be a non-empty string")
        self.env: dict[str, str] = dict(env)
        self.key = key
        self.key_hash = hashlib.sha256(key.encode("utf-8")).hexdigest()
        self.directory = state_root(self.env) / "policy"
        self.path = self.directory / f"{self.key_hash}.json"
        self._lock_path = self.directory / f"{self.key_hash}.lock"
        self._policy: Policy | None = None

    @contextlib.contextmanager
    def _locked(self) -> Iterator[None]:
        ensure_private_directory(self.directory)
        fd = os.open(self._lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            with contextlib.suppress(OSError):
                os.fchmod(fd, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    def _require_policy(self) -> Policy:
        if self._policy is None:
            raise PolicyError("policy scope has not been opened")
        return self._policy

    def _read_state_locked(self, expected_policy: Policy) -> dict[str, Any]:
        if not self.path.exists():
            raise PolicyError(f"policy scope state file missing for {self.key!r}")
        try:
            raw = self.path.read_text(encoding="utf-8")
            doc = json.loads(raw, parse_constant=_reject_json_constant)
        except PolicyError:
            raise
        except (OSError, ValueError) as exc:
            raise PolicyError(f"corrupt policy scope state in {self.path}: {exc}") from exc
        if not isinstance(doc, dict) or doc.get("schemaVersion") != SCHEMA_VERSION:
            raise PolicyError("invalid policy scope state schemaVersion")
        if doc.get("key") != self.key:
            raise PolicyError("policy scope state key mismatch")
        if doc.get("policyDigest") != expected_policy.digest:
            raise PolicyError("policy changed for an existing scope")
        reservations = doc.get("reservations")
        if not isinstance(reservations, list):
            raise PolicyError("invalid reservations in policy scope state")
        for item in reservations:
            if not isinstance(item, dict) or item.get("state") not in _RESERVATION_STATES:
                raise PolicyError("invalid reservation entry in policy scope state")
        return doc

    def _write_state_locked(self, state: dict[str, Any]) -> None:
        state["totals"] = _compute_totals(state["reservations"])
        atomic_write_json(self.path, state)

    def open(self, policy: Policy) -> PolicyScope:
        """Open or initialize the persistent scope for *policy*."""
        with self._locked():
            if not self.path.exists():
                initial: dict[str, Any] = {
                    "schemaVersion": SCHEMA_VERSION,
                    "key": self.key,
                    "policyDigest": policy.digest,
                    "policy": policy.to_dict(),
                    "createdAt": None,
                    "reservations": [],
                    "totals": _compute_totals([]),
                }
                atomic_write_json(self.path, initial)
            else:
                self._read_state_locked(policy)
        self._policy = policy
        return self

    def snapshot(self) -> dict[str, Any]:
        """Return a copy of the persisted scope state under lock."""
        policy = self._require_policy()
        with self._locked():
            return self._read_state_locked(policy)

    def check(
        self,
        facts: RouteFacts,
        *,
        now: Now | None = None,
        alive: Callable[[int], bool] | None = None,
    ) -> Decision:
        """Evaluate the policy without mutating scope state."""
        policy = self._require_policy()
        now_dt = _coerce_now(now)
        alive_fn = alive if alive is not None else _default_pid_alive
        with self._locked():
            state = self._read_state_locked(policy)
            self._reconcile_locked(state, alive_fn=alive_fn)
            return _evaluate_policy(policy, state, facts, now_dt=now_dt, alive_fn=alive_fn)

    def remaining_timeout_s(self, now: Now | None = None, default_s: float = 0.0) -> float:
        """Return ``min(default_s, remaining_elapsed_s)``, clamped >= 0.0."""
        policy = self._require_policy()
        if (
            isinstance(default_s, bool)
            or not isinstance(default_s, (int, float))
            or math.isnan(default_s)
        ):
            raise PolicyError("default_s must be a non-NaN number")
        default_val = max(0.0, float(default_s))
        now_dt = _coerce_now(now)
        with self._locked():
            state = self._read_state_locked(policy)
        if policy.max_elapsed_ms is None:
            return default_val
        if state.get("createdAt") is None:
            rem_s = policy.max_elapsed_ms / 1000.0
        else:
            elapsed = _elapsed_ms(state, now_dt)
            rem_ms = max(0, policy.max_elapsed_ms - elapsed)
            rem_s = rem_ms / 1000.0
        return max(0.0, min(default_val, rem_s))

    def _reconcile_locked(
        self,
        state: dict[str, Any],
        *,
        alive_fn: Callable[[int], bool],
        exclude_id: str | None = None,
    ) -> list[str]:
        transitioned: list[str] = []
        for entry in state["reservations"]:
            if entry["id"] == exclude_id or entry["state"] != "reserved":
                continue
            if not _is_holder_alive(entry, alive_fn):
                entry["state"] = "uncertain"
                if entry.get("pausedAt") is None:
                    entry["tokens"] = None
                    entry["spendUsd"] = None
                    entry["usageKnown"] = False
                    entry.pop("priorUsage", None)
                transitioned.append(str(entry["id"]))
        return transitioned

    def reconcile(
        self,
        *,
        now: Now | None = None,
        alive: Callable[[int], bool] = _default_pid_alive,
    ) -> list[str]:
        """Mark any ``reserved`` entry whose pid is no longer alive as ``uncertain``."""
        policy = self._require_policy()
        _ = _coerce_now(now)
        with self._locked():
            state = self._read_state_locked(policy)
            transitioned = self._reconcile_locked(state, alive_fn=alive)
            if transitioned:
                self._write_state_locked(state)
            return transitioned

    def reserve(
        self,
        facts: RouteFacts,
        *,
        dispatch_id: str,
        attempt: int,
        pid: int,
        now: Now | None = None,
        alive: Callable[[int], bool] | None = None,
    ) -> Reservation | Decision:
        """Reconcile dead holders, check all rules, and atomically reserve a slot if allowed."""
        policy = self._require_policy()
        if not isinstance(dispatch_id, str) or not dispatch_id.strip():
            raise PolicyError("dispatch_id must be a non-empty string")
        if not _is_strict_int(attempt) or attempt < 1:
            raise PolicyError("attempt must be an integer >= 1")
        if not _is_strict_int(pid):
            raise PolicyError("pid must be an integer")

        now_dt = _coerce_now(now)
        now_iso = _format_timestamp(now_dt)
        alive_fn = alive if alive is not None else _default_pid_alive

        with self._locked():
            state = self._read_state_locked(policy)
            reconciled = self._reconcile_locked(state, alive_fn=alive_fn)
            decision = _evaluate_policy(policy, state, facts, now_dt=now_dt, alive_fn=alive_fn)
            if not decision.allowed:
                if reconciled:
                    self._write_state_locked(state)
                return decision

            reservation_id = str(uuid.uuid4())
            if state.get("createdAt") is None:
                state["createdAt"] = now_iso
            entry: dict[str, Any] = {
                "id": reservation_id,
                "dispatchId": dispatch_id,
                "attempt": attempt,
                "pid": pid,
                "harness": facts.harness,
                "route": facts.route,
                "model": facts.model,
                "startedAt": now_iso,
                "state": "reserved",
                "tokens": None,
                "spendUsd": None,
                "usageKnown": False,
                "pausedAt": None,
                "settledAt": None,
            }
            state["reservations"].append(entry)
            self._write_state_locked(state)

            return Reservation(
                id=reservation_id,
                scope_key=self.key,
                dispatch_id=dispatch_id,
                attempt=attempt,
                pid=pid,
                harness=facts.harness,
                route=facts.route,
                model=facts.model,
                started_at=now_iso,
                state="reserved",
                decision=decision,
            )

    def pause(
        self,
        reservation_id: str,
        *,
        usage: TokenUsage | None,
        now: Now | None = None,
    ) -> None:
        """Record an attempt's consumed usage (or unknown) on a paused reservation."""
        policy = self._require_policy()
        now_iso = _format_timestamp(_coerce_now(now))

        with self._locked():
            state = self._read_state_locked(policy)
            target = next(
                (entry for entry in state["reservations"] if entry["id"] == reservation_id),
                None,
            )
            if target is None:
                raise PolicyError(f"unknown reservation {reservation_id!r}")
            if target["state"] not in {"reserved", "uncertain"}:
                raise PolicyError(
                    f"cannot pause reservation {reservation_id!r} in state {target['state']!r}"
                )
            tokens, spend_usd, usage_known = _accumulate_usage(target, usage)
            target["tokens"] = tokens
            target["spendUsd"] = spend_usd
            target["usageKnown"] = usage_known
            target["pausedAt"] = now_iso
            target.pop("priorUsage", None)
            self._write_state_locked(state)

    def resume(
        self,
        reservation_id: str,
        *,
        facts: RouteFacts,
        pid: int,
        now: Now | None = None,
        alive: Callable[[int], bool] | None = None,
    ) -> Reservation | Decision:
        """Re-evaluate policy excluding *reservation_id* and refresh its holder pid if allowed."""
        policy = self._require_policy()
        if not _is_strict_int(pid):
            raise PolicyError("pid must be an integer")
        now_dt = _coerce_now(now)
        alive_fn = alive if alive is not None else _default_pid_alive

        with self._locked():
            state = self._read_state_locked(policy)
            target = next(
                (entry for entry in state["reservations"] if entry["id"] == reservation_id),
                None,
            )
            if target is None:
                raise PolicyError(f"unknown reservation {reservation_id!r}")
            if target["state"] not in {"reserved", "uncertain"}:
                raise PolicyError(
                    f"cannot resume reservation {reservation_id!r} in state {target['state']!r}"
                )
            reconciled = self._reconcile_locked(state, alive_fn=alive_fn, exclude_id=reservation_id)
            decision = _evaluate_policy(
                policy,
                state,
                facts,
                now_dt=now_dt,
                alive_fn=alive_fn,
                exclude_id=reservation_id,
            )
            if not decision.allowed:
                if reconciled:
                    self._write_state_locked(state)
                return decision

            if (
                target["state"] == "reserved"
                and target.get("pausedAt") is None
                and not _is_holder_alive(target, alive_fn)
            ):
                target["tokens"] = None
                target["spendUsd"] = None
                target["usageKnown"] = False
                target.pop("priorUsage", None)
            target["state"] = "reserved"
            target["pid"] = pid
            if target.get("pausedAt") is not None:
                target["pausedAt"] = None
                target["priorUsage"] = True
            self._write_state_locked(state)

            return Reservation(
                id=reservation_id,
                scope_key=self.key,
                dispatch_id=str(target["dispatchId"]),
                attempt=int(target["attempt"]),
                pid=pid,
                harness=str(target["harness"]),
                route=target.get("route"),
                model=target.get("model"),
                started_at=str(target["startedAt"]),
                state="reserved",
                decision=decision,
            )

    def settle(
        self,
        reservation_id: str,
        *,
        usage: TokenUsage | None,
        now: Now | None = None,
    ) -> None:
        """Settle a ``reserved`` or ``uncertain`` reservation with observed usage."""
        policy = self._require_policy()
        now_iso = _format_timestamp(_coerce_now(now))

        with self._locked():
            state = self._read_state_locked(policy)
            target = next(
                (entry for entry in state["reservations"] if entry["id"] == reservation_id),
                None,
            )
            if target is None:
                raise PolicyError(f"unknown reservation {reservation_id!r}")
            if target["state"] not in {"reserved", "uncertain"}:
                raise PolicyError(
                    f"cannot settle reservation {reservation_id!r} in state {target['state']!r}"
                )
            tokens, spend_usd, usage_known = _accumulate_usage(target, usage)
            target["state"] = "settled"
            target["tokens"] = tokens
            target["spendUsd"] = spend_usd
            target["usageKnown"] = usage_known
            target.pop("priorUsage", None)
            target["settledAt"] = now_iso
            self._write_state_locked(state)

    def release(
        self,
        reservation_id: str,
        *,
        now: Now | None = None,
    ) -> None:
        """Release a reservation for a launch that provably never started."""
        policy = self._require_policy()
        _ = _coerce_now(now)

        with self._locked():
            state = self._read_state_locked(policy)
            target = next(
                (entry for entry in state["reservations"] if entry["id"] == reservation_id),
                None,
            )
            if target is None:
                raise PolicyError(f"unknown reservation {reservation_id!r}")
            if target["state"] == "settled":
                raise PolicyError(f"cannot release already settled reservation {reservation_id!r}")
            if target["state"] == "released":
                return
            target["state"] = "released"
            self._write_state_locked(state)


def evaluate_scope_readonly(
    env: Mapping[str, str],
    scope_key_str: str | None,
    loaded_policy: Policy,
    facts: RouteFacts,
    *,
    now: Now | None = None,
) -> Decision:
    """Evaluate *loaded_policy* for *facts* without reserving or creating scope files."""
    if scope_key_str is not None:
        scope = PolicyScope(env, scope_key_str)
        if scope.path.exists():
            return scope.open(loaded_policy).check(facts, now=now)
    now_dt = _coerce_now(now)
    return _evaluate_policy(
        loaded_policy,
        {"createdAt": None, "reservations": []},
        facts,
        now_dt=now_dt,
        alive_fn=_default_pid_alive,
    )
