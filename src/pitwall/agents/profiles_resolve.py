"""Resolve a profile spec (``name[@harness]``) into a runnable dispatch, including self-heal."""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import sys
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from pitwall.providers.model_studio import catalog as model_studio

from . import endpoints, replay, rests, timing
from .broker import (
    PITWALL_TOKEN_ENV,
    PitwallError,
    ServeRefused,
    fetch_capability,
    pitwall_api_token_requirement,
    record_sync,
    refreshed_entry,
    resolve_pitwall_api_token,
    serve_capability,
    wait_until_served,
)
from .dispatch import (  # shared sentinel writer; kept private to the package
    POLICY_ENV_VAR,
    POLICY_FILE_ENV_VAR,
    _emit_sentinel,
    dispatch_legacy,
)

if TYPE_CHECKING:
    from . import policy
    from .recommend import TaskClass
from .errors import EX_CONFIG, ProfileConfigError, UsageError
from .group_result import GroupResult, group_path
from .harnesses import get_adapter
from .profiles import (
    RESOLVE_SKEW_SECONDS,
    USAGE,
    EndpointReference,
    ProfilesError,
    _expiry_remedy,
    _known_registry_model,
    caller_sets_effort,
    effort_spec,
    entry_harness,
    expiry_state,
    find_vendor_harness,
    load_profiles,
    render_effort,
    resolved_endpoint,
    save_profiles,
    validate_effort,
)
from .registry import RegistryError, load_registry
from .run_store import (
    atomic_write_json,
    ensure_private_directory,
    state_root,
)

HARNESS_ID = re.compile(r"[a-z0-9-]+")
POLICY_SELF_HEAL_SPEND = "policy.self_heal_spend"
_SELF_HEAL_SPEND_REASON = "route self-heal spends per hour and cannot be bounded per task"
#: Observation mode (R22-B): set to ``1`` to record what the recommender would have chosen next
#: to what routing did. It is read here, where it gates the work, so a dispatch without the
#: mode never imports the recommender.
OBSERVE_ENV_VAR = "PITWALL_AGENTS_OBSERVE"
#: The task class an observation reads evidence for; an unset or unknown class is ``other``.
TASK_CLASS_ENV_VAR = "PITWALL_AGENTS_TASK_CLASS"


@dataclass(frozen=True, slots=True)
class ResolvedProfile:
    spec: str
    name: str
    harness: str
    model: str
    model_arg: str
    argv: tuple[str, ...]
    env_updates: Mapping[str, str]
    env_keys: tuple[str, ...]
    endpoint_host: str | None
    native_to: tuple[str, ...]
    sync_status: str
    notices: tuple[str, ...]
    entry: Mapping[str, Any]
    effort: str | None = None
    effort_source: str | None = None
    revived: bool = False

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "spec": self.spec,
            "name": self.name,
            "harness": self.harness,
            "model": self.model,
            "endpointHost": self.endpoint_host,
            "effort": self.effort,
            "effortSource": self.effort_source,
        }


def parse_spec(spec: str) -> tuple[str, str | None]:
    if not spec or spec.startswith("@"):
        raise UsageError(f"route-shim: invalid route spec {spec!r}; expected <name>[@<harness>]")
    name, separator, harness = spec.partition("@")
    if not separator:
        return name, None
    if not harness or "@" in harness or HARNESS_ID.fullmatch(harness) is None:
        raise UsageError(f"route-shim: invalid harness override in {spec!r}")
    return name, harness


def build_argv(
    harness: Mapping[str, Any],
    model_arg: str,
    prompt_source: str,
    entry_args: list[str],
    caller_args: tuple[str, ...] | list[str],
) -> list[str]:
    if harness["defaultModel"]["source"] == "positional":
        base = [model_arg, prompt_source]
    else:
        selectors = harness["modelSelectors"]
        base = [prompt_source] if not selectors else [prompt_source, selectors[0], model_arg]
    return [*base, *entry_args, *caller_args]


def _with_routing_defaults(argv: list[str], entry: Mapping[str, Any]) -> list[str]:
    result = list(argv)
    for key, flag in (("workspace", "--routing-workspace"), ("taskMode", "--routing-task-mode")):
        if key in entry and not any(
            argument == flag or argument.startswith(flag + "=") for argument in argv
        ):
            result.extend([flag, str(entry[key])])
    return result


def describe_profile(
    name: str,
    *,
    registry: Mapping[str, Any],
    routes: Mapping[str, Any],
    env: Mapping[str, str],
    home: Path,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Secret-free listing row; never raises for a single bad route."""
    entry = routes["models"][name]
    row_harness = entry_harness(entry, routes["defaults"], registry)
    current = now or datetime.now(UTC)
    state, remaining = expiry_state(entry, now=current)
    row: dict[str, Any] = {
        "name": name,
        "model": entry["model"],
        "harness": None,
        "seat": entry.get("seat"),
        "endpointHost": urlsplit(str(entry["endpoint"]["baseUrl"])).netloc
        if "endpoint" in entry
        else None,
        "syncStatus": "not-required",
        "status": "ok",
        "detail": "",
        "expiresAt": entry.get("expiresAt"),
        "expiresIn": remaining,
        "effort": entry.get("effort")
        or routes.get("harnesses", {}).get(row_harness, {}).get("effort"),
    }
    if state == "expired":
        row["status"] = "expired"
        row["detail"] = _expiry_remedy(name, entry)
    try:
        resolved = resolve_profile(
            name,
            registry=registry,
            routes=routes,
            env=env,
            home=home,
            prompt_source="<prompt>",
            caller_args=(),
            now=current,
        )
    except ProfileConfigError as exc:
        if state != "expired":
            text = str(exc)
            row["status"] = "needs-sync" if "profiles sync" in text else "needs-key"
            row["detail"] = text
        _, override = parse_spec(name)
        row["harness"] = override or effective_harness(entry, routes=routes, registry=registry)
        return row
    except UsageError as exc:
        row["status"], row["detail"] = "invalid", str(exc)
        return row
    row["harness"] = resolved.harness
    row["syncStatus"] = resolved.sync_status
    row["effort"] = resolved.effort
    return row


def effective_harness(
    entry: Mapping[str, Any], *, routes: Mapping[str, Any], registry: Mapping[str, Any]
) -> str:
    """The harness a route runs on: its own pin, else the endpoint or vendor default."""
    if "harness" in entry:
        return str(entry["harness"])
    if entry.get("endpoint"):
        return str(routes["defaults"]["endpointHarness"])
    return find_vendor_harness(registry, str(entry["model"])) or str(routes["defaults"]["harness"])


def resolve_profile(
    spec: str,
    *,
    registry: Mapping[str, Any],
    routes: Mapping[str, Any],
    env: Mapping[str, str],
    home: Path,
    prompt_source: str,
    caller_args: tuple[str, ...] | list[str],
    now: datetime | None = None,
) -> ResolvedProfile:
    name, override = parse_spec(spec)
    if name in (routes.get("groups") or {}):
        # Only route-shim and the queue run the member loop: managed dispatch and
        # workflows resolve one route and would silently drop the rest of the group.
        raise ProfileConfigError(
            f"{name} is a route group; only route-shim.sh and the queue run a group"
        )
    harnesses = registry["harnesses"]
    if override is not None and override not in harnesses:
        raise UsageError(f"route-shim: unknown harness {override!r}")
    entry: Mapping[str, Any] | None = routes["models"].get(name)
    if entry is None:
        known = _known_registry_model(registry, name)
        if known is not None:
            entry = {"model": known[1], "args": [], "env": {}}
        elif find_vendor_harness(registry, name) is not None:
            # An id a harness's routeFamilies patterns claim (e.g. an effort-suffixed Antigravity
            # slug or any qwen* id) passes through to that vendor harness.
            entry = {"model": name, "args": [], "env": {}}
        else:
            guess = override or routes["defaults"]["harness"]
            if "/" in name and harnesses[guess]["harnessKind"] == "model-agnostic":
                entry = {"model": name, "args": [], "env": {}}
            else:
                raise UsageError(
                    f"route-shim: unknown route {name!r}; add it with `pitwall agents profiles add` or use a registry model id"
                )
    current = now or datetime.now(UTC)
    state, remaining = expiry_state(entry, now=current)
    if state == "expired" and remaining is not None and remaining < -RESOLVE_SKEW_SECONDS:
        raise ProfileConfigError(
            f"route-shim: route {name!r} expired at {entry['expiresAt']}; {_expiry_remedy(name, entry)}"
        )
    model = str(entry["model"])
    vendor = find_vendor_harness(registry, model)
    endpoint = entry.get("endpoint")
    harness = (
        override
        if override is not None
        else effective_harness(entry, routes=routes, registry=registry)
    )
    harness_def = harnesses[harness]
    notices: list[str] = []
    if harness_def["harnessKind"] == "model-bound":
        if endpoint:
            raise UsageError(
                f"route-shim: harness {harness!r} is model-bound and cannot accept a custom endpoint"
            )
        if vendor is not None and vendor != harness:
            raise UsageError(f"route-shim: model {model!r} belongs to {vendor}, not {harness}")
        if vendor is None and not harness_def["allowUnknownModels"]:
            raise UsageError(f"route-shim: model {model!r} is not a known {harness} model")
    harness_defaults = routes.get("harnesses", {}).get(harness, {})
    effort_value: str | None = None
    effort_source: str | None = None
    try:
        if entry.get("effort"):
            effort_value = validate_effort(
                registry, harness, model, entry["effort"], f"models.{name}.effort"
            )
            effort_source = "route"
        elif harness_defaults.get("effort"):
            effort_value = validate_effort(
                registry, harness, model, harness_defaults["effort"], f"harnesses.{harness}.effort"
            )
            effort_source = "harness"
    except ProfilesError as exc:
        raise ProfileConfigError(f"route-shim: {exc}") from exc
    if caller_sets_effort(registry, harness, caller_args):
        kind, key, _values = effort_spec(registry, harness)
        for index, argument in enumerate(caller_args):
            if key and argument.startswith(f"{key}="):
                effort_value = argument.split("=", 1)[1]
            elif key and argument == key and index + 1 < len(caller_args):
                effort_value = caller_args[index + 1]
        effort_source = "caller"
        effort_args: list[str] = []
    else:
        effort_args = render_effort(registry, harness, effort_value) if effort_value else []
    env_updates: dict[str, str] = {}
    sync_status = "not-required"
    endpoint_host: str | None = None
    model_arg = model
    extra_argv: list[str] = []
    if endpoint:
        delivery = harness_def["endpointDelivery"]
        if delivery == "none":
            raise UsageError(f"route-shim: harness {harness!r} does not accept endpoints")
        adapter = get_adapter(harness)
        endpoint_host = urlsplit(str(endpoint["baseUrl"])).netloc or None
        key_env = endpoint.get("apiKeyEnv")
        key_value = ""
        if key_env:
            key_value, resolved_key_env = resolve_pitwall_api_token(env, str(key_env))
            if key_value and resolved_key_env != key_env:
                env_updates[str(key_env)] = key_value
        if delivery == "env":
            names = harness_def["endpointEnv"]
            env_updates[names["baseUrl"]] = str(endpoint["baseUrl"])
            env_updates[names["model"]] = model
            if key_env:
                if not key_value:
                    raise ProfileConfigError(
                        f"route-shim: route {name!r} needs "
                        f"{pitwall_api_token_requirement(str(key_env))} set in the environment"
                    )
                env_updates[names["apiKey"]] = key_value
        else:
            sync_status = adapter.endpoint_sync_status(name, entry, env, home)
            if sync_status != "synced":
                raise ProfileConfigError(
                    f"route-shim: route {name!r} is not materialized in {harness}'s config ({sync_status}); "
                    f"run: pitwall agents profiles sync --harness {harness}"
                )
            if harness_def["defaultModel"]["source"] == "positional":
                model_arg = f"{name}/{model}"
        extra_argv = adapter.endpoint_argv(name, entry)
        env_updates.update(adapter.endpoint_environment_extras(entry, env_updates))
    elif harness_def["harnessKind"] == "model-agnostic" and vendor != harness:
        notices.append(
            f"route-shim: {name!r} relies on {harness}'s own harness configuration for {model!r}"
        )
    limits = entry.get("limits", {})
    if harness == "qwen" and "output" in limits:
        env_updates["QWEN_CODE_MAX_OUTPUT_TOKENS"] = str(limits["output"])
    env_updates.update({str(key): str(value) for key, value in entry.get("env", {}).items()})
    entry_args = [
        *extra_argv,
        *harness_defaults.get("args", []),
        *effort_args,
        *entry.get("args", []),
    ]
    argv = _with_routing_defaults(
        build_argv(harness_def, model_arg, prompt_source, entry_args, caller_args), entry
    )
    return ResolvedProfile(
        spec=spec,
        name=name,
        harness=harness,
        model=model,
        model_arg=model_arg,
        argv=tuple(argv),
        env_updates=env_updates,
        env_keys=tuple(sorted(env_updates)),
        endpoint_host=endpoint_host,
        native_to=tuple(harness_def["nativeHosts"]),
        sync_status=sync_status,
        notices=tuple(notices),
        entry=entry,
        effort=effort_value,
        effort_source=effort_source,
    )


def _needs_self_heal(entry: Mapping[str, Any], *, now: datetime | None = None) -> bool:
    origin = entry.get("origin") or {}
    if origin.get("kind") != "pitwall":
        return False
    state, remaining = expiry_state(entry, now=now or datetime.now(UTC))
    expiry_trigger = state == "expired" or (
        state == "expiring" and remaining is not None and remaining <= RESOLVE_SKEW_SECONDS
    )
    return expiry_trigger or origin.get("state", "unknown") != "active"


@contextmanager
def _profile_lock(name: str, env: Mapping[str, str]) -> Iterator[None]:
    directory = state_root(env) / "locks"
    ensure_private_directory(directory)
    path = directory / f"route-{name}.lock"
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        os.fchmod(descriptor, 0o600)
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(descriptor, fcntl.LOCK_UN)
        os.close(descriptor)


def _unavailable_message(name: str, entry: Mapping[str, Any], refusal: str | None = None) -> str:
    message = f"route {name!r} has no reachable live Pitwall lease; {_expiry_remedy(name, entry)}"
    if refusal == "no_serve_history":
        message += "; serve the capability once with `pitwall serve` so Pitwall has a configuration to replay"
    if refusal is not None:
        message += f" (not revived: {refusal})"
    return message


def _extract_policy_flag(caller_args: tuple[str, ...] | list[str]) -> str | None:
    """Extract ``--routing-policy`` from caller arguments without mutating them."""
    policy_file: str | None = None
    index = 0
    while index < len(caller_args):
        argument = caller_args[index]
        if argument == "--routing-policy":
            if index + 1 >= len(caller_args):
                raise UsageError("route-shim: --routing-policy requires a value")
            value = caller_args[index + 1]
            if not value:
                raise UsageError("route-shim: --routing-policy expects FILE")
            policy_file = value
            index += 2
            continue
        if argument.startswith("--routing-policy="):
            value = argument.split("=", 1)[1]
            if not value:
                raise UsageError("route-shim: --routing-policy expects FILE")
            policy_file = value
            index += 1
            continue
        index += 1
    return policy_file


def _load_policy_from_scope(env: Mapping[str, str], key: str) -> tuple[policy.Policy, str | None]:
    """Load the normalized policy document stored for an inherited policy scope."""
    from . import policy

    probe = policy.PolicyScope(env, key)
    copy_path = probe.directory / f"{probe.key_hash}.policy.json"
    if copy_path.is_file():
        return policy.load_policy(copy_path), str(copy_path)
    if probe.path.is_file():
        try:
            raw_state = json.loads(probe.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise policy.PolicyError(f"cannot read policy scope state for {key!r}: {exc}") from exc
        if not isinstance(raw_state, Mapping) or "policy" not in raw_state:
            raise policy.PolicyError(f"inherited policy scope {key!r} has no policy")
        return policy.parse_policy(raw_state["policy"]), None
    raise policy.PolicyError(f"inherited policy scope {key!r} has no policy file")


def _resolve_policy_context(
    env: Mapping[str, str],
    caller_args: tuple[str, ...] | list[str],
    *,
    group_id: str | None = None,
    cli_policy_file: str | None = None,
    cli_policy_doc: policy.Policy | None = None,
) -> tuple[str | None, policy.Policy, str | None] | None:
    """Resolve ``(scope_key, policy, policy_file_path)`` if any policy applies, else ``None``."""
    if cli_policy_file is None and cli_policy_doc is None:
        cli_policy_file = _extract_policy_flag(caller_args)
    env_scope_key = env.get(POLICY_ENV_VAR) or None
    env_policy_file = env.get(POLICY_FILE_ENV_VAR) or None
    if (
        cli_policy_file is None
        and cli_policy_doc is None
        and env_scope_key is None
        and env_policy_file is None
    ):
        return None
    from . import policy

    if cli_policy_doc is None and cli_policy_file is not None:
        try:
            cli_policy_doc = policy.load_policy(cli_policy_file)
        except policy.PolicyError as exc:
            raise UsageError(f"route-shim: {exc}") from exc

    key: str | None = env_scope_key
    if key is None:
        workflow_id = env.get("PITWALL_AGENTS_WORKFLOW_ID") or None
        task_id = env.get("PITWALL_AGENTS_TASK_ID") or None
        queue_id = env.get("PITWALL_AGENTS_QUEUE_ID") or None
        queue_task_id = (
            (env.get("PITWALL_AGENTS_QUEUE_TASK_ID") or None) if queue_id is not None else None
        )
        dispatch_id = env.get("PITWALL_AGENTS_DISPATCH_ID") or None
        if any(
            value is not None for value in (workflow_id, task_id, queue_id, group_id, dispatch_id)
        ):
            key = policy.scope_key(
                workflow_id=workflow_id,
                task_id=task_id,
                queue_id=queue_id,
                queue_task_id=queue_task_id,
                group_id=group_id,
                dispatch_id=dispatch_id,
            )

    if cli_policy_doc is not None:
        assert cli_policy_file is not None
        return key, cli_policy_doc, str(Path(cli_policy_file).resolve())
    if env_policy_file is not None:
        return key, policy.load_policy(env_policy_file), env_policy_file
    assert key is not None
    loaded_policy, resolved_file = _load_policy_from_scope(env, key)
    return key, loaded_policy, resolved_file


def _evaluate_member_policy(
    env: Mapping[str, str],
    scope_key: str,
    loaded_policy: policy.Policy,
    resolved: ResolvedProfile,
) -> policy.Decision:
    """Evaluate a group member's route facts read-only against the task policy scope."""
    from . import policy

    facts = policy.route_facts(resolved, resolved.harness, resolved.model)
    return policy.evaluate_scope_readonly(env, scope_key, loaded_policy, facts)


def _redact_with_config(
    text: str,
    *,
    config: Mapping[str, Any],
    registry: Mapping[str, Any],
    env: Mapping[str, str],
) -> str:
    from . import route_explain

    norm_cfg = route_explain._normalize_config(config, registry)
    redact_ctx = route_explain._collect_redaction_context(norm_cfg, env)
    return str(route_explain._redact_text(text, redact_ctx))


def _check_self_heal_policy(
    name: str,
    entry: Mapping[str, Any],
    *,
    override: str | None,
    config: Mapping[str, Any],
    registry: Mapping[str, Any],
    env: Mapping[str, str],
    scope_key: str | None,
    active_policy: policy.Policy,
) -> None:
    if active_policy.spend_usd is not None:
        raise ProfileConfigError(
            f"policy refused ({POLICY_SELF_HEAL_SPEND}): {_SELF_HEAL_SPEND_REASON}"
        )
    from . import policy

    harness = (
        override
        if override is not None
        else effective_harness(entry, routes=config, registry=registry)
    )
    endpoint = resolved_endpoint(entry)
    endpoint_host = (
        urlsplit(str(endpoint["baseUrl"])).netloc or None
        if isinstance(endpoint, Mapping) and endpoint.get("baseUrl")
        else None
    )
    facts = policy.entry_route_facts(name, entry, harness=harness, endpoint_host=endpoint_host)
    try:
        decision = policy.evaluate_scope_readonly(env, scope_key, active_policy, facts)
    except policy.PolicyError as exc:
        redacted_exc = _redact_with_config(str(exc), config=config, registry=registry, env=env)
        raise ProfileConfigError(f"policy refused (policy.scope_error): {redacted_exc}") from exc
    if not decision.allowed:
        code = decision.code or "policy.refused"
        redacted_reason = _redact_with_config(
            decision.reason, config=config, registry=registry, env=env
        )
        raise ProfileConfigError(f"policy refused ({code}): {redacted_reason}")


def _self_heal(
    name: str,
    entry: Mapping[str, Any],
    config: dict[str, Any],
    registry: Mapping[str, Any],
    env: Mapping[str, str],
    home: Path,
    *,
    policy_doc: policy.Policy | None = None,
    scope_key: str | None = None,
    override: str | None = None,
) -> tuple[dict[str, Any], bool]:
    """Refresh and, when explicitly enabled, revive one Pitwall route."""
    del home  # reserved for harness-specific self-heal materialization
    if not _needs_self_heal(entry):
        return config, False
    active_policy = policy_doc
    active_scope_key = scope_key
    if active_policy is None and (env.get(POLICY_ENV_VAR) or env.get(POLICY_FILE_ENV_VAR)):
        from . import policy

        try:
            resolved_policy = _resolve_policy_context(env, ())
        except policy.PolicyError as exc:
            redacted_exc = _redact_with_config(str(exc), config=config, registry=registry, env=env)
            raise ProfileConfigError(
                f"policy refused (policy.scope_error): {redacted_exc}"
            ) from exc
        if resolved_policy is not None:
            active_scope_key, active_policy, _ = resolved_policy
    if active_policy is not None:
        _check_self_heal_policy(
            name,
            entry,
            override=override,
            config=config,
            registry=registry,
            env=env,
            scope_key=active_scope_key,
            active_policy=active_policy,
        )
    with _profile_lock(name, env):
        current_config = load_profiles(env, registry=registry)
        current_entry = current_config.get("models", {}).get(name)
        if not isinstance(current_entry, Mapping) or not _needs_self_heal(current_entry):
            return current_config, False
        origin = current_entry["origin"]
        capability = str(origin["capability"])
        pitwall_url = str(origin["url"])
        key_env = str((current_entry.get("endpoint") or {}).get("apiKeyEnv") or PITWALL_TOKEN_ENV)
        token, token_env = resolve_pitwall_api_token(env, key_env)
        if not token:
            raise ProfileConfigError(
                f"route {name!r} needs {pitwall_api_token_requirement(key_env)} set in the environment"
            )

        print(f"route-shim: self-heal {name}: refresh", file=sys.stderr)
        info = fetch_capability(pitwall_url, capability, token, token_env=token_env)
        refreshed = refreshed_entry(current_entry, info, pitwall_url)
        current_config["models"][name] = refreshed
        save_profiles(env, current_config, registry=registry)
        record_sync(env, name, "self-heal")

        live = bool(info.served_model_id and info.lease_id)
        if live and origin.get("state", "unknown") == "active":
            return current_config, False
        unleased = bool(
            refreshed.get("model")
            and not info.lease_id
            and not info.expires_at
            and refreshed["origin"].get("state") == "unknown"
        )
        if live or unleased:
            from .profiles_probe import probe_profile

            print(f"route-shim: self-heal {name}: probe", file=sys.stderr)
            if probe_profile(name, refreshed, env=env).status == "reachable":
                return current_config, False

        caps = current_entry.get("autoServe")
        if not isinstance(caps, Mapping):
            raise ProfileConfigError(_unavailable_message(name, refreshed))
        print(f"route-shim: self-heal {name}: serve", file=sys.stderr)
        try:
            serve_capability(
                pitwall_url,
                capability,
                token,
                caps=caps,
                token_env=token_env,
            )
        except ServeRefused as exc:
            raise ProfileConfigError(_unavailable_message(name, refreshed, exc.code)) from exc
        timeout_minutes = caps.get("readyTimeoutMinutes", 15)
        print(f"route-shim: self-heal {name}: wait-ready", file=sys.stderr)
        ready = wait_until_served(
            pitwall_url,
            capability,
            token,
            deadline_seconds=float(timeout_minutes) * 60,
            token_env=token_env,
        )
        revived_entry = refreshed_entry(refreshed, ready, pitwall_url)
        current_config["models"][name] = revived_entry
        save_profiles(env, current_config, registry=registry)
        record_sync(env, name, "self-heal")
        from .profiles_probe import probe_profile

        print(f"route-shim: self-heal {name}: probe", file=sys.stderr)
        result = probe_profile(name, revived_entry, env=env)
        if result.status != "reachable":
            raise ProfileConfigError(_unavailable_message(name, revived_entry))
        return current_config, True


def _model_studio_preflight(
    resolved: Any, env: Mapping[str, str]
) -> tuple[str, Mapping[str, Any]] | None:
    """Return (endpoint name, endpoint) for a Model Studio route after its gates, else None."""
    entry = getattr(resolved, "entry", None) or {}
    endpoint = resolved_endpoint(entry)
    if endpoint is None or endpoint.get("kind") != model_studio.KIND:
        return None
    raw = entry.get("endpoint")
    name = (
        str(raw) if isinstance(raw, EndpointReference) else str(getattr(resolved, "name", "route"))
    )
    plan = str(endpoint["plan"])
    if model_studio.is_token_plan(plan) and not model_studio.endpoint_automation_accepted(endpoint):
        raise ProfileConfigError(
            f"automation_not_accepted: endpoint {name!r} is a Token Plan endpoint and the Token Plan terms allow "
            f"interactive use only; to accept that risk for headless dispatch run "
            f"`pitwall agents profiles add-model-studio-endpoint {name} ... --accept-token-plan-automation` "
            f"(or set {model_studio.AUTOMATION_ENV}=accept when creating it)"
        )
    key = env.get(str(endpoint["apiKeyEnv"]), "")
    if not key:
        raise ProfileConfigError(
            f"missing_key: export {endpoint['apiKeyEnv']} for endpoint {name!r}"
        )
    try:
        model_studio.check_key(plan, key)
    except model_studio.ModelStudioConfigError as exc:
        raise ProfileConfigError(
            f"{exc} (endpoint {name!r}, key from {endpoint['apiKeyEnv']})"
        ) from exc
    return name, endpoint


def dispatch_profile(
    argv: list[str],
    *,
    environ: Mapping[str, str] | None = None,
    clock: timing.PhaseClock | None = None,
) -> int:
    """Resolve a route spec and hand off to the harness dispatch path. Returns the exit code."""
    env = dict(os.environ if environ is None else environ)
    entry_clock = timing.adopt_entry_clock(clock)
    model_studio_target: tuple[str, Mapping[str, Any]] | None = None
    try:
        if len(argv) < 2:
            raise UsageError(USAGE)
        spec, prompt_source, caller = argv[0], argv[1], tuple(argv[2:])
        registry = load_registry()
        config = load_profiles(env, registry=registry)
        name, override = parse_spec(spec)
        home = Path(env.get("HOME", "~")).expanduser()
        if name in (config.get("groups") or {}):
            return _dispatch_group(
                name,
                config["groups"][name]["members"],
                registry=registry,
                config=config,
                env=env,
                home=home,
                prompt_source=prompt_source,
                caller_args=caller,
                clock=entry_clock,
            )
        # Self-heal, route resolution, and the slot wait in _dispatch_resolved
        # are resolution. cliStartup stays the stamp adopt_entry_clock already took.
        entry_clock.begin("resolution")
        model_entry = config["models"].get(name)
        revived = False
        if isinstance(model_entry, Mapping) and _needs_self_heal(model_entry):
            if override is not None and override not in registry["harnesses"]:
                raise UsageError(f"route-shim: unknown harness {override!r}")
            cli_policy_file = _extract_policy_flag(caller)
            policy_ctx: tuple[str | None, policy.Policy, str | None] | None = None
            if (
                cli_policy_file is not None
                or env.get(POLICY_ENV_VAR)
                or env.get(POLICY_FILE_ENV_VAR)
            ):
                from . import policy

                try:
                    policy_ctx = _resolve_policy_context(
                        env, caller, cli_policy_file=cli_policy_file
                    )
                except policy.PolicyError as exc:
                    redacted_exc = _redact_with_config(
                        str(exc), config=config, registry=registry, env=env
                    )
                    raise ProfileConfigError(
                        f"policy refused (policy.scope_error): {redacted_exc}"
                    ) from exc
            config, revived = _self_heal(
                name,
                model_entry,
                config,
                registry,
                env,
                home,
                policy_doc=policy_ctx[1] if policy_ctx is not None else None,
                scope_key=policy_ctx[0] if policy_ctx is not None else None,
                override=override,
            )
        resolved = resolve_profile(
            spec,
            registry=registry,
            routes=config,
            env=env,
            home=home,
            prompt_source=prompt_source,
            caller_args=caller,
        )
        expected_harness = env.pop("PITWALL_AGENTS_MANAGED_EXPECTED_HARNESS", None)
        if expected_harness is not None and resolved.harness != expected_harness:
            raise ProfileConfigError(
                f"managed route changed harness after preflight: expected {expected_harness!r}, "
                f"resolved {resolved.harness!r}"
            )
        if revived:
            resolved = replace(resolved, revived=True)
        model_studio_target = _model_studio_preflight(resolved, env)
    except UsageError as exc:
        entry_clock.end_if_active("resolution")
        print(str(exc), file=sys.stderr)
        _emit_sentinel(64, leading_newline=False)
        return 64
    except (PitwallError, ProfileConfigError, ProfilesError, RegistryError) as exc:
        entry_clock.end_if_active("resolution")
        print(
            f"route-shim: {exc}" if not str(exc).startswith("route-shim:") else str(exc),
            file=sys.stderr,
        )
        _emit_sentinel(EX_CONFIG, leading_newline=False)
        return EX_CONFIG
    endpoint = f" (endpoint {resolved.endpoint_host})" if resolved.endpoint_host else ""
    print(
        f"route-shim: {resolved.name} -> {resolved.harness} {resolved.model}{endpoint}",
        file=sys.stderr,
    )
    for notice in resolved.notices:
        print(notice, file=sys.stderr)
    child_env = dict(env)
    child_env.update(resolved.env_updates)
    return _dispatch_resolved(resolved, model_studio_target, env, child_env, clock=entry_clock)


def _close_resolution(clock: timing.PhaseClock | None) -> None:
    """End resolution before dispatch_legacy begins that phase on the same clock."""
    if clock is not None:
        clock.end_if_active("resolution")


def _dispatch_resolved(
    resolved: ResolvedProfile,
    model_studio_target: tuple[str, Mapping[str, Any]] | None,
    env: Mapping[str, str],
    child_env: dict[str, str],
    *,
    clock: timing.PhaseClock | None = None,
) -> int:
    """Hand one resolved route to its harness and return the attempt's exit code.

    The caller has already printed the header and built the child environment,
    so this is the single-route and group-member share of ``dispatch_profile``.
    Slot wait stays inside the caller's open resolution phase.
    """
    if model_studio_target is None:
        _close_resolution(clock)
        return dispatch_legacy(
            resolved.harness,
            list(resolved.argv),
            environ=child_env,
            route=resolved,
            clock=clock,
        )
    endpoint_name, ms_endpoint = model_studio_target
    child_env.setdefault("PITWALL_AGENTS_DISPATCH_ID", str(uuid.uuid4()))
    capacity = int(ms_endpoint.get("concurrency") or 1_000_000)
    try:
        wait_seconds = float(env.get("PITWALL_AGENTS_TIMEOUT_SECS", "1140"))
    except ValueError:
        wait_seconds = 1140.0
    try:
        with endpoints.acquire_slot(env, endpoint_name, capacity, wait_seconds=wait_seconds):
            _close_resolution(clock)
            code = dispatch_legacy(
                resolved.harness,
                list(resolved.argv),
                environ=child_env,
                route=resolved,
                clock=clock,
            )
    except endpoints.EndpointBusy as exc:
        _close_resolution(clock)
        print(f"route-shim: {exc}", file=sys.stderr)
        _emit_sentinel(endpoints.EX_TEMPFAIL, leading_newline=False)
        return endpoints.EX_TEMPFAIL
    return code


def _attempt_result(env: Mapping[str, str], dispatch_id: str) -> dict[str, Any] | None:
    """The attempt's ``result.json``, or None when the attempt left none to read."""
    try:
        path = state_root(env) / "runs" / dispatch_id / "result.json"
        value = json.loads(path.read_text(encoding="utf-8"))
    except OSError, ValueError:
        return None
    return value if isinstance(value, dict) else None


def group_member_context(
    resolved: ResolvedProfile, env: Mapping[str, str], home: Path
) -> tuple[dict[str, str], str]:
    """Compute rest identity with the same login directory used by the dispatch."""
    child_env = {**env, **resolved.env_updates}
    subject = rests.subject_for(
        harness=resolved.harness,
        model=resolved.model,
        endpoint=rests.endpoint_name(resolved),
        env=child_env,
        home=Path(child_env["HOME"]).expanduser() if "HOME" in child_env else home,
    )
    return child_env, subject


def group_decision_path(env: Mapping[str, str], group_id: str) -> Path:
    return state_root(env) / "groups" / f"{uuid.UUID(group_id)}.decision.json"


def read_group_decision(root: Path, group_id: str) -> dict[str, Any] | None:
    """Read a group-level decision trace from ``<state_root>/groups/<groupId>.decision.json``."""
    try:
        canonical = str(uuid.UUID(group_id))
    except ValueError, TypeError, AttributeError:
        return None
    path = root / "groups" / f"{canonical}.decision.json"
    try:
        if path.is_symlink() or not path.is_file():
            return None
        doc = json.loads(path.read_text(encoding="utf-8"))
    except OSError, ValueError:
        return None
    if not isinstance(doc, dict) or doc.get("schemaVersion") != 1:
        return None
    if doc.get("groupId") != canonical:
        return None
    return doc


# --- Observation mode (R22-B) ----------------------------------------------------------------


def observation_task_class(env: Mapping[str, str], *, argument: str | None = None) -> TaskClass:
    """The task class an observation reads evidence for; the command line wins over the environment."""

    from . import recommend

    return recommend.task_class_from(env.get(TASK_CLASS_ENV_VAR), argument=argument)


def explain_observation(
    spec_or_group: str,
    *,
    env: Mapping[str, str],
    config: Mapping[str, Any],
    trace: Mapping[str, Any],
    task_class_argument: str | None = None,
) -> dict[str, Any]:
    """The observation record that follows an ``explain`` trace of *spec_or_group*.

    A group is observed over its members and one route, or a model that is not a route, over
    itself, as a dispatch of it is. The task class is ``task_class_argument``, else
    ``PITWALL_AGENTS_TASK_CLASS``, else ``other``. The recommender is imported here, so an
    ``explain`` without ``--observe`` never loads it.
    """

    from . import recommend

    try:
        name, _override = parse_spec(spec_or_group)
    except UsageError:
        name = None
    groups = config.get("groups") or {}
    specs: list[str] = (
        [str(member) for member in groups[name]["members"]] if name in groups else [spec_or_group]
    )
    candidates = [item for item in trace.get("candidates") or () if isinstance(item, Mapping)]
    first = next(
        (index for index, item in enumerate(candidates) if item.get("eligible") is True), None
    )
    chosen = (
        specs[first]
        if trace.get("chosen") is not None and first is not None and first < len(specs)
        else None
    )
    return recommend.observe_trace(
        env,
        trace=trace,
        specs=specs,
        chosen=chosen,
        task_class=observation_task_class(env, argument=task_class_argument),
    )


def render_observation_text(observation: Mapping[str, Any]) -> str:
    """Render an observation record as the section that follows an ``explain`` trace."""

    def number(value: Any) -> str:
        if value is None:
            return "-"
        if isinstance(value, int) and not isinstance(value, bool):
            return str(value)
        return f"{value:.6f}".rstrip("0").rstrip(".") or "0"

    lines = [
        f"observation: hypothetical, routing is unchanged (mode={observation['mode']}, "
        f"taskClass={observation['taskClass']}, source={observation['taskClassSource']})"
    ]
    lines.append(
        f"  proposed: {', '.join(observation['proposedOrder']) or '-'} "
        f"({'abstained: ' if observation['abstained'] else ''}{', '.join(observation['reasons'])})"
    )
    lines.append(
        f"  chosen: {observation['chosen'] or '-'}; "
        f"wouldDiffer: {'yes' if observation['wouldDiffer'] else 'no'}"
    )
    availability = observation["availability"]
    # The availability follows the configured order, so the rendering depends on the record
    # and not on the order its mapping happens to hold.
    configured = [str(route) for route in observation["configuredOrder"]]
    routes = [*configured, *[route for route in availability if route not in configured]]
    lines.append(
        "  availability: "
        + (
            "; ".join(f"{route}: {', '.join(availability[route]) or '-'}" for route in routes)
            or "-"
        )
    )
    headers = ("route", "n", "accepted", "cost/accepted usd", "median ms")
    rows = [
        (
            str(item["route"]),
            str(item["n"]),
            str(item["accepted"]),
            number(item["costPerAcceptedUsd"]),
            number(item["medianElapsedMs"]),
        )
        for item in observation["candidates"]
    ]
    if rows:
        widths = [
            max(len(headers[index]), *(len(row[index]) for row in rows))
            for index in range(len(headers))
        ]
        lines.append(
            "  " + "  ".join(headers[i].ljust(widths[i]) for i in range(len(headers))).rstrip()
        )
        for row in rows:
            lines.append(
                "  " + "  ".join(row[i].ljust(widths[i]) for i in range(len(headers))).rstrip()
            )
    return "\n".join(lines) + "\n"


def _adaptive_error(members: Sequence[str]) -> dict[str, Any]:
    """The record a failed adaptation leaves: configured order, reason ``error``."""

    configured = [str(member) for member in members]
    return {
        "applied": False,
        "reason": "error",
        "decisionId": None,
        "policyRevision": None,
        "cohortPercent": None,
        "configuredOrder": configured,
        "appliedOrder": list(configured),
        "recommenderReasons": [],
    }


def _placeholder_members(members: Sequence[str]) -> list[str]:
    """Names that carry nothing from the member specs. Used when redaction itself fails."""

    return [f"member-{index}" for index in range(1, len(members) + 1)]


def _redacted_error_or_placeholders(
    members: Sequence[str],
    trace: Mapping[str, Any] | None,
    redact: Callable[[str], str],
) -> dict[str, Any]:
    """An ``error`` record. Raw member specs are never copied if redaction fails."""

    try:
        return _redact_adaptive_record(_adaptive_error(members), members, trace, redact)
    except Exception:  # reason: redaction failing must not copy raw member specs
        return _adaptive_error(_placeholder_members(members))


def _adaptive_decision_or_fallback(
    group_name: str,
    members: Sequence[str],
    *,
    group_id: str,
    config: Mapping[str, Any],
    env: Mapping[str, str],
    trace: Mapping[str, Any] | None,
    redact: Callable[[str], str],
) -> dict[str, Any]:
    """The adaptive decision, or an error record when it cannot be built."""

    try:
        return _adaptive_members(
            group_name,
            members,
            group_id=group_id,
            config=config,
            env=env,
            trace=trace,
            redact=redact,
        )[0]
    except Exception:  # reason: a group decision still records that adaptation failed
        return _redacted_error_or_placeholders(members, trace, redact)


def _mark_not_dispatched(record: Mapping[str, Any]) -> dict[str, Any]:
    """No member was attempted: keep the decision, and do not claim an order was applied."""

    stamped = dict(record)
    configured = [str(item) for item in stamped.get("configuredOrder") or []]
    stamped["configuredOrder"] = configured
    stamped["applied"] = False
    stamped["reason"] = "not-dispatched"
    stamped["appliedOrder"] = list(configured)
    return stamped


def _group_adaptive(config: Mapping[str, Any], name: str) -> Mapping[str, Any] | None:
    groups = config.get("groups")
    if not isinstance(groups, Mapping):
        return None
    block = groups.get(name)
    if not isinstance(block, Mapping):
        return None
    table = block.get("adaptive")
    return table if isinstance(table, Mapping) else None


def _adaptive_names(
    members: Sequence[str],
    trace: Mapping[str, Any] | None,
    redact: Callable[[str], str],
) -> dict[str, str]:
    """Route names as the decision file shows them: the trace's, else redacted specs."""

    names = {member: redact(member) for member in members}
    raw = trace.get("candidates") if isinstance(trace, Mapping) else None
    if not isinstance(raw, list) or len(raw) != len(members):
        return names
    for member, candidate in zip(members, raw, strict=True):
        if isinstance(candidate, Mapping):
            route = candidate.get("route")
            if isinstance(route, str) and route:
                names[member] = route
    return names


def _redact_adaptive_record(
    record: Mapping[str, Any],
    members: Sequence[str],
    trace: Mapping[str, Any] | None,
    redact: Callable[[str], str],
) -> dict[str, Any]:
    names = _adaptive_names(members, trace, redact)
    redacted = dict(record)
    redacted["configuredOrder"] = [
        names.get(str(item), redact(str(item))) for item in record["configuredOrder"]
    ]
    redacted["appliedOrder"] = [
        names.get(str(item), redact(str(item))) for item in record["appliedOrder"]
    ]
    return redacted


def _adaptive_members(
    group_name: str,
    members: Sequence[str],
    *,
    group_id: str,
    config: Mapping[str, Any],
    env: Mapping[str, str],
    trace: Mapping[str, Any] | None,
    redact: Callable[[str], str],
    task_class_argument: str | None = None,
) -> tuple[dict[str, Any], list[str]]:
    """The redacted adaptive record and the raw order the member loop walks.

    A group with no adaptive table is decided without loading the recommender.
    A trace that does not line up with the members raises, and the caller keeps
    configured order.
    """

    from . import adaptive as adaptive_order

    configured = [str(member) for member in members]
    table = _group_adaptive(config, group_name)
    if table is None:
        record = adaptive_order.decide_order(
            group=group_name,
            group_id=group_id,
            members=configured,
            eligible=[],
            adaptive_config=None,
            task_class=None,
            env=env,
            identities={},
        )
        return _redact_adaptive_record(record, configured, trace, redact), list(configured)

    raw = trace.get("candidates") if isinstance(trace, Mapping) else None
    if not isinstance(raw, list) or len(raw) != len(configured):
        raise ValueError("adaptive trace does not match the group members")
    candidates = [item for item in raw if isinstance(item, Mapping)]
    if len(candidates) != len(configured):
        raise ValueError("adaptive trace does not match the group members")
    eligible: list[str] = []
    identities: dict[str, tuple[str | None, str | None]] = {}
    for member, candidate in zip(configured, candidates, strict=True):
        harness = candidate.get("harness")
        model = candidate.get("model")
        identities[member] = (
            harness if isinstance(harness, str) and harness else None,
            model if isinstance(model, str) and model else None,
        )
        if candidate.get("eligible") is True:
            eligible.append(member)
    record = adaptive_order.decide_order(
        group=group_name,
        group_id=group_id,
        members=configured,
        eligible=eligible,
        adaptive_config=table,
        task_class=observation_task_class(env, argument=task_class_argument),
        env=env,
        identities=identities,
    )
    order = [str(item) for item in record["appliedOrder"]]
    if len(order) != len(configured) or set(order) != set(configured):
        raise ValueError("adaptive order is not a permutation of the members")
    return _redact_adaptive_record(record, configured, trace, redact), order


def explain_adaptive(
    spec_or_group: str,
    *,
    env: Mapping[str, str],
    config: Mapping[str, Any],
    trace: Mapping[str, Any],
    task_class_argument: str | None = None,
    group_id: str | None = None,
) -> dict[str, Any]:
    """The adaptive decision that follows an ``explain`` trace. Writes no file.

    A live dispatch hashes its group id, which is the dispatch UUID. Explain has
    no dispatch, so it uses ``group_id`` when the caller passes one and otherwise
    the group name. The same id is the same cohort decision.
    """

    from . import route_explain

    try:
        name, _override = parse_spec(spec_or_group)
    except UsageError:
        name = spec_or_group
    groups = config.get("groups") if isinstance(config, Mapping) else None
    block = groups.get(name) if isinstance(groups, Mapping) else None
    if isinstance(block, Mapping) and isinstance(block.get("members"), list):
        members = [str(member) for member in block["members"]]
    else:
        members = [spec_or_group]
    dispatch_id = group_id if isinstance(group_id, str) and group_id else str(name)
    captured: Any = None
    try:
        registry = load_registry()
        captured = route_explain._collect_redaction_context(
            route_explain._normalize_config(config, registry), env
        )
    except Exception:  # reason: explain still returns a record when redaction context fails
        captured = None

    def redact(route: str) -> str:
        if captured is None:
            return route
        return str(route_explain._redact_route_name(route, captured))

    try:
        record, _order = _adaptive_members(
            str(name),
            members,
            group_id=dispatch_id,
            config=config,
            env=env,
            trace=trace,
            redact=redact,
            task_class_argument=task_class_argument,
        )
    except Exception:  # reason: explain reports the error record and writes nothing
        return _redact_adaptive_record(_adaptive_error(members), members, trace, redact)
    return record


def render_adaptive_text(record: Mapping[str, Any]) -> str:
    """Render an adaptive record as the section that follows an ``explain`` trace."""

    cohort = record.get("cohortPercent")
    reasons = record.get("recommenderReasons") or []
    configured = [str(item) for item in record.get("configuredOrder") or []]
    applied = [str(item) for item in record.get("appliedOrder") or []]
    lines = [
        f"adaptive: applied={'yes' if record.get('applied') else 'no'} "
        f"reason={record.get('reason')} cohortPercent={'-' if cohort is None else cohort}",
        f"  configured: {', '.join(configured) or '-'}",
        f"  applied: {', '.join(applied) or '-'}",
        f"  decisionId={record.get('decisionId') or '-'} "
        f"policyRevision={record.get('policyRevision') or '-'}",
        f"  recommender: {', '.join(str(item) for item in reasons) or '-'}",
    ]
    return "\n".join(lines) + "\n"


def _dispatch_group(
    name: str,
    members: list[str],
    *,
    registry: Mapping[str, Any],
    config: Mapping[str, Any],
    env: Mapping[str, str],
    home: Path,
    prompt_source: str,
    caller_args: tuple[str, ...] | list[str],
    clock: timing.PhaseClock | None = None,
) -> int:
    """Run a route group: the first member that can take the task, in listed order.

    A member whose subject is resting or that no longer resolves is skipped. An
    attempt hands over only when its failure is failoverSafe: a second model must
    not start from a half-edited worktree it did not write.
    """
    active = clock if clock is not None else timing.adopt_entry_clock(None)
    cli_policy_file = _extract_policy_flag(caller_args)
    cli_policy_doc: policy.Policy | None = None
    if cli_policy_file is not None:
        from . import policy

        try:
            cli_policy_doc = policy.load_policy(cli_policy_file)
        except policy.PolicyError as exc:
            raise UsageError(f"route-shim: {exc}") from exc

    try:
        path = group_path(env, env.get("PITWALL_AGENTS_DISPATCH_ID") or str(uuid.uuid4()))
        summary = GroupResult(path, name)
    except OSError, ValueError:
        print("route-shim: cannot reserve group result", file=sys.stderr)
        _emit_sentinel(74, leading_newline=False)
        return 74

    group_members: list[dict[str, Any]] = []
    chosen_member: dict[str, Any] | None = None
    group_abstained: dict[str, Any] | None = None
    gate_now = datetime.now(UTC)
    initial_trace: dict[str, Any] | None = None
    initial_snap: Any = None
    initial_scope_state: dict[str, Any] | None = None
    redact_ctx: Any = None
    # ``members`` stays the configured list the observation pairs with the trace.
    # ``ordered`` is the list the loop walks. A failure leaves it configured.
    ordered: list[str] = list(members)
    adaptive_record: dict[str, Any] | None = None

    def _redaction_context() -> Any:
        nonlocal redact_ctx
        from . import route_explain

        if redact_ctx is None:
            norm_cfg = route_explain._normalize_config(config, registry)
            redact_ctx = route_explain._collect_redaction_context(norm_cfg, env)
        return redact_ctx

    def _redact(text: str) -> str:
        from . import route_explain

        return str(route_explain._redact_text(text, _redaction_context()))

    def _redact_route(route: str) -> str:
        from . import route_explain

        return route_explain._redact_route_name(route, _redaction_context())

    def _capture_group_snapshot(
        active_policy: policy.Policy | None, scope_state: dict[str, Any] | None
    ) -> None:
        nonlocal initial_trace, initial_snap, initial_scope_state, redact_ctx
        with contextlib.suppress(Exception):
            from . import route_explain

            norm_cfg = route_explain._normalize_config(config, registry)
            redact_ctx = route_explain._collect_redaction_context(norm_cfg, env)
            initial_snap = route_explain.availability_snapshot(
                env, config, now=gate_now, registry=registry, home=home
            )
            initial_scope_state = (
                route_explain._redact_scope_state(scope_state, redact_ctx)
                if isinstance(scope_state, Mapping)
                else None
            )
            initial_trace = route_explain.explain(
                name,
                env=env,
                config=config,
                now=gate_now,
                policy=active_policy,
                scope_state=scope_state,
                availability=initial_snap,
                registry=registry,
                home=home,
            )

    def _parse_attempt(raw: str | None) -> int:
        if raw:
            with contextlib.suppress(ValueError):
                parsed = int(raw)
                if parsed >= 1:
                    return parsed
        return 1

    def finish(code: int, reason: str) -> int:
        active.end_if_active("resolution")
        with contextlib.suppress(Exception):
            group_doc: dict[str, Any] = {
                "schemaVersion": 1,
                "groupId": path.stem,
                "group": name,
                "workflowId": env.get("PITWALL_AGENTS_WORKFLOW_ID") or None,
                "taskId": env.get("PITWALL_AGENTS_TASK_ID") or None,
                "queueTaskId": env.get("PITWALL_AGENTS_QUEUE_TASK_ID") or None,
                "attempt": _parse_attempt(env.get("PITWALL_AGENTS_ATTEMPT")),
                "members": group_members,
                "chosen": chosen_member,
                "abstained": group_abstained,
                "trace": initial_trace,
                "snapshotDigest": initial_snap.digest if initial_snap is not None else None,
            }
            if initial_snap is not None:
                snap_doc = initial_snap.to_dict()
                self_heal = snap_doc.get("selfHeal")
                if isinstance(self_heal, Mapping):
                    snap_doc["selfHeal"] = {
                        _redact_route(str(route_name)): needed
                        for route_name, needed in self_heal.items()
                    }
                group_doc["snapshot"] = snap_doc
            if initial_scope_state is not None:
                group_doc["scopeState"] = initial_scope_state
            if adaptive_record is None:
                # The member loop never started. Do not record an order as applied.
                group_doc["adaptive"] = _mark_not_dispatched(
                    _adaptive_decision_or_fallback(
                        name,
                        members,
                        group_id=path.stem,
                        config=config,
                        env=env,
                        trace=initial_trace,
                        redact=_redact_route,
                    )
                )
            else:
                group_doc["adaptive"] = adaptive_record
            if initial_trace is not None and env.get(OBSERVE_ENV_VAR) == "1":
                # Observation mode records what the recommender would choose next to the
                # member that ran; it never changes routing. The recommender is imported here,
                # and only here, and its own suppress keeps a failure from taking the decision
                # record down with it.
                with contextlib.suppress(Exception):
                    from . import recommend

                    group_doc["observation"] = recommend.observe_trace(
                        env,
                        trace=initial_trace,
                        specs=members,
                        chosen=(
                            None
                            if chosen_member is None
                            else ordered[int(chosen_member["position"]) - 1]
                        ),
                        task_class=observation_task_class(env),
                    )
            atomic_write_json(group_decision_path(env, path.stem), group_doc)
        try:
            final = summary.finish(code, reason)
        except OSError:
            print("route-shim: cannot save group result", file=sys.stderr)
            final = 74
        else:
            print(f"route-shim: group result {path}", file=sys.stderr)
        if final != code:
            _emit_sentinel(final, leading_newline=True)
        return final

    if prompt_source == "-":
        group_abstained = {
            "code": "stdin-not-replayable",
            "reason": "stdin prompts cannot be replayed",
        }
        print(
            f"route-shim: group {name}: stdin prompts cannot be replayed; pass a prompt file",
            file=sys.stderr,
        )
        _emit_sentinel(64, leading_newline=False)
        return finish(64, "stdin-not-replayable")
    policy_scope_key: str | None = None
    loaded_policy: policy.Policy | None = None
    policy_file_for_child: str | None = None
    if (
        cli_policy_file is not None
        or cli_policy_doc is not None
        or env.get(POLICY_ENV_VAR)
        or env.get(POLICY_FILE_ENV_VAR)
    ):
        from . import policy

        try:
            resolved_policy = _resolve_policy_context(
                env,
                caller_args,
                group_id=path.stem,
                cli_policy_file=cli_policy_file,
                cli_policy_doc=cli_policy_doc,
            )
            scope_state_for_trace: dict[str, Any] | None = None
            if resolved_policy is not None:
                policy_scope_key, loaded_policy, policy_file_for_child = resolved_policy
                scope_state_for_trace = {"createdAt": None, "reservations": []}
                if policy_scope_key is not None:
                    existing_scope = policy.PolicyScope(env, policy_scope_key)
                    if existing_scope.path.exists():
                        existing_scope.open(loaded_policy)
                        snap_state = existing_scope.snapshot()
                        scope_state_for_trace = {
                            "createdAt": snap_state.get("createdAt"),
                            "reservations": list(snap_state.get("reservations", [])),
                        }
            _capture_group_snapshot(loaded_policy, scope_state_for_trace)
        except policy.PolicyError as exc:
            _capture_group_snapshot(None, None)
            redacted_exc = _redact(str(exc))
            group_abstained = {"code": "policy.scope_error", "reason": redacted_exc}
            print(
                f"route-shim: policy refused (policy.scope_error): {redacted_exc}", file=sys.stderr
            )
            _emit_sentinel(EX_CONFIG, leading_newline=False)
            return finish(EX_CONFIG, "policy-refused")
    else:
        _capture_group_snapshot(None, None)
    try:
        adaptive_record, ordered = _adaptive_members(
            name,
            members,
            group_id=path.stem,
            config=config,
            env=env,
            trace=initial_trace,
            redact=_redact_route,
        )
    except Exception:  # reason: adaptation must leave configured order when it fails
        ordered = list(members)
        adaptive_record = _redacted_error_or_placeholders(members, initial_trace, _redact_route)
    skipped: list[dict[str, Any]] = []
    attempts: list[dict[str, Any]] = []
    policy_refusals: list[tuple[str, str]] = []
    code = rests.REST_EXIT
    active.begin("resolution")
    clock_used = False
    for position, member in enumerate(ordered, 1):
        if clock_used:
            # The previous member already wrote its timing record. This attempt
            # gets a new entry and a rusage baseline taken after that member.
            active.end_if_active("resolution")
            active = active.spawn_attempt()
            active.begin("resolution")
            clock_used = False
        try:
            resolved = resolve_profile(
                member,
                registry=registry,
                routes=config,
                env=env,
                home=home,
                prompt_source=prompt_source,
                caller_args=caller_args,
            )
            model_studio_target = _model_studio_preflight(resolved, env)
        except (UsageError, PitwallError, ProfileConfigError, ProfilesError, RegistryError) as exc:
            skipped.append({"route": member, "reason": "unavailable", "kind": None, "until": None})
            summary.skipped.append({"position": position, **skipped[-1]})
            group_members.append(
                {
                    "position": position,
                    "route": _redact_route(member),
                    "harness": None,
                    "model": None,
                    "eligible": False,
                    "skipReasons": ["unavailable"],
                    "rest": None,
                    "policyRefusal": None,
                    "dispatchId": None,
                    "outcome": "skipped",
                }
            )
            print(f"route-shim: group {name}: skip {member} (unavailable: {exc})", file=sys.stderr)
            continue
        if policy_scope_key is not None and loaded_policy is not None:
            from . import policy

            try:
                decision = _evaluate_member_policy(env, policy_scope_key, loaded_policy, resolved)
            except policy.PolicyError as exc:
                redacted_exc = _redact(str(exc))
                group_abstained = {"code": "policy.scope_error", "reason": redacted_exc}
                print(
                    f"route-shim: policy refused (policy.scope_error): {redacted_exc}",
                    file=sys.stderr,
                )
                _emit_sentinel(EX_CONFIG, leading_newline=bool(attempts))
                return finish(EX_CONFIG, "policy-refused")
            if not decision.allowed:
                refusal_code = decision.code or "policy.refused"
                redacted_reason = _redact(decision.reason)
                skipped.append(
                    {
                        "route": member,
                        "reason": "unavailable",
                        "kind": refusal_code,
                        "until": None,
                    }
                )
                summary.skipped.append({"position": position, **skipped[-1]})
                policy_refusals.append((refusal_code, redacted_reason))
                group_members.append(
                    {
                        "position": position,
                        "route": _redact_route(resolved.name),
                        "harness": resolved.harness,
                        "model": resolved.model,
                        "eligible": False,
                        "skipReasons": [refusal_code],
                        "rest": None,
                        "policyRefusal": {
                            "code": refusal_code,
                            "reason": redacted_reason,
                        },
                        "dispatchId": None,
                        "outcome": "skipped",
                    }
                )
                print(
                    f"route-shim: group {name}: skip {_redact_route(member)} "
                    f"(policy refused ({refusal_code}): {redacted_reason})",
                    file=sys.stderr,
                )
                continue
        child_env, subject = group_member_context(resolved, env, home)
        rest = rests.active_rest(child_env, subject, now=datetime.now(UTC))
        if rest is not None:
            skipped.append(
                {
                    "route": member,
                    "reason": "resting",
                    "kind": rest.kind,
                    "until": rest.until.isoformat(),
                }
            )
            summary.skipped.append({"position": position, **skipped[-1]})
            rest_reason = (
                f"{rest.kind}: {_redact(rest.evidence)}"
                if rest.evidence
                else f"{rest.kind} ({rest.until_source})"
            )
            group_members.append(
                {
                    "position": position,
                    "route": _redact_route(resolved.name),
                    "harness": resolved.harness,
                    "model": resolved.model,
                    "eligible": False,
                    "skipReasons": ["rest"],
                    "rest": {
                        "until": rest.until.astimezone(UTC)
                        .isoformat(timespec="milliseconds")
                        .replace("+00:00", "Z"),
                        "kind": rest.kind,
                        "reason": rest_reason,
                    },
                    "policyRefusal": None,
                    "dispatchId": None,
                    "outcome": "skipped",
                }
            )
            print(
                f"route-shim: group {name}: skip {member} (resting until {rest.until.isoformat()})",
                file=sys.stderr,
            )
            continue
        dispatch_id = str(uuid.uuid4())
        child_env["PITWALL_AGENTS_DISPATCH_ID"] = dispatch_id
        child_env["PITWALL_AGENTS_GROUP_ID"] = path.stem
        if policy_scope_key is not None:
            child_env[POLICY_ENV_VAR] = policy_scope_key
            if policy_file_for_child is not None:
                child_env[POLICY_FILE_ENV_VAR] = policy_file_for_child
        child_env["PITWALL_AGENTS_GROUP_CONTEXT"] = json.dumps(
            {
                "name": name,
                "member": member,
                "position": position,
                "skipped": skipped,
                "attempts": attempts,
            }
        )
        print(
            f"route-shim: group {name}: try {member} ({position}/{len(members)})",
            file=sys.stderr,
        )
        run = state_root(child_env) / "runs" / dispatch_id
        try:
            code = _dispatch_resolved(resolved, model_studio_target, env, child_env, clock=active)
            clock_used = True
        except KeyboardInterrupt:
            summary.attempt(run, member, position, 130, None)
            group_members.append(
                {
                    "position": position,
                    "route": _redact_route(resolved.name),
                    "harness": resolved.harness,
                    "model": resolved.model,
                    "eligible": True,
                    "skipReasons": [],
                    "rest": None,
                    "policyRefusal": None,
                    "dispatchId": dispatch_id,
                    "exitCode": 130,
                    "failureKind": None,
                    "outcome": "cancelled",
                }
            )
            group_abstained = {"code": "cancelled", "reason": "cancelled"}
            _emit_sentinel(130, leading_newline=True)
            return finish(130, "cancelled")
        result = _attempt_result(child_env, dispatch_id)
        reason = summary.attempt(run, member, position, code, result)
        failure = result.get("failure") if result is not None else None
        failure_kind = failure.get("kind") if isinstance(failure, Mapping) else None
        group_members.append(
            {
                "position": position,
                "route": _redact_route(resolved.name),
                "harness": resolved.harness,
                "model": resolved.model,
                "eligible": True,
                "skipReasons": [],
                "rest": None,
                "policyRefusal": None,
                "dispatchId": dispatch_id,
                "exitCode": code,
                "failureKind": failure_kind,
                "outcome": reason,
            }
        )
        if result is None or reason not in ("failed", "preflight-failed"):
            if code == 0:
                chosen_member = {
                    "route": _redact_route(resolved.name),
                    "harness": resolved.harness,
                    "model": resolved.model,
                    "position": position,
                    "dispatchId": dispatch_id,
                }
            else:
                group_abstained = {
                    "code": reason,
                    "reason": f"member {resolved.name} ended: {reason}",
                }
            return finish(code, reason)
        attempts.append(
            {
                "route": member,
                "dispatchId": dispatch_id,
                "exitCode": code,
                "failureKind": failure_kind,
            }
        )
        if (
            isinstance(failure, Mapping)
            and failure.get("failoverSafe") is True
            and position < len(members)
            and replay.can_retry(str(run / "result.json"), dispatch_id)
            and (result.get("status") == "preflight_failed" or env.get(replay.POLICY))
        ):
            print(
                f"route-shim: group {name}: {member} ran out ({failure_kind}); "
                f"trying the next member",
                file=sys.stderr,
            )
            continue
        group_abstained = {
            "code": str(failure_kind or reason),
            "reason": f"member {resolved.name} ended: {reason}",
        }
        return finish(code, reason)
    if attempts:
        group_abstained = {"code": "exhausted", "reason": "all eligible group members failed"}
        return finish(code, "exhausted")
    if policy_refusals:
        refusal_code, refusal_reason = policy_refusals[-1]
        redacted_reason = _redact(refusal_reason)
        group_abstained = {"code": refusal_code, "reason": redacted_reason}
        print(
            f"route-shim: policy refused ({refusal_code}): "
            f"no allowed member in group {name!r} ({redacted_reason})",
            file=sys.stderr,
        )
        _emit_sentinel(EX_CONFIG, leading_newline=False)
        return finish(EX_CONFIG, "policy-refused")
    group_abstained = {"code": "all-skipped", "reason": "every member is resting or unavailable"}
    print(f"route-shim: group {name}: every member is resting or unavailable", file=sys.stderr)
    _emit_sentinel(rests.REST_EXIT, leading_newline=False)
    return finish(rests.REST_EXIT, "all-skipped")
