"""Offline routing explanation, frozen availability snapshots, and trace diffing (R19).

This module sits on the lightweight shim path: it imports only the Python
standard library and ``pitwall.agents`` modules already on the shim path.
Nothing here launches processes, opens sockets, or writes state under the
agents state root during explanation or snapshot capture.
"""

from __future__ import annotations

import contextlib
import copy
import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from pitwall.providers.model_studio import catalog as model_studio

from . import policy as _policy
from . import profiles, profiles_resolve, rests
from .errors import ProfileConfigError, UsageError
from .inspection import _SECRET_PATTERNS
from .paths import state_root
from .policy import Policy
from .registry import RegistryError, load_registry
from .run_store import atomic_write_json
from .setup import environment_with_user_bins, resolve_harness_binary
from .usage import accounts, cache
from .usage import rows as usage_rows

SCHEMA_VERSION = 1

_URL_RE = re.compile(r"https?://[^\s'\"<>]+", re.IGNORECASE)
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_SECRET_KEY_RE = re.compile(r"apikey|api_key|token(?!s)|secret|password|passwd|pwd", re.IGNORECASE)
# Route names treat "." and "-" as part of the token, so account labels must
# not use ``\b`` (that boundary splits ``local-b`` and ``local-only``).
_ROUTE_NAME_TOKEN_RE = re.compile(r"[A-Za-z0-9._-]+")
_ENV_DIR_VARS = ("CLAUDE_CONFIG_DIR", "CODEX_HOME")

__all__ = [
    "Availability",
    "SCHEMA_VERSION",
    "availability_snapshot",
    "dump_snapshot",
    "evaluate_policy_pure",
    "explain",
    "explain_diff",
    "load_snapshot",
    "render_explain_text",
]


@dataclass(frozen=True, slots=True)
class Availability:
    """Frozen snapshot of time- and state-dependent inputs for ``explain``."""

    now: datetime
    rests: Mapping[str, Mapping[str, Any]]
    usage: Mapping[str, Mapping[str, Any]]
    self_heal: Mapping[str, bool]

    def to_dict(self) -> dict[str, Any]:
        return {
            "schemaVersion": SCHEMA_VERSION,
            "now": _iso_utc(self.now),
            "rests": {subject: dict(entry) for subject, entry in sorted(self.rests.items())},
            "usage": {subject: dict(entry) for subject, entry in sorted(self.usage.items())},
            "selfHeal": {route: bool(needed) for route, needed in sorted(self.self_heal.items())},
        }

    @property
    def digest(self) -> str:
        canonical = json.dumps(
            self.to_dict(), sort_keys=True, separators=(",", ":"), allow_nan=False
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> Availability:
        if not isinstance(value, Mapping):
            raise ValueError("snapshot must be a JSON object")
        if value.get("schemaVersion") != SCHEMA_VERSION:
            raise ValueError(f"snapshot schemaVersion must be {SCHEMA_VERSION}")
        raw_now = value.get("now")
        if not isinstance(raw_now, str) or not raw_now:
            raise ValueError("snapshot 'now' must be an ISO-8601 timestamp string")
        now_dt = _policy._parse_timestamp(raw_now)
        raw_rests = value.get("rests", {})
        raw_usage = value.get("usage", {})
        raw_self_heal = value.get("selfHeal", {})
        if not isinstance(raw_rests, Mapping):
            raise ValueError("snapshot 'rests' must be an object")
        if not isinstance(raw_usage, Mapping):
            raise ValueError("snapshot 'usage' must be an object")
        if not isinstance(raw_self_heal, Mapping):
            raise ValueError("snapshot 'selfHeal' must be an object")
        rests_map: dict[str, dict[str, Any]] = {}
        for subject, entry in raw_rests.items():
            if not isinstance(subject, str) or not isinstance(entry, Mapping):
                raise ValueError("snapshot rest entries must be objects keyed by subject")
            rests_map[subject] = dict(entry)
        usage_map: dict[str, dict[str, Any]] = {}
        for subject, entry in raw_usage.items():
            if not isinstance(subject, str) or not isinstance(entry, Mapping):
                raise ValueError("snapshot usage entries must be objects keyed by subject")
            usage_map[subject] = dict(entry)
        self_heal_map: dict[str, bool] = {}
        for route_name, needed in raw_self_heal.items():
            if not isinstance(route_name, str) or not isinstance(needed, bool):
                raise ValueError("snapshot selfHeal entries must be booleans keyed by route")
            self_heal_map[route_name] = needed
        return cls(
            now=now_dt,
            rests=rests_map,
            usage=usage_map,
            self_heal=self_heal_map,
        )


def _iso_utc(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _normalize_config(config: Mapping[str, Any], registry: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize partial or raw profile mappings without mutating *config*."""
    del registry  # kept for symmetric signature with load_profiles / validate_profiles
    base = profiles.empty_profiles()
    normalized: dict[str, Any] = {
        "schemaVersion": int(config.get("schemaVersion", base["schemaVersion"])),
        "defaults": {**base["defaults"], **(config.get("defaults") or {})},
        "endpoints": {k: dict(v) for k, v in (config.get("endpoints") or {}).items()},
        "harnesses": {k: dict(v) for k, v in (config.get("harnesses") or {}).items()},
        "models": {},
    }
    if "groups" in config and isinstance(config["groups"], Mapping):
        normalized["groups"] = {
            k: {"members": list(v["members"])}
            for k, v in config["groups"].items()
            if isinstance(v, Mapping) and isinstance(v.get("members"), list)
        }
    if "pitwall" in config and isinstance(config["pitwall"], Mapping):
        normalized["pitwall"] = dict(config["pitwall"])

    endpoints_map: dict[str, dict[str, Any]] = {}
    for ep_name, ep_val in normalized["endpoints"].items():
        ep_dict = dict(ep_val)
        if ep_dict.get("kind") == model_studio.KIND and "baseUrl" not in ep_dict:
            with contextlib.suppress(model_studio.ModelStudioConfigError):
                ep_dict = model_studio.validate_endpoint(ep_dict, f"endpoints.{ep_name}")
        endpoints_map[ep_name] = ep_dict
    normalized["endpoints"] = endpoints_map

    for name, raw_entry in (config.get("models") or {}).items():
        if not isinstance(raw_entry, Mapping):
            continue
        entry = dict(raw_entry)
        raw_ep = entry.get("endpoint")
        if isinstance(raw_ep, str) and not isinstance(raw_ep, profiles.EndpointReference):
            if raw_ep in endpoints_map:
                entry["endpoint"] = profiles.EndpointReference(raw_ep, endpoints_map[raw_ep])
        elif isinstance(raw_ep, Mapping):
            ep_dict = dict(raw_ep)
            if ep_dict.get("kind") == model_studio.KIND and "baseUrl" not in ep_dict:
                with contextlib.suppress(model_studio.ModelStudioConfigError):
                    ep_dict = model_studio.validate_endpoint(ep_dict, f"models.{name}.endpoint")
            entry["endpoint"] = ep_dict
        normalized["models"][name] = entry
    return normalized


@dataclass(frozen=True, slots=True)
class _RedactionContext:
    secrets: tuple[str, ...]
    urls: tuple[str, ...]
    hosts: tuple[str, ...]
    accounts: tuple[str, ...]
    paths: tuple[str, ...]


def _collect_redaction_context(
    config: Mapping[str, Any], env: Mapping[str, str]
) -> _RedactionContext:
    secret_values: set[str] = set()
    urls: set[str] = set()
    hosts: set[str] = set()
    account_ids: set[str] = set()
    path_values: set[str] = set()

    def add_url(raw_url: Any) -> None:
        if not isinstance(raw_url, str) or not raw_url:
            return
        urls.add(raw_url)
        parts = urlsplit(raw_url)
        if parts.netloc:
            hosts.add(parts.netloc)
        if parts.hostname:
            hosts.add(parts.hostname)

    def add_secret_env(var_name: Any) -> None:
        if not isinstance(var_name, str) or not var_name:
            return
        val = env.get(var_name, "")
        if val and len(val) >= 3:
            secret_values.add(val)

    for key, val in env.items():
        if not isinstance(val, str) or not val:
            continue
        if _SECRET_KEY_RE.search(key) and len(val) >= 3:
            secret_values.add(val)
        elif key in _ENV_DIR_VARS:
            path_values.add(val)
        elif "@" in val and _EMAIL_RE.search(val):
            account_ids.add(val)

    pitwall_cfg = config.get("pitwall")
    if isinstance(pitwall_cfg, Mapping):
        add_url(pitwall_cfg.get("url"))

    for ep in (config.get("endpoints") or {}).values():
        if not isinstance(ep, Mapping):
            continue
        add_url(ep.get("baseUrl"))
        add_secret_env(ep.get("apiKeyEnv"))

    for entry in (config.get("models") or {}).values():
        if not isinstance(entry, Mapping):
            continue
        ep = profiles.resolved_endpoint(entry)
        if isinstance(ep, Mapping):
            add_url(ep.get("baseUrl"))
            add_secret_env(ep.get("apiKeyEnv"))
        origin = entry.get("origin")
        if isinstance(origin, Mapping):
            add_url(origin.get("url"))
        acct = entry.get("account")
        if isinstance(acct, str) and acct:
            account_ids.add(acct)
        entry_env = entry.get("env")
        if isinstance(entry_env, Mapping):
            for k, v in entry_env.items():
                if not isinstance(k, str) or not isinstance(v, str) or not v:
                    continue
                if _SECRET_KEY_RE.search(k) and len(v) >= 3:
                    secret_values.add(v)
                elif k in _ENV_DIR_VARS:
                    path_values.add(v)

    return _RedactionContext(
        secrets=tuple(sorted(secret_values, key=len, reverse=True)),
        urls=tuple(sorted(urls, key=len, reverse=True)),
        hosts=tuple(sorted(hosts, key=len, reverse=True)),
        accounts=tuple(sorted(account_ids, key=len, reverse=True)),
        paths=tuple(sorted(path_values, key=len, reverse=True)),
    )


def _redact_account_tokens(text: str, accounts: tuple[str, ...]) -> str:
    """Replace account labels only where they are a whole route-name token."""
    if not accounts or not text:
        return text
    labels = frozenset(accounts)

    def replace(match: re.Match[str]) -> str:
        token = match.group(0)
        if token in labels:
            return "[REDACTED_ACCOUNT]"
        return token

    return _ROUTE_NAME_TOKEN_RE.sub(replace, text)


def _redact_text(text: str, ctx: _RedactionContext, *, exact_accounts_only: bool = False) -> str:
    if exact_accounts_only and text in ctx.accounts:
        return "[REDACTED_ACCOUNT]"
    redacted = text
    for secret in ctx.secrets:
        redacted = redacted.replace(secret, "[REDACTED]")
    for pattern in _SECRET_PATTERNS:
        redacted = pattern.sub("[REDACTED]", redacted)
    for url in ctx.urls:
        redacted = redacted.replace(url, "[REDACTED_URL]")
    redacted = _URL_RE.sub("[REDACTED_URL]", redacted)
    redacted = _EMAIL_RE.sub("[REDACTED_EMAIL]", redacted)
    for host in ctx.hosts:
        redacted = redacted.replace(host, "[REDACTED_HOST]")
    if not exact_accounts_only:
        redacted = _redact_account_tokens(redacted, ctx.accounts)
    for path_val in ctx.paths:
        redacted = redacted.replace(path_val, "[REDACTED_PATH]")
    return redacted


def _redact_route_name(route: str, ctx: _RedactionContext) -> str:
    return _redact_text(route, ctx, exact_accounts_only=True)


def _redact_scope_state(scope_state: Mapping[str, Any], ctx: _RedactionContext) -> dict[str, Any]:
    """Return a copy of *scope_state* with account-identifier route names redacted."""
    redacted_reservations: list[dict[str, Any]] = []
    for entry in scope_state.get("reservations", []):
        if not isinstance(entry, Mapping):
            continue
        copy_entry = dict(entry)
        route_val = copy_entry.get("route")
        if isinstance(route_val, str):
            copy_entry["route"] = _redact_route_name(route_val, ctx)
        redacted_reservations.append(copy_entry)
    return {
        "createdAt": scope_state.get("createdAt"),
        "reservations": redacted_reservations,
    }


def _read_rest_readonly(path: Path) -> rests.Rest | None:
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(document, Mapping):
            return None
        return rests.Rest.from_dict(document)
    except OSError, ValueError, KeyError, TypeError:
        return None


def _read_legacy_lockout_readonly(
    env: Mapping[str, str], subject: str, now_dt: datetime
) -> rests.Rest | None:
    """Read legacy ``exhausted.json`` without migrating or writing to disk."""
    slots = state_root(env) / "endpoint-slots"
    try:
        directories = sorted(slots.iterdir())
    except OSError:
        return None
    for directory in directories:
        if not directory.is_dir() or rests.sanitize("endpoint-" + directory.name) != subject:
            continue
        legacy = directory / "exhausted.json"
        if not legacy.is_file():
            return None
        return rests._legacy_rest(legacy, subject, now_dt)
    return None


def _rest_record_to_dict(rest: rests.Rest, ctx: _RedactionContext) -> dict[str, Any]:
    return {
        "subject": rest.subject,
        "kind": rest.kind,
        "until": _iso_utc(rest.until),
        "untilSource": rest.until_source,
        "rung": rest.rung,
        "failures": rest.failures,
        "harness": rest.harness,
        "route": _redact_route_name(rest.route, ctx) if rest.route is not None else None,
        "evidence": _redact_text(rest.evidence, ctx) if rest.evidence else "",
        "setAt": _iso_utc(rest.set_at),
    }


def _candidate_subject_fallback(
    name: str,
    entry: Mapping[str, Any],
    *,
    config: Mapping[str, Any],
    registry: Mapping[str, Any],
    env: Mapping[str, str],
    home: Path,
) -> str | None:
    try:
        harness = profiles_resolve.effective_harness(entry, routes=config, registry=registry)
    except KeyError, TypeError, ValueError:
        return None
    model = str(entry.get("model") or "") or None
    ep = profiles.resolved_endpoint(entry)
    ep_name: str | None = None
    if ep is not None:
        raw_ep = entry.get("endpoint")
        ep_name = str(raw_ep) if isinstance(raw_ep, profiles.EndpointReference) else name
    child_env = dict(env)
    entry_env = entry.get("env")
    if isinstance(entry_env, Mapping):
        child_env.update({str(k): str(v) for k, v in entry_env.items()})
    child_home = Path(child_env["HOME"]).expanduser() if "HOME" in child_env else home
    return rests.subject_for(
        harness=harness,
        model=model,
        endpoint=ep_name,
        env=child_env,
        home=child_home,
    )


def _cached_usage_rows(
    env: Mapping[str, str],
    config: Mapping[str, Any],
    registry: Mapping[str, Any],
    home: Path,
    now_dt: datetime,
    rests_map: Mapping[str, Mapping[str, Any]],
) -> dict[str, dict[str, Any]]:
    detection = environment_with_user_bins(env, home)

    def installed(harness: str) -> bool:
        return resolve_harness_binary(harness, detection, home) is not None

    discovered = accounts.discover(config, registry, env, home, installed=installed)
    row_items: list[tuple[accounts.Account, usage_rows.Row, str, str | None]] = []
    epoch = now_dt.timestamp()

    for account in discovered:
        entry = None if account.problem else cache.load(env, account.plan, account.label)
        observed_at: str | None = None
        if account.problem:
            row = usage_rows.Row(
                plan=account.plan,
                account=account.label,
                routes=account.routes,
                label=accounts.LABELS[account.plan],
                tier="",
                windows=(),
                status="error",
                detail="",
                observed_at=usage_rows.iso_utc(now_dt),
            )
            freshness = "error"
        elif entry is None:
            row = usage_rows.Row(
                plan=account.plan,
                account=account.label,
                routes=account.routes,
                label=accounts.LABELS[account.plan],
                tier="",
                windows=(),
                status="unknown",
                detail="",
                observed_at=usage_rows.iso_utc(now_dt),
            )
            freshness = "missing"
        else:
            stored = entry.get("row")
            parsed: usage_rows.Row | None = None
            if isinstance(stored, dict):
                try:
                    parsed = usage_rows.Row.from_dict(stored)
                except KeyError, TypeError, ValueError:
                    parsed = None
            is_due = cache.due(entry, account.plan, epoch)
            failure = entry.get("error")
            if parsed is not None:
                observed_at = parsed.observed_at
                if failure:
                    row = usage_rows.Row(
                        plan=parsed.plan,
                        account=account.label,
                        routes=account.routes,
                        label=parsed.label,
                        tier=parsed.tier,
                        windows=parsed.windows,
                        status="stale",
                        detail="",
                        observed_at=parsed.observed_at,
                    )
                    freshness = "stale"
                else:
                    row = usage_rows.Row(
                        plan=parsed.plan,
                        account=account.label,
                        routes=account.routes,
                        label=parsed.label,
                        tier=parsed.tier,
                        windows=parsed.windows,
                        status=parsed.status,
                        detail="",
                        observed_at=parsed.observed_at,
                    )
                    freshness = "stale" if is_due else "fresh"
            else:
                row = usage_rows.Row(
                    plan=account.plan,
                    account=account.label,
                    routes=account.routes,
                    label=accounts.LABELS[account.plan],
                    tier="",
                    windows=(),
                    status="error",
                    detail="",
                    observed_at=usage_rows.from_epoch(float(entry["attemptedAt"])),
                )
                observed_at = row.observed_at
                freshness = "error"

        for subj in rests.account_subjects(account, env, home):
            rest_dict = rests_map.get(subj)
            if rest_dict is None:
                continue
            try:
                until_dt = _policy._parse_timestamp(str(rest_dict["until"]))
            except KeyError, _policy.PolicyError:
                continue
            if until_dt > now_dt:
                row = usage_rows.Row(
                    plan=row.plan,
                    account=row.account,
                    routes=row.routes,
                    label=row.label,
                    tier=row.tier,
                    windows=row.windows,
                    status="limit",
                    detail=row.detail,
                    observed_at=row.observed_at,
                )
                break
        row_items.append((account, row, freshness, observed_at))

    if not row_items:
        return {}

    ranks = usage_rows.rank([item[1] for item in row_items], now_dt)
    usage_map: dict[str, dict[str, Any]] = {}
    for (account, row, freshness, observed_at), (rank_pos, _band) in zip(
        row_items, ranks, strict=True
    ):
        window_pct = usage_rows._fullest(row)
        payload = {
            "plan": account.plan,
            "status": row.status,
            "freshness": freshness,
            "rank": rank_pos,
            "windowPct": window_pct,
            "observedAt": observed_at,
        }
        for subj in rests.account_subjects(account, env, home):
            usage_map[subj] = dict(payload)
    return usage_map


def availability_snapshot(
    env: Mapping[str, str],
    config: Mapping[str, Any],
    now: _policy.Now | None = None,
    *,
    registry: Mapping[str, Any] | None = None,
    home: Path | None = None,
) -> Availability:
    """Capture a frozen availability snapshot by reading existing state only."""
    now_dt = _policy._coerce_now(now)
    reg = registry if registry is not None else load_registry()
    norm_config = _normalize_config(config, reg)
    home_dir = home if home is not None else Path(env.get("HOME", "~")).expanduser()
    redact_ctx = _collect_redaction_context(norm_config, env)

    rests_map: dict[str, dict[str, Any]] = {}
    rests_dir = state_root(env) / "rests"
    if rests_dir.is_dir():
        for path in sorted(rests_dir.glob("*.json")):
            rest = _read_rest_readonly(path)
            if rest is not None:
                rests_map[rest.subject] = _rest_record_to_dict(rest, redact_ctx)

    self_heal_map: dict[str, bool] = {}
    for route_name, entry in norm_config.get("models", {}).items():
        self_heal_map[route_name] = bool(profiles_resolve._needs_self_heal(entry, now=now_dt))
        subject = _candidate_subject_fallback(
            route_name, entry, config=norm_config, registry=reg, env=env, home=home_dir
        )
        if subject and subject not in rests_map and subject.startswith("endpoint-"):
            legacy = _read_legacy_lockout_readonly(env, subject, now_dt)
            if legacy is not None:
                rests_map[subject] = _rest_record_to_dict(legacy, redact_ctx)

    usage_map = _cached_usage_rows(env, norm_config, reg, home_dir, now_dt, rests_map)
    return Availability(
        now=now_dt,
        rests=rests_map,
        usage=usage_map,
        self_heal=self_heal_map,
    )


def dump_snapshot(snapshot: Availability, path: str | Path) -> Path:
    """Write *snapshot* as JSON to *path*."""
    target = Path(path)
    atomic_write_json(target, snapshot.to_dict())
    return target


def load_snapshot(path: str | Path) -> Availability:
    """Load and validate an ``Availability`` snapshot from *path*."""
    target = Path(path)
    raw = json.loads(target.read_text(encoding="utf-8"))
    return Availability.from_dict(raw)


def evaluate_policy_pure(
    loaded_policy: Policy,
    scope_state: Mapping[str, Any] | None,
    facts: _policy.RouteFacts,
    *,
    now: _policy.Now | None = None,
) -> _policy.Decision:
    """Pure wrapper around ``policy._evaluate_policy`` that never writes state."""
    now_dt = _policy._coerce_now(now)
    normalized_state: dict[str, Any] = {
        "createdAt": scope_state.get("createdAt") if scope_state is not None else None,
        "reservations": list(scope_state.get("reservations", []))
        if scope_state is not None
        else [],
    }
    return _policy._evaluate_policy(
        loaded_policy,
        normalized_state,
        facts,
        now_dt=now_dt,
        alive_fn=_policy._default_pid_alive,
    )


def _read_scope_state_readonly(
    env: Mapping[str, str],
    loaded_policy: Policy,
    *,
    redact_ctx: _RedactionContext | None = None,
) -> dict[str, Any]:
    """Read an inherited policy scope file without creating directories or lock files."""
    empty_state: dict[str, Any] = {"createdAt": None, "reservations": []}
    env_scope_key = env.get(_policy.POLICY_ENV_VAR) or None
    if env_scope_key is None:
        return empty_state
    probe = _policy.PolicyScope(env, env_scope_key)
    if not probe.path.is_file():
        return empty_state
    try:
        raw = probe.path.read_text(encoding="utf-8")
        doc = json.loads(raw, parse_constant=_policy._reject_json_constant)
    except (OSError, ValueError) as exc:
        raise _policy.PolicyError(
            f"cannot read policy scope state for {env_scope_key!r}: {exc}"
        ) from exc
    if not isinstance(doc, dict) or doc.get("schemaVersion") != _policy.SCHEMA_VERSION:
        raise _policy.PolicyError("invalid policy scope state schemaVersion")
    if doc.get("key") != env_scope_key:
        raise _policy.PolicyError("policy scope state key mismatch")
    if doc.get("policyDigest") != loaded_policy.digest:
        raise _policy.PolicyError("policy changed for an existing scope")
    reservations = doc.get("reservations")
    if not isinstance(reservations, list):
        raise _policy.PolicyError("invalid reservations in policy scope state")
    if redact_ctx is None:
        reg: Mapping[str, Any] = {"harnesses": {}}
        cfg: Mapping[str, Any] = profiles.empty_profiles()
        with contextlib.suppress(
            OSError, ProfileConfigError, profiles.ProfilesError, RegistryError
        ):
            reg = load_registry()
            cfg = profiles.load_profiles(env, registry=reg)
        redact_ctx = _collect_redaction_context(_normalize_config(cfg, reg), env)
    return _redact_scope_state(
        {"createdAt": doc.get("createdAt"), "reservations": reservations},
        redact_ctx,
    )


def _policy_summary(loaded_policy: Policy, ctx: _RedactionContext) -> dict[str, Any]:
    summary = copy.deepcopy(loaded_policy.to_dict())
    if "routes" in summary and isinstance(summary["routes"], list):
        summary["routes"] = [_redact_text(str(item), ctx) for item in summary["routes"]]
    return summary


def _active_rest_from_snapshot(
    availability: Availability, subject: str | None, now_dt: datetime, ctx: _RedactionContext
) -> dict[str, Any] | None:
    if not subject:
        return None
    entry = availability.rests.get(subject)
    if entry is None:
        return None
    try:
        until_dt = _policy._parse_timestamp(str(entry["until"]))
    except KeyError, _policy.PolicyError:
        return None
    if until_dt <= now_dt:
        return None
    kind = str(entry.get("kind") or "rest")
    source = str(entry.get("untilSource") or "")
    evidence = _redact_text(str(entry.get("evidence") or ""), ctx)
    if evidence:
        reason = f"{kind}: {evidence}"
    elif source:
        reason = f"{kind} ({source})"
    else:
        reason = kind
    return {"until": _iso_utc(until_dt), "reason": _redact_text(reason, ctx)}


def _account_from_snapshot(
    availability: Availability,
    subject: str | None,
    rest_info: Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    if not subject:
        return None
    raw = availability.usage.get(subject)
    if raw is None:
        return None
    status = "limit" if rest_info is not None else str(raw.get("status") or "unknown")
    freshness = str(raw.get("freshness") or "unknown")
    rank = raw.get("rank")
    window_pct = raw.get("windowPct")
    return {
        "status": status,
        "freshness": freshness,
        "rank": int(rank) if isinstance(rank, int) and not isinstance(rank, bool) else None,
        "windowPct": (
            int(window_pct)
            if isinstance(window_pct, int) and not isinstance(window_pct, bool)
            else None
        ),
    }


def _fallback_candidate_facts(
    member_spec: str,
    *,
    config: Mapping[str, Any],
    registry: Mapping[str, Any],
    env: Mapping[str, str],
    home: Path,
) -> tuple[str, str | None, str | None, bool | None, str | None]:
    try:
        name, override = profiles_resolve.parse_spec(member_spec)
    except UsageError:
        return member_spec, None, None, None, None
    entry = config.get("models", {}).get(name)
    if not isinstance(entry, Mapping):
        return name, override, None, None, None
    model = str(entry.get("model") or "") or None
    harness: str | None = override
    if harness is None:
        try:
            harness = profiles_resolve.effective_harness(entry, routes=config, registry=registry)
        except KeyError, TypeError, ValueError:
            harness = None
    endpoint = _policy._entry_endpoint(entry)
    ep_host = (
        urlsplit(str(endpoint["baseUrl"])).netloc
        if isinstance(endpoint, Mapping) and endpoint.get("baseUrl")
        else None
    )
    local = _policy._classify_locality(
        type(
            "_Fallback",
            (),
            {"entry": entry, "endpoint_host": ep_host},
        )()
    )
    subject = _candidate_subject_fallback(
        name, entry, config=config, registry=registry, env=env, home=home
    )
    return name, harness, model, local, subject


def _add_reason(reasons: list[str], code: str) -> None:
    if code not in reasons:
        reasons.append(code)


def _evaluate_candidate(
    position: int,
    member_spec: str,
    *,
    config: Mapping[str, Any],
    registry: Mapping[str, Any],
    env: Mapping[str, str],
    home: Path,
    now_dt: datetime,
    loaded_policy: Policy | None,
    scope_state: Mapping[str, Any] | None,
    availability: Availability,
    redact_ctx: _RedactionContext,
    in_group: bool = False,
) -> tuple[dict[str, Any], list[tuple[str, str]], list[str]]:
    """Evaluate one candidate without writing state or launching subprocesses."""
    skip_reasons: list[str] = []
    policy_refusals: list[tuple[str, str]] = []
    failure_reasons: list[str] = []

    try:
        name, _override = profiles_resolve.parse_spec(member_spec)
    except UsageError as exc:
        msg = _redact_text(str(exc), redact_ctx)
        _add_reason(skip_reasons, "unresolvable")
        failure_reasons.append(msg)
        return (
            {
                "position": position,
                "route": _redact_route_name(member_spec, redact_ctx),
                "harness": None,
                "model": None,
                "local": None,
                "eligible": False,
                "skipReasons": skip_reasons,
                "notes": [],
                "rest": None,
                "account": None,
            },
            policy_refusals,
            failure_reasons,
        )

    self_heal_needed = bool(availability.self_heal.get(name, False))
    resolved: profiles_resolve.ResolvedProfile | None = None
    resolve_error: str | None = None
    try:
        resolved = profiles_resolve.resolve_profile(
            member_spec,
            registry=registry,
            routes=config,
            env=env,
            home=home,
            prompt_source="<prompt>",
            caller_args=(),
            now=now_dt,
        )
    except (UsageError, ProfileConfigError, profiles.ProfilesError, RegistryError) as exc:
        resolve_error = _redact_text(str(exc), redact_ctx)

    subject: str | None
    if resolved is not None:
        route_name = resolved.name
        harness: str | None = resolved.harness
        model: str | None = resolved.model
        facts = _policy.route_facts(resolved, resolved.harness, resolved.model)
        local = facts.local
        _, subject = profiles_resolve.group_member_context(resolved, env, home)
        try:
            profiles_resolve._model_studio_preflight(resolved, env)
        except ProfileConfigError as exc:
            _add_reason(skip_reasons, "model-studio-preflight")
            failure_reasons.append(_redact_text(str(exc), redact_ctx))
    else:
        route_name, harness, model, local, subject = _fallback_candidate_facts(
            member_spec, config=config, registry=registry, env=env, home=home
        )
        facts = _policy.RouteFacts(
            harness=harness or "",
            route=route_name if route_name in config.get("models", {}) else None,
            model=model,
            local=local,
        )
        if not (self_heal_needed and "expired" in (resolve_error or "").lower()):
            _add_reason(skip_reasons, "unresolvable")
            if resolve_error:
                failure_reasons.append(resolve_error)

    notes: list[str] = []
    if self_heal_needed:
        # Group dispatch does not self-heal or skip a member that still resolves.
        # A single named route does self-heal, and spend policy refuses that.
        if in_group and resolved is not None:
            notes.append("may need self-heal")
        else:
            _add_reason(skip_reasons, "self-heal-needed")
            failure_reasons.append(
                _redact_text(f"route {route_name!r} needs self-heal", redact_ctx)
            )
            if loaded_policy is not None and loaded_policy.spend_usd is not None:
                _add_reason(skip_reasons, profiles_resolve.POLICY_SELF_HEAL_SPEND)
                reason = _redact_text(profiles_resolve._SELF_HEAL_SPEND_REASON, redact_ctx)
                policy_refusals.append((profiles_resolve.POLICY_SELF_HEAL_SPEND, reason))
                failure_reasons.append(reason)

    if loaded_policy is not None and (resolved is not None or harness is not None):
        decision = evaluate_policy_pure(loaded_policy, scope_state, facts, now=now_dt)
        if not decision.allowed:
            code = decision.code or "policy.refused"
            reason = _redact_text(decision.reason, redact_ctx)
            _add_reason(skip_reasons, code)
            policy_refusals.append((code, reason))
            failure_reasons.append(reason)

    rest_info = _active_rest_from_snapshot(availability, subject, now_dt, redact_ctx)
    if rest_info is not None:
        _add_reason(skip_reasons, "rest")
        failure_reasons.append(f"resting until {rest_info['until']} ({rest_info['reason']})")

    account_info = _account_from_snapshot(availability, subject, rest_info)
    candidate = {
        "position": position,
        "route": _redact_route_name(route_name, redact_ctx),
        "harness": harness,
        "model": model,
        "local": local,
        "eligible": len(skip_reasons) == 0,
        "skipReasons": skip_reasons,
        "notes": notes,
        "rest": rest_info,
        "account": account_info,
    }
    return candidate, policy_refusals, failure_reasons


def _verification_and_expected(
    *,
    chosen_route: str | None,
    requested_name: str,
    kind: str,
    chosen_harness: str | None,
    config: Mapping[str, Any],
    registry: Mapping[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    entry_name = chosen_route or (requested_name if kind == "route" else None)
    entry = config.get("models", {}).get(entry_name) if entry_name else None
    has_explicit_mode = isinstance(entry, Mapping) and "taskMode" in entry
    task_mode = (
        str(entry["taskMode"]) if isinstance(entry, Mapping) and "taskMode" in entry else "read"
    )
    workspace = (
        str(entry["workspace"]) if isinstance(entry, Mapping) and "workspace" in entry else "shared"
    )
    expected_type = "change" if task_mode == "write" else "answer"

    harness_def = registry.get("harnesses", {}).get(chosen_harness or "")
    prompt_delivery = (
        str(harness_def["promptDelivery"])
        if isinstance(harness_def, Mapping) and "promptDelivery" in harness_def
        else None
    )

    expected_output: dict[str, Any] = {
        "type": expected_type,
        "taskMode": task_mode,
        "workspace": workspace,
        "nonEmptyStdout": expected_type == "answer",
    }
    if prompt_delivery is not None:
        expected_output["promptDelivery"] = prompt_delivery

    if chosen_route is None and not has_explicit_mode:
        verification: dict[str, Any] = {"required": [], "source": "none"}
    elif expected_type == "change":
        verification = {
            "required": ["deliverable.change", "independent.verification"],
            "source": "route.taskMode",
        }
    else:
        verification = {
            "required": ["response.valid", "answer.nonempty"],
            "source": "route.taskMode" if has_explicit_mode else "default",
        }

    return verification, expected_output


def explain(
    spec_or_group: str,
    *,
    env: Mapping[str, str],
    config: Mapping[str, Any],
    now: _policy.Now | None = None,
    policy: Policy | None = None,
    scope_state: Mapping[str, Any] | None = None,
    availability: Availability | None = None,
    registry: Mapping[str, Any] | None = None,
    home: Path | None = None,
) -> dict[str, Any]:
    """Explain offline route or group resolution as a pure, redacted schemaVersion=1 trace."""
    reg = registry if registry is not None else load_registry()
    norm_config = _normalize_config(config, reg)
    home_dir = home if home is not None else Path(env.get("HOME", "~")).expanduser()
    now_dt = (
        _policy._coerce_now(now)
        if now is not None
        else (availability.now if availability is not None else _policy._coerce_now(None))
    )
    snap = (
        availability
        if availability is not None
        else availability_snapshot(env, norm_config, now_dt, registry=reg, home=home_dir)
    )
    redact_ctx = _collect_redaction_context(norm_config, env)

    effective_scope_state: dict[str, Any] | None = None
    policy_block: dict[str, Any] | None = None
    if policy is not None:
        effective_scope_state = (
            {
                "createdAt": scope_state.get("createdAt"),
                "reservations": list(scope_state.get("reservations", [])),
            }
            if scope_state is not None
            else _read_scope_state_readonly(env, policy, redact_ctx=redact_ctx)
        )
        baseline_decision = evaluate_policy_pure(
            policy,
            effective_scope_state,
            _policy.RouteFacts(harness="", route=None, model=None, local=None),
            now=now_dt,
        )
        policy_block = {
            "digest": policy.digest,
            "summary": _policy_summary(policy, redact_ctx),
            "remaining": dict(baseline_decision.remaining),
        }

    spec_valid = True
    try:
        requested_name, _override = profiles_resolve.parse_spec(spec_or_group)
    except UsageError:
        requested_name = spec_or_group
        spec_valid = False

    groups = norm_config.get("groups") or {}
    models = norm_config.get("models") or {}
    if spec_valid and requested_name in groups:
        kind = "group"
        member_specs = list(groups[requested_name]["members"])
    elif spec_valid and requested_name in models:
        kind = "route"
        member_specs = [spec_or_group]
    else:
        kind = "harness"
        member_specs = [spec_or_group]

    candidates: list[dict[str, Any]] = []
    all_policy_refusals: list[tuple[str, str]] = []
    all_failure_reasons: list[str] = []

    for position, member in enumerate(member_specs, start=1):
        cand, pol_refusals, fail_reasons = _evaluate_candidate(
            position,
            member,
            config=norm_config,
            registry=reg,
            env=env,
            home=home_dir,
            now_dt=now_dt,
            loaded_policy=policy,
            scope_state=effective_scope_state,
            availability=snap,
            redact_ctx=redact_ctx,
            in_group=(kind == "group"),
        )
        candidates.append(cand)
        all_policy_refusals.extend(pol_refusals)
        all_failure_reasons.extend(fail_reasons)

    first_eligible = next((cand for cand in candidates if cand["eligible"]), None)
    chosen_raw_route: str | None = None
    if first_eligible is not None:
        member_spec_chosen = member_specs[int(first_eligible["position"]) - 1]
        try:
            chosen_raw_route, _ = profiles_resolve.parse_spec(member_spec_chosen)
        except UsageError:
            chosen_raw_route = first_eligible["route"]
        chosen: dict[str, Any] | None = {
            "route": first_eligible["route"],
            "harness": first_eligible["harness"],
            "model": first_eligible["model"],
        }
        abstained: dict[str, Any] | None = None
    else:
        chosen = None
        single_route_rest = (
            kind == "route" and len(candidates) == 1 and "rest" in candidates[0]["skipReasons"]
        )
        if single_route_rest:
            # Dispatch checks rest before policy and exits 69 without a policy refusal.
            code = "rest"
            rest_info = candidates[0].get("rest")
            if isinstance(rest_info, Mapping):
                until = rest_info.get("until")
                rest_reason = rest_info.get("reason") or "rest"
                reason = (
                    f"resting until {until} ({rest_reason})"
                    if until
                    else f"resting ({rest_reason})"
                )
            else:
                reason = all_failure_reasons[0] if all_failure_reasons else "resting"
        elif all_policy_refusals:
            code, reason = all_policy_refusals[-1]
        elif candidates and all("rest" in cand["skipReasons"] for cand in candidates):
            code = "rest"
            reason = (
                all_failure_reasons[0]
                if len(candidates) == 1 and all_failure_reasons
                else "every candidate is resting"
            )
        elif len(candidates) == 1 and candidates[0]["skipReasons"]:
            code = candidates[0]["skipReasons"][0]
            reason = all_failure_reasons[0] if all_failure_reasons else code
        elif candidates and all("self-heal-needed" in cand["skipReasons"] for cand in candidates):
            code = "self-heal-needed"
            reason = "every candidate needs self-heal"
        else:
            code = "all-skipped" if kind == "group" else "unresolvable"
            reason = (
                all_failure_reasons[0]
                if len(candidates) == 1 and all_failure_reasons
                else "every candidate is resting or unavailable"
            )
        abstained = {"code": code, "reason": _redact_text(reason, redact_ctx)}

    verification, expected_output = _verification_and_expected(
        chosen_route=chosen_raw_route,
        requested_name=requested_name,
        kind=kind,
        chosen_harness=chosen["harness"] if chosen is not None else None,
        config=norm_config,
        registry=reg,
    )

    return {
        "schemaVersion": SCHEMA_VERSION,
        "requested": _redact_text(spec_or_group, redact_ctx),
        "kind": kind,
        "policy": policy_block,
        "candidates": candidates,
        "chosen": chosen,
        "abstained": abstained,
        "verification": verification,
        "expectedOutput": expected_output,
        "inputs": {
            "snapshotDigest": snap.digest,
            "generatedAt": _iso_utc(now_dt),
        },
    }


def explain_diff(before_trace: Mapping[str, Any], after_trace: Mapping[str, Any]) -> list[str]:
    """Summarize why routing selection or candidate eligibility changed between two traces."""
    diffs: list[str] = []

    before_chosen = before_trace.get("chosen")
    after_chosen = after_trace.get("chosen")
    if before_chosen != after_chosen:
        before_label = before_chosen["route"] if isinstance(before_chosen, Mapping) else "none"
        after_label = after_chosen["route"] if isinstance(after_chosen, Mapping) else "none"
        diffs.append(f"chosen route changed from {before_label} to {after_label}")

    before_by_key: dict[tuple[int, str], Mapping[str, Any]] = {}
    before_by_route: dict[str, Mapping[str, Any]] = {}
    for cand in before_trace.get("candidates", []):
        if isinstance(cand, Mapping):
            route = str(cand.get("route", ""))
            pos = int(cand.get("position", 0))
            before_by_key[(pos, route)] = cand
            before_by_route.setdefault(route, cand)

    for cand in after_trace.get("candidates", []):
        if not isinstance(cand, Mapping):
            continue
        route = str(cand.get("route", ""))
        pos = int(cand.get("position", 0))
        prev = before_by_key.get((pos, route)) or before_by_route.get(route)
        if prev is None:
            diffs.append(f"candidate {route} added")
            continue

        prev_reasons = list(prev.get("skipReasons") or [])
        curr_reasons = list(cand.get("skipReasons") or [])
        added_reasons = [r for r in curr_reasons if r not in prev_reasons]
        cleared_reasons = [r for r in prev_reasons if r not in curr_reasons]

        curr_rest = cand.get("rest")
        prev_rest = prev.get("rest")
        if "rest" in added_reasons or (
            "rest" in curr_reasons and curr_rest != prev_rest and isinstance(curr_rest, Mapping)
        ):
            until = (
                curr_rest.get("until", "unknown") if isinstance(curr_rest, Mapping) else "unknown"
            )
            reason = curr_rest.get("reason", "rest") if isinstance(curr_rest, Mapping) else "rest"
            diffs.append(f"candidate {route} now resting until {until} ({reason})")

        non_rest_added = [r for r in added_reasons if r != "rest"]
        if non_rest_added:
            diffs.append(f"candidate {route} now skipped: {', '.join(non_rest_added)}")

        if prev.get("eligible") is False and cand.get("eligible") is True:
            if "rest" in cleared_reasons and len(cleared_reasons) == 1:
                diffs.append(f"candidate {route} rest ended (now eligible)")
            elif cleared_reasons:
                diffs.append(
                    f"candidate {route} now eligible (cleared {', '.join(cleared_reasons)})"
                )

        prev_acct = prev.get("account")
        curr_acct = cand.get("account")
        prev_status = prev_acct.get("status") if isinstance(prev_acct, Mapping) else None
        curr_status = curr_acct.get("status") if isinstance(curr_acct, Mapping) else None
        if curr_status != prev_status and curr_status is not None:
            if curr_status == "limit":
                diffs.append(f"account for {route} at limit")
            else:
                diffs.append(
                    f"account for {route} status changed: {prev_status or 'unknown'} -> {curr_status}"
                )

    before_pol = before_trace.get("policy")
    after_pol = after_trace.get("policy")
    if isinstance(before_pol, Mapping) and isinstance(after_pol, Mapping):
        before_rem = before_pol.get("remaining") or {}
        after_rem = after_pol.get("remaining") or {}
        for key in sorted(set(before_rem) | set(after_rem)):
            if before_rem.get(key) != after_rem.get(key):
                diffs.append(
                    f"policy remaining {key}: {before_rem.get(key)} -> {after_rem.get(key)}"
                )

    before_abs = before_trace.get("abstained")
    after_abs = after_trace.get("abstained")
    if after_abs != before_abs and isinstance(after_abs, Mapping):
        diffs.append(f"abstained ({after_abs.get('code')}): {after_abs.get('reason')}")

    return diffs


def render_explain_text(trace: Mapping[str, Any]) -> str:
    """Render an ``explain`` trace as a compact human-readable table."""
    lines: list[str] = [
        f"requested: {trace['requested']} ({trace['kind']})",
    ]
    chosen = trace.get("chosen")
    abstained = trace.get("abstained")
    if isinstance(chosen, Mapping):
        lines.append(
            f"chosen: {chosen['route']} -> {chosen.get('harness') or '-'} {chosen.get('model') or '-'}"
        )
    elif isinstance(abstained, Mapping):
        lines.append(f"abstained: {abstained['code']} ({abstained['reason']})")

    pol = trace.get("policy")
    if isinstance(pol, Mapping):
        rem = pol.get("remaining") or {}
        rem_parts = [f"{k}={v}" for k, v in rem.items() if v is not None]
        lines.append(
            f"policy: {str(pol.get('digest', ''))[:12]}"
            + (f"  remaining: {', '.join(rem_parts)}" if rem_parts else "")
        )

    candidates = trace.get("candidates") or []
    if candidates:
        headers = (
            "pos",
            "route",
            "harness",
            "model",
            "local",
            "eligible",
            "skip",
            "rest",
            "account",
        )
        rows: list[tuple[str, ...]] = []
        for cand in candidates:
            local_val = cand.get("local")
            local_str = "yes" if local_val is True else ("no" if local_val is False else "unknown")
            rest_val = cand.get("rest")
            rest_str = (
                f"{rest_val.get('until')} ({rest_val.get('reason')})"
                if isinstance(rest_val, Mapping)
                else "-"
            )
            acct_val = cand.get("account")
            if isinstance(acct_val, Mapping):
                acct_str = f"{acct_val.get('status')} ({acct_val.get('freshness')})"
                if acct_val.get("windowPct") is not None:
                    acct_str += f" {acct_val['windowPct']}%"
                if acct_val.get("rank") is not None:
                    acct_str += f" #{acct_val['rank']}"
            else:
                acct_str = "-"
            rows.append(
                (
                    str(cand.get("position", "")),
                    str(cand.get("route") or "-"),
                    str(cand.get("harness") or "-"),
                    str(cand.get("model") or "-"),
                    local_str,
                    "yes" if cand.get("eligible") else "no",
                    ",".join(cand.get("skipReasons") or ()) or "-",
                    rest_str,
                    acct_str,
                )
            )
        widths = [max(len(headers[i]), *(len(row[i]) for row in rows)) for i in range(len(headers))]
        lines.append("  ".join(headers[i].ljust(widths[i]) for i in range(len(headers))).rstrip())
        for row in rows:
            lines.append("  ".join(row[i].ljust(widths[i]) for i in range(len(headers))).rstrip())
        for cand in candidates:
            for note in cand.get("notes") or ():
                lines.append(f"note: {cand.get('route')}: {note}")

    exp = trace.get("expectedOutput") or {}
    ver = trace.get("verification") or {}
    req_list = ", ".join(ver.get("required") or ()) or "none"
    lines.append(
        f"expectedOutput: {exp.get('type', '-')} (taskMode={exp.get('taskMode', '-')}, workspace={exp.get('workspace', '-')})"
    )
    lines.append(f"verification: {req_list} (source={ver.get('source', '-')})")
    inputs = trace.get("inputs") or {}
    lines.append(
        f"snapshot: {str(inputs.get('snapshotDigest', ''))[:12]} at {inputs.get('generatedAt', '-')}"
    )
    return "\n".join(lines) + "\n"
