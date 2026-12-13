"""Dispatch-result semantic validation stays aligned with its JSON schema."""

from __future__ import annotations

import unittest
from pathlib import Path

from pitwall.agents.failure import KINDS as FAILURE_KINDS
from pitwall.agents.resources import read_resource_json
from pitwall.agents.result import (
    ResultError,
    validate_result,
)
from pitwall.agents.token_usage import TokenUsage

ROOT = Path(__file__).resolve().parents[2]


def valid_result() -> dict[str, object]:
    digest = {"bytes": 0, "sha256": "0" * 64}
    return {
        "schemaVersion": 1,
        "dispatchId": "00000000-0000-4000-8000-000000000001",
        "workflowId": None,
        "taskId": None,
        "provider": "codex",
        "model": "gpt-test",
        "requestedModel": "gpt-test",
        "effort": None,
        "arguments": [],
        "providerVersion": None,
        "status": "succeeded",
        "outcome": "ok",
        "createdAt": "2026-07-10T00:00:00.000Z",
        "startedAt": "2026-07-10T00:00:00.000Z",
        "finishedAt": "2026-07-10T00:00:01.000Z",
        "wallMs": 1000,
        "exitCode": 0,
        "signal": None,
        "timeout": {"seconds": 1140, "expired": False},
        "sentinel": {"emitted": True, "exit": 0},
        "workspace": {"mode": "shared", "path": "/tmp", "baseSha": None, "finalSha": None},
        "output": {"stdout": dict(digest), "stderr": dict(digest)},
        "artifacts": {"result": "/tmp/result.json"},
        "integration": {"status": "not_applied", "appliedAt": None, "target": None},
    }


class ResultTests(unittest.TestCase):
    def test_caller_and_usage_extensions_are_optional(self) -> None:
        import jsonschema

        schema = read_resource_json("schemas/dispatch-result.schema.json")
        for extensions in (
            {},
            {"caller": {"session": "unknown", "source": "unknown"}},
            {
                "caller": {
                    "session": "claude:root",
                    "source": "inherited",
                    "host": "claude",
                    "parentDispatchId": "00000000-0000-4000-8000-000000000002",
                },
                "usage": TokenUsage(3, 1).to_public_dict(),
            },
            {
                "caller": {
                    "session": "unknown",
                    "source": "unknown",
                    "host": None,
                    "parentDispatchId": None,
                },
                "usage": None,
                "usageError": "codex reports no token usage",
            },
        ):
            with self.subTest(extensions=extensions):
                value = {**valid_result(), **extensions}
                validate_result(value)
                jsonschema.Draft202012Validator(schema).validate(value)

    def test_caller_shape_is_checked_by_validator_and_schema(self) -> None:
        import jsonschema

        schema = read_resource_json("schemas/dispatch-result.schema.json")
        for caller in (
            None,
            [],
            "claude:root",
            {},
            {"session": "claude:root"},
            {"session": 123, "source": "inherited"},
            {"session": "claude:root", "source": None},
            {"session": "claude:root", "source": "inherited", "host": 123},
            {"session": "claude:root", "source": "inherited", "parentDispatchId": 123},
            {"session": "claude:root", "source": "inherited", "unexpected": True},
        ):
            with self.subTest(caller=caller):
                value = {**valid_result(), "caller": caller}
                with self.assertRaisesRegex(ResultError, "caller"):
                    validate_result(value)
                with self.assertRaises(jsonschema.ValidationError):
                    jsonschema.Draft202012Validator(schema).validate(value)

    def test_valid_result_is_accepted(self) -> None:
        validate_result(valid_result())

    def test_route_object_is_optional_but_shape_checked(self) -> None:
        value = valid_result()
        value["route"] = {
            "spec": "glimmer@qwen",
            "name": "glimmer",
            "harness": "qwen",
            "model": "m/x",
            "endpointHost": "gpu-1:8000",
        }
        validate_result(value)
        value["route"] = {"spec": "glimmer"}
        with self.assertRaisesRegex(ResultError, "route"):
            validate_result(value)
        value["route"] = {
            "spec": "g",
            "name": "g",
            "harness": "qwen",
            "model": "m",
            "endpointHost": 8000,
        }
        with self.assertRaisesRegex(ResultError, "endpointHost"):
            validate_result(value)

    def test_signal_and_arguments_types_are_enforced(self) -> None:
        for field, invalid in (("signal", "SIGTERM"), ("arguments", "--model gpt-test")):
            with self.subTest(field=field):
                value = valid_result()
                value[field] = invalid
                with self.assertRaisesRegex(ResultError, field):
                    validate_result(value)

    def test_failure_member_is_optional_and_shape_checked(self) -> None:
        import jsonschema

        schema = read_resource_json("schemas/dispatch-result.schema.json")
        validator = jsonschema.Draft202012Validator(schema)
        rest = {
            "subject": "codex-3f2a9c1d0b7e",
            "until": "2026-11-11T04:43:00+00:00",
            "rung": 0,
            "untilSource": "reported",
        }
        validate_result(valid_result())
        for kind in FAILURE_KINDS:
            for source in ("output", "rest"):
                for rest_value in (None, rest):
                    member = {
                        "kind": kind,
                        "source": source,
                        "resetsAt": "2026-11-11T04:43:00+00:00",
                        "evidence": "You've hit your usage limit.",
                        "failoverSafe": True,
                        "rest": rest_value,
                    }
                    with self.subTest(kind=kind, source=source, rest=rest_value):
                        value = {**valid_result(), "failure": member}
                        validate_result(value)
                        validator.validate(value)

        good = {
            "kind": "quota",
            "source": "output",
            "resetsAt": None,
            "evidence": "You've hit your usage limit.",
            "failoverSafe": True,
            "rest": dict(rest),
        }
        rejected = [
            {**good, "extra": True},
            {key: item for key, item in good.items() if key != "evidence"},
            {**good, "kind": "not-a-kind"},
            {**good, "source": "log"},
            {**good, "resetsAt": 5},
            {**good, "evidence": None},
            {**good, "failoverSafe": 1},
            {**good, "failoverSafe": "true"},
            {**good, "rest": {**rest, "rung": True}},
            {**good, "rest": {**rest, "subject": 5}},
            {**good, "rest": {"subject": rest["subject"]}},
            {**good, "rest": {**rest, "extra": 1}},
        ]
        for member in rejected:
            with self.subTest(member=member):
                value = {**valid_result(), "failure": member}
                with self.assertRaises(ResultError):
                    validate_result(value)
                with self.assertRaises(jsonschema.ValidationError):
                    validator.validate(value)

    def test_failure_rest_until_source_must_be_a_string(self) -> None:
        member = {
            "kind": "quota",
            "source": "output",
            "resetsAt": "2026-11-11T04:43:00+00:00",
            "evidence": "You've hit your usage limit.",
            "failoverSafe": True,
            "rest": {
                "subject": "codex-3f2a9c1d0b7e",
                "until": "2026-11-11T04:43:00+00:00",
                "rung": 0,
                "untilSource": 5,
            },
        }
        with self.assertRaisesRegex(ResultError, "untilSource"):
            validate_result({**valid_result(), "failure": member})


if __name__ == "__main__":
    unittest.main()
