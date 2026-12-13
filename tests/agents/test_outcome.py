"""Versioned attempt evidence and conservative acceptance."""

import hashlib
import json

import jsonschema
import pytest

from pitwall.agents.resources import read_resource_json
from pitwall.agents.result import ResultError, read_evidence, result_digest, verdict
from tests.agents.test_result import valid_result


def outcome(doc):
    return {
        "schemaVersion": 2,
        "policyVersion": 2,
        "dispatchId": doc["dispatchId"],
        "resultDigest": result_digest(doc),
        "answerDigest": hashlib.sha256(b"answer").hexdigest(),
        "childExit": 0,
        "response": "valid",
        "identity": "unknown",
        "reportedModel": None,
        "control": "completed",
        "persistence": "failed",
        "expected": "answer",
        "strictIdentity": False,
    }


def test_round_trip(tmp_path):
    result = valid_result()
    assert verdict(result, read_evidence(tmp_path, result)) == "recorded"
    data = outcome(result)
    schema = read_resource_json("schemas/dispatch-result.schema.json")["$defs"]["outcome"]
    jsonschema.Draft202012Validator(schema).validate(data)
    path = tmp_path / "outcome.json"
    path.write_text(json.dumps(data))
    assert read_evidence(tmp_path, result) == data
    for update in [
        {"schemaVersion": 3},
        {"dispatchId": "other"},
        {"resultDigest": "bad"},
        {"foo": 1},
        {"identity": "match"},
    ]:
        path.write_text(json.dumps({**data, **update}))
        with pytest.raises(ResultError):
            read_evidence(tmp_path, result)
    with pytest.raises(ResultError):
        read_evidence(tmp_path, {**result, "schemaVersion": 2})


@pytest.mark.parametrize(
    ("update", "expected"),
    [
        ({}, "usable"),
        ({"control": "stopped", "childExit": 1}, "stopped"),
        ({"response": "provider-error", "childExit": 2}, "failed"),
        ({"response": "empty"}, "missing-answer"),
        ({"response": "incomplete"}, "provider-error"),
        ({"strictIdentity": True}, "identity-unconfirmed"),
        ({"expected": "transport"}, "recorded"),
        ({"expected": "change", "response": "empty"}, "needs-verification"),
    ],
)
def test_policy(update, expected):
    result = valid_result()
    assert verdict(result, {**outcome(result), **update}, answer=b"answer") == expected


def test_verification_cannot_replace_artifact():
    result = valid_result()
    data = outcome(result)
    assert verdict(result, data, verified=True, answer=b"stale") == "missing-answer"
    assert verdict(result, data, verified=False, answer=b"answer") == "verification-failed"
    assert verdict(result, data, verified=True, answer=b"answer") == "verified"
    assert verdict(result, data, require_check=True, answer=b"answer") == "needs-verification"
