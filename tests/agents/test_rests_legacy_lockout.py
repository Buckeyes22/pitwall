"""Migrating a pre-rest-store ``exhausted.json`` lockout into a rest."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from pitwall.agents.failure import Failure
from pitwall.agents.paths import state_root
from pitwall.agents.rests import (
    Rest,
    active_rest,
    read_rest,
    record_failure,
    rest_path,
    sanitize,
)


@pytest.fixture
def env(tmp_path: Path) -> dict[str, str]:
    return {"PITWALL_AGENTS_STATE_HOME": str(tmp_path)}


def legacy_path(env: dict[str, str], endpoint: str) -> Path:
    return state_root(env) / "endpoint-slots" / endpoint / "exhausted.json"


def write_legacy(env: dict[str, str], endpoint: str, payload: object) -> Path:
    path = legacy_path(env, endpoint)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(payload if isinstance(payload, str) else json.dumps(payload), encoding="utf-8")
    return path


def migrated_path(path: Path) -> Path:
    return path.with_name("exhausted.json.migrated")


def test_future_lockout_becomes_a_migrated_quota_rest(env: dict[str, str]) -> None:
    until = datetime.now(UTC) + timedelta(hours=2)
    legacy = write_legacy(env, "ms1", {"until": until.isoformat()})

    rest = read_rest(env, "endpoint-ms1")

    assert rest is not None
    assert rest.subject == "endpoint-ms1"
    assert rest.kind == "quota"
    assert rest.until_source == "migrated"
    assert rest.until == until
    assert (rest.rung, rest.failures) == (0, 1)
    assert (rest.dispatch_id, rest.harness, rest.route) == ("", "", None)
    assert rest.evidence == "migrated from exhausted.json"
    assert rest_path(env, "endpoint-ms1").is_file()
    assert not legacy.exists()
    assert migrated_path(legacy).is_file()
    assert active_rest(env, "endpoint-ms1", now=datetime.now(UTC)) == rest


def test_second_read_returns_the_rest_from_the_new_file(env: dict[str, str]) -> None:
    until = datetime.now(UTC) + timedelta(hours=2)
    write_legacy(env, "ms1", {"until": until.isoformat()})

    first = read_rest(env, "endpoint-ms1")
    second = read_rest(env, "endpoint-ms1")

    assert first is not None
    assert second == first
    assert migrated_path(legacy_path(env, "ms1")).is_file()


def test_expired_lockout_returns_none_and_is_renamed(env: dict[str, str]) -> None:
    until = datetime.now(UTC) - timedelta(hours=1)
    legacy = write_legacy(env, "ms1", {"until": until.isoformat()})

    assert read_rest(env, "endpoint-ms1") is None
    assert not legacy.exists()
    assert migrated_path(legacy).is_file()
    assert not rest_path(env, "endpoint-ms1").exists()


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param("{not json", id="invalid-json"),
        pytest.param([], id="json-array"),
        pytest.param({"duration": 60}, id="missing-until"),
    ],
)
def test_unreadable_lockouts_return_none_and_are_renamed(
    env: dict[str, str], payload: object
) -> None:
    legacy = write_legacy(env, "ms1", payload)

    assert read_rest(env, "endpoint-ms1") is None
    assert not legacy.exists()
    assert migrated_path(legacy).is_file()
    assert not rest_path(env, "endpoint-ms1").exists()


def test_naive_timestamp_is_read_as_utc(env: dict[str, str]) -> None:
    naive = (datetime.now(UTC) + timedelta(hours=2)).replace(tzinfo=None)
    write_legacy(env, "ms1", {"until": naive.isoformat()})

    rest = read_rest(env, "endpoint-ms1")

    assert rest is not None
    assert rest.until == naive.replace(tzinfo=UTC)


def test_endpoint_name_is_matched_through_sanitize(env: dict[str, str]) -> None:
    until = datetime.now(UTC) + timedelta(hours=2)
    legacy = write_legacy(env, "MS One", {"until": until.isoformat()})
    subject = sanitize("endpoint-MS One")

    rest = read_rest(env, subject)

    assert subject == "endpoint-ms-one"
    assert rest is not None
    assert rest.subject == subject
    assert rest.until == until
    assert migrated_path(legacy).is_file()


def test_non_endpoint_subject_never_touches_endpoint_slots(env: dict[str, str]) -> None:
    until = datetime.now(UTC) + timedelta(hours=2)
    legacy = write_legacy(env, "ms1", {"until": until.isoformat()})

    assert read_rest(env, "codex-abc") is None
    assert legacy.is_file()
    assert not rest_path(env, "codex-abc").exists()


def test_existing_rest_wins_over_a_legacy_lockout(env: dict[str, str]) -> None:
    subject = "endpoint-ms1"
    existing_until = datetime.now(UTC) + timedelta(minutes=30)
    existing = record_failure(
        env,
        subject,
        Failure("quota", existing_until, "e"),
        now=datetime.now(UTC),
        dispatch_id="d-1",
        harness="codex",
        route=None,
    )
    assert isinstance(existing, Rest)
    legacy = write_legacy(
        env, "ms1", {"until": (datetime.now(UTC) + timedelta(hours=2)).isoformat()}
    )

    rest = read_rest(env, subject)

    assert rest == existing
    assert legacy.is_file()


def test_malformed_existing_rest_blocks_migration_and_is_left_alone(env: dict[str, str]) -> None:
    subject = "endpoint-x"
    malformed = rest_path(env, subject)
    malformed.parent.mkdir(parents=True, exist_ok=True)
    malformed.write_text("{not json", encoding="utf-8")
    legacy = write_legacy(env, "x", {"until": (datetime.now(UTC) + timedelta(hours=2)).isoformat()})

    assert read_rest(env, subject) is None
    assert legacy.is_file()
    assert not migrated_path(legacy).exists()
    assert malformed.read_text(encoding="utf-8") == "{not json"


def test_legacy_exhausted_path_that_is_a_directory_is_not_migrated(env: dict[str, str]) -> None:
    legacy = legacy_path(env, "x")
    legacy.mkdir(parents=True)
    (legacy / "note.txt").write_text("still here", encoding="utf-8")

    assert read_rest(env, "endpoint-x") is None
    assert legacy.is_dir()
    assert (legacy / "note.txt").is_file()
    assert not migrated_path(legacy).exists()
    assert not rest_path(env, "endpoint-x").exists()


def test_endpoint_slots_that_is_a_file_returns_none(env: dict[str, str]) -> None:
    slots = state_root(env) / "endpoint-slots"
    slots.parent.mkdir(parents=True, exist_ok=True)
    slots.write_text("not a directory", encoding="utf-8")

    assert read_rest(env, "endpoint-x") is None
    assert slots.is_file()
