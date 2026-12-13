"""A per-subject rest store: who is resting, why, and until when.

A *subject* is the smallest unit that runs out together: an endpoint, a
signed-in login directory, or a plan/harness. A rest belongs to a subject, so
two routes that draw on the same account block together while unrelated
providers never do.

Reads never raise: an unreadable or malformed file is no rest at all, because
a broken file must not be a reason to refuse a dispatch. Writes are atomic
renames. A subject lock orders updates and a private start timestamp fences
late completions without changing the v1 rest format.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from .failure import Failure
from .paths import codex_home, state_root
from .profiles import EndpointReference, resolved_endpoint
from .run_store import atomic_write_json, ensure_private_directory
from .usage.accounts import KEYED, LOGIN, OPENCODE_GO_ENTRY, Account, expand

__all__ = [
    "CREDIT_LADDER",
    "PRUNE_AFTER",
    "QUOTA_DEFAULT",
    "RATE_CAP",
    "RATE_FORGET",
    "RATE_LADDER",
    "RESTING_KINDS",
    "RESTRICTED_DEFAULT",
    "REST_EXIT",
    "Rest",
    "SCHEMA_VERSION",
    "account_subjects",
    "active_rest",
    "clear",
    "endpoint_name",
    "prune",
    "read_rest",
    "record_failure",
    "record_success",
    "rest_path",
    "sanitize",
    "subject_for",
]

#: The exit code a dispatch uses when every candidate subject is resting.
REST_EXIT = 69
SCHEMA_VERSION = 1
QUOTA_DEFAULT = timedelta(minutes=15)
RATE_CAP = timedelta(minutes=30)
RATE_LADDER = (
    timedelta(minutes=1),
    timedelta(minutes=2),
    timedelta(minutes=5),
    timedelta(minutes=15),
    timedelta(minutes=30),
)
CREDIT_LADDER = (
    timedelta(minutes=30),
    timedelta(hours=2),
    timedelta(hours=8),
    timedelta(hours=24),
    timedelta(days=3),
    timedelta(days=7),
)
RESTRICTED_DEFAULT = timedelta(hours=2)
RATE_FORGET = timedelta(minutes=30)
PRUNE_AFTER = timedelta(days=35)
RESTING_KINDS = frozenset({"quota", "rate", "credit", "restricted"})

#: plan -> provider id, reversed from the usage table's keyed entries.
_OPENCODE_PLANS = {entry: plan for plan, (_variable, entry) in KEYED.items()}
_OPENCODE_PLANS[OPENCODE_GO_ENTRY] = "opencode-go"
_HARNESS_SUBJECTS = {"kimi": "kimi", "grok": "grok", "muse": "muse", "agy": "gemini"}
_UNSAFE = re.compile(r"[^a-z0-9._-]")
_HASH_CHARS = 12


@dataclass(frozen=True, slots=True)
class Rest:
    """One subject's rest: its kind, its end, and the ladder state behind it."""

    subject: str
    kind: str
    until: datetime
    until_source: str
    rung: int
    failures: int
    dispatch_id: str
    harness: str
    route: str | None
    evidence: str
    set_at: datetime

    def to_dict(self) -> dict[str, Any]:
        return {
            "schemaVersion": SCHEMA_VERSION,
            "subject": self.subject,
            "kind": self.kind,
            "until": self.until.isoformat(),
            "untilSource": self.until_source,
            "rung": self.rung,
            "failures": self.failures,
            "dispatchId": self.dispatch_id,
            "harness": self.harness,
            "route": self.route,
            "evidence": self.evidence,
            "setAt": self.set_at.isoformat(),
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> Rest:
        return cls(
            subject=_text(value, "subject"),
            kind=_text(value, "kind"),
            until=_moment(value, "until"),
            until_source=_text(value, "untilSource"),
            rung=_count(value, "rung"),
            failures=_count(value, "failures"),
            dispatch_id=_text(value, "dispatchId"),
            harness=_text(value, "harness"),
            route=_optional_text(value, "route"),
            evidence=_text(value, "evidence"),
            set_at=_moment(value, "setAt"),
        )


def _text(value: Mapping[str, Any], key: str) -> str:
    raw = value[key]
    if not isinstance(raw, str):
        raise ValueError(f"{key} must be a string")
    return raw


def _optional_text(value: Mapping[str, Any], key: str) -> str | None:
    raw = value[key]
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise ValueError(f"{key} must be a string or null")
    return raw


def _count(value: Mapping[str, Any], key: str) -> int:
    raw = value[key]
    if not isinstance(raw, int) or isinstance(raw, bool):
        raise ValueError(f"{key} must be an integer")
    return raw


def _moment(value: Mapping[str, Any], key: str) -> datetime:
    instant = datetime.fromisoformat(_text(value, key))
    if instant.tzinfo is None:
        raise ValueError(f"{key} must include a timezone")
    return instant


def rest_path(env: Mapping[str, str], subject: str) -> Path:
    """``<state root>/rests/<subject>.json``."""
    return state_root(env) / "rests" / f"{subject}.json"


def sanitize(subject: str) -> str:
    """Fold a subject name into ``[a-z0-9._-]`` so it is always a safe file name."""
    return _UNSAFE.sub("-", subject.lower())


def endpoint_name(route: Any) -> str | None:
    """The endpoint a resolved route draws on, or None when it draws on none."""
    entry = getattr(route, "entry", None) or {}
    if not isinstance(entry, Mapping) or resolved_endpoint(entry) is None:
        return None
    raw = entry.get("endpoint")
    if isinstance(raw, EndpointReference):
        return str(raw)
    name = getattr(route, "name", "route")
    return str(name) if name else "route"


def _login_directory(env: Mapping[str, str], home: Path, plan: str) -> Path:
    _harness, variable, default_name, _credential = LOGIN[plan]
    configured = env.get(variable)
    if configured:
        return expand(configured, home)
    return home / default_name


def _login_subject(harness: str, directory: Path) -> str:
    digest = hashlib.sha256(str(directory).encode()).hexdigest()[:_HASH_CHARS]
    return sanitize(f"{harness}-{digest}")


def subject_for(
    *,
    harness: str,
    model: str | None,
    endpoint: str | None,
    env: Mapping[str, str],
    home: Path,
) -> str:
    """The subject a dispatch with this harness, model, and endpoint rests on."""
    if endpoint:
        return sanitize("endpoint-" + endpoint)
    if harness == "claude":
        return _login_subject(harness, _login_directory(env, home, "claude"))
    if harness == "codex":
        return _login_subject(harness, codex_home(env, home))
    if harness == "opencode":
        prefix = model.split("/", 1)[0] if model and "/" in model else ""
        if not prefix:
            return sanitize("harness-opencode")
        return sanitize(_OPENCODE_PLANS.get(prefix, f"opencode-{prefix}"))
    if harness in _HARNESS_SUBJECTS:
        return sanitize(_HARNESS_SUBJECTS[harness])
    return sanitize(f"harness-{harness}")


def account_subjects(account: Account, env: Mapping[str, str], home: Path) -> tuple[str, ...]:
    """Every subject a usage account's plan covers."""
    if account.endpoints:
        return tuple(sanitize("endpoint-" + name) for name, _endpoint in account.endpoints)
    if account.plan in LOGIN and account.login_dir is not None:
        return (_login_subject(account.plan, account.login_dir),)
    return (sanitize(account.plan),)


def _load(path: Path) -> Rest | None:
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(document, Mapping):
            return None
        return Rest.from_dict(document)
    except OSError, ValueError, KeyError, TypeError:
        return None


def _legacy_rest(path: Path, subject: str, now: datetime) -> Rest | None:
    """The rest an old ``exhausted.json`` still earns, or None for an ended/unreadable one."""
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except OSError, ValueError:
        return None
    if not isinstance(document, Mapping):
        return None
    raw = document.get("until")
    if not isinstance(raw, str):
        return None
    try:
        until = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if until.tzinfo is None:
        # The old writer recorded UTC instants without an offset.
        until = until.replace(tzinfo=UTC)
    if until <= now:
        return None
    return Rest(
        subject=subject,
        kind="quota",
        until=until,
        until_source="migrated",
        rung=0,
        failures=1,
        dispatch_id="",
        harness="",
        route=None,
        evidence="migrated from exhausted.json",
        set_at=now,
    )


def _migrate_legacy_lockout(env: Mapping[str, str], subject: str) -> Rest | None:
    """Adopt the endpoint's old lockout as a rest and retire the legacy file, exactly once."""
    slots = state_root(env) / "endpoint-slots"
    now = datetime.now(UTC)
    try:
        directories = sorted(slots.iterdir())
    except OSError:
        return None
    for directory in directories:
        if not directory.is_dir() or sanitize("endpoint-" + directory.name) != subject:
            continue
        legacy = directory / "exhausted.json"
        if not legacy.is_file():
            return None
        rest = _legacy_rest(legacy, subject, now)
        try:
            if rest is not None:
                atomic_write_json(rest_path(env, subject), rest.to_dict())
            os.replace(legacy, legacy.with_name("exhausted.json.migrated"))
        except OSError, ValueError:
            return None
        return rest
    return None


def read_rest(env: Mapping[str, str], subject: str) -> Rest | None:
    """The subject's rest whether it is active or ended, or None."""
    path = rest_path(env, subject)
    rest = _load(path)
    if rest is not None or not subject.startswith("endpoint-"):
        return rest
    try:
        present = path.exists()
    except OSError, ValueError:
        return None
    if present:
        return None
    return _migrate_legacy_lockout(env, subject)


def active_rest(env: Mapping[str, str], subject: str, *, now: datetime) -> Rest | None:
    """The subject's rest while it has not ended, or None."""
    rest = read_rest(env, subject)
    if rest is None or rest.until <= now:
        return None
    return rest


def _rung(prev: Rest | None, kind: str, now: datetime) -> int:
    ladder = RATE_LADDER if kind == "rate" else CREDIT_LADDER
    if prev is None or prev.kind != kind:
        rung = 0
    elif prev.until > now:
        # Parallel dispatches that started before the rest must not climb it.
        rung = prev.rung
    elif kind == "rate" and now - prev.until > RATE_FORGET:
        rung = 0
    else:
        rung = prev.rung + 1
    if kind in ("rate", "credit"):
        return min(rung, len(ladder) - 1)
    return rung


def _until(
    failure: Failure,
    *,
    kind: str,
    rung: int,
    now: datetime,
    quota_default: datetime | None,
) -> tuple[datetime, str]:
    ladder = RATE_LADDER if kind == "rate" else CREDIT_LADDER
    reported = failure.resets_at
    if kind == "quota":
        if reported is not None:
            return reported, "reported"
        if quota_default is not None and quota_default > now:
            return quota_default, "default"
        return now + QUOTA_DEFAULT, "default"
    if kind == "rate":
        if reported is not None:
            return min(reported, now + RATE_CAP), "reported"
        return now + ladder[rung], "ladder"
    if kind == "credit":
        if reported is not None:
            return reported, "reported"
        return now + ladder[rung], "ladder"
    if reported is not None:
        return reported, "reported"
    return now + RESTRICTED_DEFAULT, "default"


@contextmanager
def _subject_lock(path: Path) -> Iterator[None]:
    """The lock survives rest replacement and removal."""
    import fcntl

    ensure_private_directory(path.parent)
    fd = os.open(path.with_suffix(".lock"), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _admit_completion(path: Path, started_at: datetime) -> bool:
    """Reject older attempts even after a success removed the rest."""
    stamp = path.with_suffix(".started")
    try:
        previous = json.loads(stamp.read_bytes())
    except FileNotFoundError:
        pass
    else:
        if not isinstance(previous, dict) or "startedAt" not in previous:
            raise ValueError("invalid rest attempt timestamp")
        if _moment(previous, "startedAt") > started_at:
            return False
    atomic_write_json(stamp, {"startedAt": started_at.isoformat()})
    return True


def record_success(env: Mapping[str, str], subject: str, *, started_at: datetime) -> None:
    """A success may clear only a ladder that had ended before this attempt."""
    path = rest_path(env, subject)
    with _subject_lock(path):
        if not _admit_completion(path, started_at):
            return
        previous = _load(path)
        if previous is not None and previous.until <= started_at:
            path.unlink(missing_ok=True)


def record_failure(
    env: Mapping[str, str],
    subject: str,
    failure: Failure,
    *,
    now: datetime,
    dispatch_id: str,
    harness: str,
    route: str | None,
    quota_default: datetime | None = None,
    started_at: datetime | None = None,
) -> Rest | None:
    """Record one failure and the rest it earns; None for a kind that earns none."""
    prune(env, now=now)
    if not failure.cooldown_eligible:
        return None
    path = rest_path(env, subject)
    with _subject_lock(path):
        prev = read_rest(env, subject)
        if prev is not None and (
            prev.set_at > now or (prev.kind != failure.kind and prev.until > now)
        ):
            return None
        if started_at is not None and not _admit_completion(path, started_at):
            return None
        rung = _rung(prev, failure.kind, now)
        failures = (prev.failures if prev is not None and prev.kind == failure.kind else 0) + 1
        until, source = _until(
            failure, kind=failure.kind, rung=rung, now=now, quota_default=quota_default
        )
        if (
            prev is not None
            and prev.kind == failure.kind
            and prev.until > now
            and (source == "ladder" or until < prev.until)
        ):
            # A ladder rung is fixed when it is set, so parallel dispatches that started before
            # the rest cannot push its end out; any rest is never shortened by a new failure.
            until, source = prev.until, prev.until_source
        rest = Rest(
            subject=subject,
            kind=failure.kind,
            until=until,
            until_source=source,
            rung=rung,
            failures=failures,
            dispatch_id=dispatch_id,
            harness=harness,
            route=route,
            evidence=failure.evidence,
            set_at=now,
        )
        atomic_write_json(path, rest.to_dict())
        return rest


def clear(env: Mapping[str, str], subject: str) -> None:
    """Forget the subject's rest, and with it the ladder."""
    try:
        path = rest_path(env, subject)
        with _subject_lock(path):
            path.unlink(missing_ok=True)
            path.with_suffix(".started").unlink(missing_ok=True)
    except OSError:
        # A rest that cannot be removed must not fail the success that clears it.
        return


def prune(env: Mapping[str, str], *, now: datetime) -> int:
    """Delete rests that ended more than ``PRUNE_AFTER`` ago; return the count."""
    horizon = now - PRUNE_AFTER
    directory = state_root(env) / "rests"
    try:
        paths = sorted(directory.glob("*.json"))
    except OSError:
        return 0
    removed = 0
    for path in paths:
        rest = _load(path)
        if rest is None or rest.until >= horizon:
            continue
        try:
            with _subject_lock(path):
                if _load(path) != rest:
                    continue
                path.unlink()
        except OSError:
            continue
        removed += 1
    return removed
