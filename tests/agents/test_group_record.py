"""A group member dispatch records the route-group attempt context it was given."""

from __future__ import annotations

import json
import shlex
from collections.abc import Iterator
from pathlib import Path

import jsonschema
import pytest

from pitwall.agents.resources import read_resource_json
from pitwall.agents.result import ResultError, validate_result
from tests.agents.shim_test_support import ShimSandbox
from tests.agents.test_result import valid_result

GROUP = {
    "name": "cheap-read",
    "member": "minimax-m3",
    "position": 2,
    "skipped": [
        {
            "route": "glm-flash",
            "reason": "resting",
            "kind": "quota",
            "until": "2026-12-07T05:00:00+00:00",
        }
    ],
    "attempts": [{"route": "glm-flash", "dispatchId": "a1", "exitCode": 1, "failureKind": "rate"}],
}


@pytest.fixture
def sandbox() -> Iterator[ShimSandbox]:
    value = ShimSandbox()
    try:
        yield value
    finally:
        value.cleanup()


def single_run(sandbox: ShimSandbox) -> Path:
    runs = sandbox.run_directories()
    assert len(runs) == 1, runs
    return runs[0]


def result_document(run: Path) -> dict[str, object]:
    return json.loads((run / "result.json").read_text())


def events(run: Path) -> list[dict[str, object]]:
    return [
        json.loads(line)
        for line in (run / "events.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def run_with_context(sandbox: ShimSandbox, raw: str) -> tuple[int, bytes, dict[str, object] | None]:
    """Dispatch codex once with ``raw`` in PITWALL_AGENTS_GROUP_CONTEXT."""
    sandbox.install_harness("codex")
    env = sandbox.environment(PITWALL_AGENTS_GROUP_CONTEXT=raw)
    completed = sandbox.run("codex", [str(sandbox.prompt())], env=env)
    document = result_document(single_run(sandbox)) if completed.returncode == 0 else None
    return completed.returncode, completed.stderr, document


def test_valid_group_context_reaches_the_result_and_the_created_event(
    sandbox: ShimSandbox,
) -> None:
    code, stderr, document = run_with_context(sandbox, json.dumps(GROUP))

    assert code == 0, stderr
    assert document is not None
    assert document["group"] == GROUP
    validate_result(document)
    jsonschema.Draft202012Validator(
        read_resource_json("schemas/dispatch-result.schema.json")
    ).validate(document)
    created = next(
        event for event in events(single_run(sandbox)) if event["event"] == "dispatch.created"
    )
    assert created["data"] == {"group": GROUP}
    assert b"ignoring a malformed group context" not in stderr


def test_harness_never_sees_group_context(sandbox: ShimSandbox) -> None:
    dump = sandbox.root / "harness-env.txt"
    harness = sandbox.bin / "codex"
    harness.write_text(
        f"#!/bin/sh\nset > {shlex.quote(str(dump))}\nprintf 'ok\\n'\n",
        encoding="utf-8",
    )
    harness.chmod(0o755)
    env = sandbox.environment(PITWALL_AGENTS_GROUP_CONTEXT=json.dumps(GROUP))

    completed = sandbox.run("codex", [str(sandbox.prompt())], env=env)

    assert completed.returncode == 0, completed.stderr
    assert "PITWALL_AGENTS_GROUP_CONTEXT" not in dump.read_text(encoding="utf-8")
    assert result_document(single_run(sandbox))["group"] == GROUP


def test_malformed_group_context_is_ignored(sandbox: ShimSandbox) -> None:
    code, stderr, document = run_with_context(sandbox, "{")

    assert code == 0, stderr
    assert b"codex-shim: note: ignoring a malformed group context" in stderr
    assert document is not None
    assert "group" not in document
    validate_result(document)


def _without(key: str) -> dict[str, object]:
    return {name: value for name, value in GROUP.items() if name != key}


MALFORMED = [
    pytest.param({**GROUP, "name": 7}, id="wrong-type"),
    pytest.param(_without("attempts"), id="missing-key"),
    pytest.param({**GROUP, "extra": True}, id="extra-key"),
    pytest.param({**GROUP, "position": 0}, id="position-zero"),
    pytest.param({**GROUP, "position": "2"}, id="position-string"),
    pytest.param({**GROUP, "skipped": [{"route": "a"}]}, id="skipped-shape"),
    pytest.param({**GROUP, "attempts": [{"route": "a"}]}, id="attempts-shape"),
]


@pytest.mark.parametrize("value", MALFORMED)
def test_each_malformed_context_is_ignored_and_the_dispatch_succeeds(
    sandbox: ShimSandbox, value: dict[str, object]
) -> None:
    code, stderr, document = run_with_context(sandbox, json.dumps(value))

    assert code == 0, stderr
    assert b"codex-shim: note: ignoring a malformed group context" in stderr
    assert document is not None
    assert "group" not in document
    validate_result(document)


def test_group_member_schema() -> None:
    schema = read_resource_json("schemas/dispatch-result.schema.json")
    validator = jsonschema.Draft202012Validator(schema)
    document = {**valid_result(), "group": GROUP}
    validate_result(document)
    validator.validate(document)

    for broken in ({**GROUP, "extra": True},):
        invalid = {**valid_result(), "group": broken}
        with pytest.raises(ResultError):
            validate_result(invalid)
        with pytest.raises(jsonschema.ValidationError):
            validator.validate(invalid)


@pytest.mark.parametrize(
    "group",
    [
        {**GROUP, "skipped": [{"route": "a", "reason": "resting", "kind": "quota"}]},
        {**GROUP, "skipped": [{"route": "a", "reason": "other", "kind": None, "until": None}]},
        {**GROUP, "attempts": [{"route": "a", "dispatchId": "x", "exitCode": "1"}]},
        {**GROUP, "attempts": [{"route": "a", "dispatchId": "x", "exitCode": 1, "failureKind": 3}]},
        {**GROUP, "position": 0},
    ],
    ids=[
        "skipped-missing-key",
        "skipped-bad-reason",
        "attempts-bad-exit",
        "attempts-bad-kind",
        "position-zero",
    ],
)
def test_group_item_shapes_are_rejected_by_validate_result(group: dict[str, object]) -> None:
    with pytest.raises(ResultError):
        validate_result({**valid_result(), "group": group})
