"""Tests for the gate configuration model."""

from __future__ import annotations

import hashlib
import json

import pytest

from pitwall.agents.gate_config import (
    GateCommand,
    GateConfig,
    GateConfigError,
    parse_gate_config,
)


def test_parse_accepts_argv_lists() -> None:
    config = parse_gate_config(
        {
            "quick": [["pytest", "-q"], ["ruff", "check", "."]],
            "full": [["make", "test-fast"]],
            "setup": [["uv", "sync", "--frozen"]],
            "slots": 2,
            "baseGate": True,
        }
    )

    assert config.quick == (
        GateCommand(argv=("pytest", "-q"), timeout_seconds=600.0),
        GateCommand(argv=("ruff", "check", "."), timeout_seconds=600.0),
    )
    assert config.full == (GateCommand(argv=("make", "test-fast"), timeout_seconds=600.0),)
    assert config.setup == (GateCommand(argv=("uv", "sync", "--frozen"), timeout_seconds=600.0),)
    assert config.slots == 2
    assert config.base_gate is True


def test_shell_string_command_rejected() -> None:
    with pytest.raises(GateConfigError):
        parse_gate_config({"quick": ["pytest -q"]})


def test_empty_argv_rejected() -> None:
    with pytest.raises(GateConfigError):
        parse_gate_config({"quick": [[]]})
    with pytest.raises(GateConfigError):
        parse_gate_config({"full": [[""]]})
    with pytest.raises(GateConfigError):
        parse_gate_config({"setup": [["uv", ""]]})


def test_none_gives_empty_config() -> None:
    config = parse_gate_config(None)

    assert config.quick == ()
    assert config.full == ()
    assert config.setup == ()
    assert config.slots == 1
    assert config.base_gate is False


def test_setup_hash_changes_when_a_command_changes() -> None:
    first = parse_gate_config({"quick": [["pytest", "-q"]]})
    second = parse_gate_config({"quick": [["pytest", "-x"]]})

    assert first.setup_hash() == first.setup_hash()
    assert first.setup_hash() != second.setup_hash()
    assert len(first.setup_hash()) == hashlib.sha256().digest_size * 2


def test_setup_hash_stable_across_key_order() -> None:
    first = parse_gate_config(
        {"quick": [["pytest", "-q"]], "full": [["make", "test"]], "setup": [["uv", "sync"]]}
    )
    second = parse_gate_config(
        {"setup": [["uv", "sync"]], "full": [["make", "test"]], "quick": [["pytest", "-q"]]}
    )

    assert first.setup_hash() == second.setup_hash()
    # The hash is the sha256 of canonical JSON, so it is independent of mapping order.
    payload = {
        "quick": [{"argv": ["pytest", "-q"], "timeoutSeconds": 600.0}],
        "full": [{"argv": ["make", "test"], "timeoutSeconds": 600.0}],
        "setup": [{"argv": ["uv", "sync"], "timeoutSeconds": 600.0}],
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    assert first.setup_hash() == hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def test_with_extra_keeps_configured_commands() -> None:
    base = parse_gate_config(
        {
            "quick": [["pytest", "-q"]],
            "full": [["make", "test"]],
            "setup": [["uv", "sync"]],
        }
    )

    extended = base.with_extra([["ruff", "check", "."], ["mypy", "src"]], timeout_seconds=120.0)

    assert [command.argv for command in extended.quick] == [
        ("pytest", "-q"),
        ("ruff", "check", "."),
        ("mypy", "src"),
    ]
    assert extended.quick[0].timeout_seconds == 600.0
    assert extended.quick[1].timeout_seconds == 120.0
    assert extended.full == base.full
    assert extended.setup == base.setup
    assert extended.slots == base.slots
    assert extended.base_gate == base.base_gate
    # The original config is untouched.
    assert base.quick == (GateCommand(argv=("pytest", "-q"), timeout_seconds=600.0),)


def test_slots_must_be_positive() -> None:
    with pytest.raises(GateConfigError):
        parse_gate_config({"slots": 0})
    with pytest.raises(GateConfigError):
        parse_gate_config({"slots": -1})
    with pytest.raises(GateConfigError):
        GateConfig(quick=(), full=(), setup=(), slots=0)
