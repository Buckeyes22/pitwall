"""Tests for the workflow gate/merge schema additions (plan Task 10).

The workflow document gains optional ``gates``, ``merge``, ``fixRoute`` and
``maxFixRounds`` per task, and ``gates``/``maxFixRounds`` under ``defaults``.
A document that uses none of them must normalize and digest exactly as it did
before the additions, apart from the explicit acceptance policy.
"""

from __future__ import annotations

import hashlib
import json
import tempfile
from pathlib import Path

import pytest

from pitwall.agents.gate_config import parse_gate_config
from pitwall.agents.workflow import WorkflowError, workflow_digest
from tests.agents.test_workflow import minimal_task, validate

# Digest of {"schemaVersion": 1, "name": "legacy", "tasks": {"a": minimal_task()}}
# produced by validate_workflow on feat/project-queue at 69c9e5a9, before the
# gate/merge keys existed. It must not change for documents without them.
LEGACY_DIGEST = "c99cf7a0836047d4be7d9944f71bd3902c40dd20bde2de0569fc6e21618eb648"

POLICY_V2_DIGEST = "63e01eec3cd878316dfd63fae4a2d63d0eeb54dac367a881b8e96b59748e7a13"

GATES_DEFAULTS = {"gates": {"quick": [["pytest", "-q"]]}}


def legacy_document():
    return {"schemaVersion": 1, "name": "legacy", "tasks": {"a": minimal_task()}}


def merge_task(**overrides):
    task = minimal_task(mode="write", workspace="isolated", merge=True)
    task.update(overrides)
    return task


def test_documents_without_new_keys_normalize_and_digest_as_before():
    with tempfile.TemporaryDirectory() as td:
        normalized, _warnings = validate(legacy_document(), tmp_path=Path(td))

    assert normalized["acceptancePolicy"] == 2
    legacy = {k: v for k, v in normalized.items() if k != "acceptancePolicy"}
    assert workflow_digest(legacy) == LEGACY_DIGEST
    assert workflow_digest(normalized) == POLICY_V2_DIGEST
    recomputed = hashlib.sha256(
        json.dumps(
            normalized,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8")
    ).hexdigest()
    assert recomputed == POLICY_V2_DIGEST


def test_gates_must_be_argv_arrays():
    with tempfile.TemporaryDirectory() as td:
        tmp_path = Path(td)
        defaults_shell_string = {
            "schemaVersion": 1,
            "name": "x",
            "defaults": {"gates": {"quick": ["pytest -q"]}},
            "tasks": {"a": minimal_task()},
        }
        with pytest.raises(WorkflowError):
            validate(defaults_shell_string, tmp_path=tmp_path)

        task_shell_string = {
            "schemaVersion": 1,
            "name": "x",
            "tasks": {"a": minimal_task(gates=["pytest -q"])},
        }
        with pytest.raises(WorkflowError):
            validate(task_shell_string, tmp_path=tmp_path)

        empty_argv = {
            "schemaVersion": 1,
            "name": "x",
            "tasks": {"a": minimal_task(gates=[[]])},
        }
        with pytest.raises(WorkflowError):
            validate(empty_argv, tmp_path=tmp_path)

        non_string_arg = {
            "schemaVersion": 1,
            "name": "x",
            "tasks": {"a": minimal_task(gates=[["pytest", 1]])},
        }
        with pytest.raises(WorkflowError):
            validate(non_string_arg, tmp_path=tmp_path)

        unknown_gate_field = {
            "schemaVersion": 1,
            "name": "x",
            "defaults": {"gates": {"quick": [["pytest"]], "shell": True}},
            "tasks": {"a": minimal_task()},
        }
        with pytest.raises(WorkflowError):
            validate(unknown_gate_field, tmp_path=tmp_path)

        normalized, _warnings = validate(
            {
                "schemaVersion": 1,
                "name": "x",
                "defaults": {
                    "gates": {
                        "quick": [["pytest", "-q"]],
                        "full": [["make", "test-fast"]],
                        "setup": [["uv", "sync"]],
                        "slots": 2,
                        "baseGate": True,
                    }
                },
                "tasks": {"a": minimal_task(gates=[["ruff", "check", "."]])},
            },
            tmp_path=tmp_path,
        )
    assert normalized["defaults"]["gates"] == {
        "quick": [["pytest", "-q"]],
        "full": [["make", "test-fast"]],
        "setup": [["uv", "sync"]],
        "slots": 2,
        "baseGate": True,
        "timeoutSeconds": 600.0,
    }
    assert normalized["tasks"]["a"]["gates"] == [["ruff", "check", "."]]


def test_merge_requires_write_mode_and_isolated_or_auto_workspace():
    with tempfile.TemporaryDirectory() as td:
        tmp_path = Path(td)

        read_mode = {
            "schemaVersion": 1,
            "name": "x",
            "defaults": GATES_DEFAULTS,
            "tasks": {"a": minimal_task(mode="read", merge=True)},
        }
        with pytest.raises(WorkflowError):
            validate(read_mode, tmp_path=tmp_path)

        shared_workspace = {
            "schemaVersion": 1,
            "name": "x",
            "defaults": GATES_DEFAULTS,
            "tasks": {"a": merge_task(workspace="shared")},
        }
        with pytest.raises(WorkflowError):
            validate(shared_workspace, tmp_path=tmp_path)

        inherited_shared = {
            "schemaVersion": 1,
            "name": "x",
            "defaults": {**GATES_DEFAULTS, "workspace": "shared"},
            "tasks": {"a": minimal_task(mode="write", merge=True)},
        }
        with pytest.raises(WorkflowError):
            validate(inherited_shared, tmp_path=tmp_path)

        non_boolean = {
            "schemaVersion": 1,
            "name": "x",
            "defaults": GATES_DEFAULTS,
            "tasks": {"a": merge_task(merge="yes")},
        }
        with pytest.raises(WorkflowError):
            validate(non_boolean, tmp_path=tmp_path)

        for workspace in ("isolated", "auto"):
            normalized, _warnings = validate(
                {
                    "schemaVersion": 1,
                    "name": "x",
                    "defaults": GATES_DEFAULTS,
                    "tasks": {"a": merge_task(workspace=workspace)},
                },
                tmp_path=tmp_path,
            )
            assert normalized["tasks"]["a"]["merge"] is True
            assert normalized["tasks"]["a"]["workspace"] == workspace


def test_merge_requires_gate_commands_in_defaults_or_task():
    with tempfile.TemporaryDirectory() as td:
        tmp_path = Path(td)

        no_gates = {"schemaVersion": 1, "name": "x", "tasks": {"a": merge_task()}}
        with pytest.raises(WorkflowError):
            validate(no_gates, tmp_path=tmp_path)

        full_only = {
            "schemaVersion": 1,
            "name": "x",
            "defaults": {"gates": {"full": [["make", "test-fast"]]}},
            "tasks": {"a": merge_task()},
        }
        with pytest.raises(WorkflowError):
            validate(full_only, tmp_path=tmp_path)

        defaults_gates, _warnings = validate(
            {
                "schemaVersion": 1,
                "name": "x",
                "defaults": GATES_DEFAULTS,
                "tasks": {"a": merge_task()},
            },
            tmp_path=tmp_path,
        )
        assert defaults_gates["tasks"]["a"]["merge"] is True

        task_gates, _warnings = validate(
            {
                "schemaVersion": 1,
                "name": "x",
                "tasks": {"a": merge_task(gates=[["pytest", "-q"]])},
            },
            tmp_path=tmp_path,
        )
        assert task_gates["tasks"]["a"]["gates"] == [["pytest", "-q"]]

        folded_verify, _warnings = validate(
            {
                "schemaVersion": 1,
                "name": "x",
                "tasks": {"a": merge_task(verify=[["pytest", "-q"]])},
            },
            tmp_path=tmp_path,
        )
        assert folded_verify["tasks"]["a"]["gates"] == [["pytest", "-q"]]


def test_fix_route_validated_like_route():
    with tempfile.TemporaryDirectory() as td:
        tmp_path = Path(td)

        normalized, _warnings = validate(
            {
                "schemaVersion": 1,
                "name": "x",
                "tasks": {
                    "a": minimal_task(
                        fixRoute={
                            "provider": "claude",
                            "model": "ClaudeSonnet",
                            "effort": "high",
                        }
                    )
                },
            },
            tmp_path=tmp_path,
        )
        assert normalized["tasks"]["a"]["fixRoute"] == {
            "effort": "high",
            "model": "sonnet",
            "provider": "claude",
        }

        invalid_routes = [
            {"provider": "nope", "model": "sonnet"},
            {"provider": "claude", "model": "not-a-model"},
            {"provider": "claude", "model": "sonnet", "bogus": True},
            {"provider": "claude", "model": "sonnet", "effort": "max"},
            "claude/sonnet",
        ]
        for fix_route in invalid_routes:
            with pytest.raises(WorkflowError, match="fixRoute"):
                validate(
                    {
                        "schemaVersion": 1,
                        "name": "x",
                        "tasks": {"a": minimal_task(fixRoute=fix_route)},
                    },
                    tmp_path=tmp_path,
                )

        native_route = {
            "schemaVersion": 1,
            "name": "x",
            "tasks": {"a": minimal_task(fixRoute={"provider": "claude", "model": "sonnet"})},
        }
        with pytest.raises(WorkflowError):
            validate(native_route, tmp_path=tmp_path, host="claude")


def test_max_fix_rounds_must_be_non_negative_int():
    with tempfile.TemporaryDirectory() as td:
        tmp_path = Path(td)

        for value in (-1, 1.5, True, "3", None):
            with pytest.raises(WorkflowError, match="maxFixRounds"):
                validate(
                    {
                        "schemaVersion": 1,
                        "name": "x",
                        "defaults": {"maxFixRounds": value},
                        "tasks": {"a": minimal_task()},
                    },
                    tmp_path=tmp_path,
                )
            with pytest.raises(WorkflowError, match="maxFixRounds"):
                validate(
                    {
                        "schemaVersion": 1,
                        "name": "x",
                        "tasks": {"a": minimal_task(maxFixRounds=value)},
                    },
                    tmp_path=tmp_path,
                )

        normalized, _warnings = validate(
            {
                "schemaVersion": 1,
                "name": "x",
                "defaults": {"maxFixRounds": 0},
                "tasks": {"a": minimal_task(), "b": minimal_task(maxFixRounds=5)},
            },
            tmp_path=tmp_path,
        )
        assert normalized["defaults"]["maxFixRounds"] == 0
        assert normalized["tasks"]["a"]["maxFixRounds"] == 0
        assert normalized["tasks"]["b"]["maxFixRounds"] == 5


def test_verify_folded_into_gates_when_merge_or_gates_present():
    with tempfile.TemporaryDirectory() as td:
        tmp_path = Path(td)

        merged, _warnings = validate(
            {
                "schemaVersion": 1,
                "name": "x",
                "defaults": GATES_DEFAULTS,
                "tasks": {"a": merge_task(verify=[["pytest", "-q"]])},
            },
            tmp_path=tmp_path,
        )
        assert merged["tasks"]["a"]["gates"] == [["pytest", "-q"]]
        assert merged["tasks"]["a"]["verify"] == []

        gated, _warnings = validate(
            {
                "schemaVersion": 1,
                "name": "x",
                "tasks": {
                    "a": minimal_task(
                        gates=[["ruff", "check", "."]],
                        verify=[["pytest", "-q"]],
                    )
                },
            },
            tmp_path=tmp_path,
        )
        assert gated["tasks"]["a"]["gates"] == [
            ["ruff", "check", "."],
            ["pytest", "-q"],
        ]
        assert gated["tasks"]["a"]["verify"] == []


def test_verify_untouched_without_gates_or_merge():
    with tempfile.TemporaryDirectory() as td:
        tmp_path = Path(td)

        legacy, _warnings = validate(
            {
                "schemaVersion": 1,
                "name": "x",
                "tasks": {"a": minimal_task(verify=[["pytest", "-q"]])},
            },
            tmp_path=tmp_path,
        )
        assert legacy["tasks"]["a"]["verify"] == [["pytest", "-q"]]
        assert "gates" not in legacy["tasks"]["a"]

        defaults_only, _warnings = validate(
            {
                "schemaVersion": 1,
                "name": "x",
                "defaults": GATES_DEFAULTS,
                "tasks": {"a": minimal_task(verify=[["pytest", "-q"]])},
            },
            tmp_path=tmp_path,
        )
        assert defaults_only["tasks"]["a"]["verify"] == [["pytest", "-q"]]
        assert defaults_only["tasks"]["a"]["gates"] == []


def test_task_carries_explicit_defaults_in_delivery_mode():
    with tempfile.TemporaryDirectory() as td:
        normalized, _warnings = validate(
            {
                "schemaVersion": 1,
                "name": "x",
                "defaults": GATES_DEFAULTS,
                "tasks": {"a": minimal_task()},
            },
            tmp_path=Path(td),
        )

    assert normalized["defaults"]["gates"] == {
        "quick": [["pytest", "-q"]],
        "full": [],
        "setup": [],
        "slots": 1,
        "baseGate": False,
        "timeoutSeconds": 600.0,
    }
    assert normalized["defaults"]["maxFixRounds"] == 3
    assert normalized["tasks"]["a"]["gates"] == []
    assert normalized["tasks"]["a"]["merge"] is False
    assert normalized["tasks"]["a"]["fixRoute"] is None
    assert normalized["tasks"]["a"]["maxFixRounds"] == 3


def _all_commands(config):
    return (*config.quick, *config.full, *config.setup)


def test_gate_timeout_survives_normalization():
    raw_gates = {
        "quick": [["pytest", "-q"]],
        "full": [["make", "test-fast"]],
        "timeoutSeconds": 1800,
    }
    with tempfile.TemporaryDirectory() as td:
        normalized, _warnings = validate(
            {
                "schemaVersion": 1,
                "name": "x",
                "defaults": {"gates": raw_gates},
                "tasks": {"a": minimal_task()},
            },
            tmp_path=Path(td),
        )

    parsed = parse_gate_config(normalized["defaults"]["gates"])
    assert parsed == parse_gate_config(raw_gates)
    assert parsed.quick and parsed.full
    for command in _all_commands(parsed):
        assert command.timeout_seconds == 1800.0


def test_default_gate_timeout_round_trips():
    raw_gates = {"quick": [["pytest", "-q"]]}
    with tempfile.TemporaryDirectory() as td:
        normalized, _warnings = validate(
            {
                "schemaVersion": 1,
                "name": "x",
                "defaults": {"gates": raw_gates},
                "tasks": {"a": minimal_task()},
            },
            tmp_path=Path(td),
        )

    parsed = parse_gate_config(normalized["defaults"]["gates"])
    assert parsed == parse_gate_config(raw_gates)
    assert parsed.quick
    for command in _all_commands(parsed):
        assert command.timeout_seconds == 600.0
