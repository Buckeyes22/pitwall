"""R06 / R24. Synthetic answer controls plus the repository's harness usage fixtures."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from pitwall.agents.capability_inventory import CHANNEL_HARNESSES
from pitwall.agents.harnesses import adapter_ids, get_adapter
from pitwall.agents.response import inspect_response
from pitwall.agents.result import CHOICES

FIX = Path(__file__).parent / "fixtures" / "harness_usage"
# Mode, channel registration supported, usage fixture, observed model, response.
ROWS = {
    "agy": ("json", True, "agy-error.json", None, "provider-error"),
    "claude": ("json", True, "claude.json", "claude-haiku-5-5", "valid"),
    "cline": ("text", True, None, None, "valid"),
    "codex": ("json", True, "codex.jsonl", None, "valid"),
    "dsh": ("text", False, None, None, "valid"),
    "goose": ("text", True, None, None, "valid"),
    "grok": ("json", True, "grok.json", "grok-4.7", "valid"),
    "hermes": ("usage-file", True, "hermes-usage.json", "custom/hermes-x", "valid"),
    "kimi": ("text", True, None, None, "valid"),
    "mcode": ("json", True, "mcode.json", "minimax/MiniMax-M3.1-Flash-Preview", "valid"),
    "muse": ("text", True, None, None, "valid"),
    "opencode": ("json", True, "opencode.jsonl", None, "valid"),
    "pi": ("json", False, "pi.jsonl", "chat-opencode/test-chat", "valid"),
    "qwen": ("json", True, "qwen.json", None, "provider-error"),
    "zcode": ("text", True, None, None, "valid"),
}


def inspect(harness: str, raw: bytes, requested: str = "chosen") -> tuple[str, str | None, str]:
    rendered = get_adapter(harness).parse_output(raw).answer or raw
    return inspect_response(harness, raw, rendered, requested)


def test_matrix_covers_all_adapters() -> None:
    assert set(ROWS) == adapter_ids()
    assert set(CHANNEL_HARNESSES) == {h for h, row in ROWS.items() if row[1]} | {"copilot"}


@pytest.mark.parametrize("harness", ROWS)
def test_adapter_matrix(harness: str) -> None:
    mode, _, fixture, model, expected = ROWS[harness]
    adapter = get_adapter(harness)
    assert adapter.output_mode == mode
    raw = b"ok"
    report = None
    if fixture:
        data = (FIX / fixture).read_bytes()
        if mode == "usage-file":
            report = data
            assert adapter.parse_usage_file(json.loads(data)) is not None
        else:
            raw = data
    parsed = adapter.parse_output(raw)
    assert (parsed.usage is not None) == (mode == "json")
    status, observed, identity = inspect_response(
        harness, raw, parsed.answer or raw, model or "chosen", usage_report=report
    )
    assert status == expected and status in CHOICES["response"]
    assert observed == model
    assert identity == ("match" if model else "unknown")
    assert identity in CHOICES["identity"]


@pytest.mark.parametrize("harness", ROWS)
def test_plain_text_and_no_false_accepts(harness: str) -> None:
    assert inspect(harness, b"PASS\n") == ("valid", None, "unknown")
    assert inspect(harness, b"warning: optional check skipped\nPASS\n")[0] == "valid"
    for raw in (b"", b"  \r\n", b"warning: unavailable"):
        assert inspect(harness, raw)[0] == "empty"
    for raw in (b'{"type":', b'[{"type":"result"}', b'{"unknown":"PASS"}', b"\xff"):
        assert inspect(harness, raw)[0] not in ("valid", "empty", "none")
    for raw in (
        b"Traceback: boom",
        b"Error: unavailable",
        b"partial\nHTTP 503: offline",
        b'{"type":"error","message":"bad"}',
        b'partial\n{"type":"error","message":"bad"}',
    ):
        assert inspect(harness, raw)[0] == "provider-error"


@pytest.mark.parametrize("harness", ["claude", "qwen"])
def test_result_arrays(harness: str) -> None:
    raw = b'[{"type":"warning"},{"type":"result","result":"ok","model":"actual"}]'
    assert inspect(harness, raw, "expected") == ("valid", "actual", "mismatch")
    assert inspect(harness, b"Warning: optional feature\n" + raw, "actual") == (
        "valid",
        "actual",
        "match",
    )
    assert inspect_response(harness, raw, raw, "actual")[0] == "unparseable"
    assert (
        inspect(harness, b'[{"type":"result","is_error":true,"result":"failure"}]')[0]
        == "provider-error"
    )
    assert (
        inspect(harness, raw[:-1] + b',{"type":"error","message":"failed"}]')[0] == "provider-error"
    )
    assert inspect(harness, b'[{"type":"result","result":""}]')[0] == "empty"
    assert (
        inspect(harness, b'[{"type":"result","result":"partial","stop_reason":"max_tokens"}]')[0]
        == "incomplete"
    )
    assert inspect(harness, b'[{"type":"tool_use"}]')[0] == "incomplete"


@pytest.mark.parametrize("harness", ["codex", "opencode", "pi"])
def test_stream_terminal_evidence(harness: str) -> None:
    raw = (FIX / f"{harness}.jsonl").read_bytes().rstrip() + b"\n"
    assert inspect(harness, b'{"type":"warning"}\n' + raw)[0] == "valid"
    assert inspect(harness, raw + b'{"type":"error","message":"failed"}')[0] == "provider-error"
    assert inspect(harness, raw + b'{"type":')[0] == "unparseable"
    assert inspect(harness, b'{"type":\n' + raw)[0] == "unparseable"
    assert (
        inspect(
            harness,
            raw.split(
                b'{"type":"'
                + {"codex": b"turn.completed", "opencode": b"step_finish", "pi": b"agent_end"}[
                    harness
                ]
                + b'"'
            )[0],
        )[0]
        == "incomplete"
    )


@pytest.mark.parametrize(
    "harness,raw,status",
    [
        ("agy", b'{"status":"OK","response":"PASS"}', "valid"),
        ("agy", b'{"status":"ERROR","response":"partial"}', "provider-error"),
        ("grok", b'{"text":"partial","stopReason":"length"}', "incomplete"),
        ("grok", b'{"text":"partial","stopReason":"tool_use"}', "incomplete"),
        ("mcode", b'{"status":"failed","output":"partial"}', "provider-error"),
        ("mcode", b'{"output":"partial"}', "incomplete"),
        (
            "codex",
            b'{"type":"item.completed","item":{"type":"command_execution"}}\n{"type":"turn.completed"}',
            "empty",
        ),
        (
            "codex",
            b'{"type":"item.completed","item":{"type":"agent_message","text":"maybe"}}\n{"type":"turn.failed"}',
            "provider-error",
        ),
        (
            "pi",
            b'{"type":"agent_end","messages":[{"role":"assistant","stopReason":"error"}]}',
            "provider-error",
        ),
        (
            "opencode",
            b'{"type":"text","part":{"text":"partial"}}\n{"type":"step_finish","part":{"reason":"tool-calls"}}',
            "incomplete",
        ),
    ],
)
def test_terminal_shapes(harness: str, raw: bytes, status: str) -> None:
    assert inspect(harness, raw)[0] == status


def test_identity_distinguishes_alias_snapshot_provider_and_unknown() -> None:
    raw = (FIX / "claude.json").read_bytes()
    assert inspect("claude", raw, "haiku") == ("valid", "claude-haiku-5-5", "match")
    assert inspect("claude", raw, "claude-haiku-5-5-20261201")[2] == "mismatch"
    assert inspect("claude", raw, "thirdparty/claude-haiku-5-5")[2] == "mismatch"
    assert inspect(
        "claude", b'[{"type":"result","result":"ok","modelUsage":{"one":{},"two":{}}}]', "one"
    )[1:] == (None, "unknown")
    assert inspect("qwen", b'[{"type":"result","result":"requested"}]', "requested")[1:] == (
        None,
        "unknown",
    )
    assert (
        inspect(
            "mcode",
            (FIX / "mcode.json").read_bytes(),
            "minimax/MiniMax-M3.1-Flash-Preview#thinking",
        )[2]
        == "match"
    )


def test_hermes_report() -> None:
    for report, expected in [
        (b'{"failed":true}', "provider-error"),
        (b'{"completed":false}', "incomplete"),
        (b"{", "unparseable"),
        (b'{"failed":true,"failed":false}', "unparseable"),
    ]:
        assert (
            inspect_response("hermes", b"partial", b"partial", "selected", usage_report=report)[0]
            == expected
        )


@pytest.mark.parametrize(
    "session,retry,observed,identity",
    [
        (b"", b"", None, "unknown"),
        (b"", b',"model":"chosen"', "chosen", "match"),
        (b"", b',"model":"other"', "other", "mismatch"),
        (b'{"type":"thread.started","model":"fallback"}\n', b"", "fallback", "mismatch"),
    ],
)
def test_retry_identity_belongs_to_selected_turn(
    session: bytes, retry: bytes, observed: str | None, identity: str
) -> None:
    raw = (
        session
        + b'{"type":"turn.started","model":"chosen"}\n{"type":"turn.failed"}\n'
        + b'{"type":"turn.started"'
        + retry
        + b"}\n"
        + b'{"type":"item.completed","item":{"type":"agent_message","text":"answer"}}\n'
        + b'{"type":"turn.completed"}'
    )
    assert inspect("codex", raw) == ("valid", observed, identity)


@pytest.mark.parametrize(
    "harness,raw",
    [
        ("claude", b'[{"type":"result","result":"ok","is_error":true,"is_error":false}]'),
        ("grok", b'{"text":"ok","model":"other","model":"chosen"}'),
        (
            "codex",
            b'{"type":"item.completed","item":{"type":"agent_message","text":"","text":"ok"}}\n'
            b'{"type":"turn.completed"}',
        ),
    ],
)
def test_ambiguous_fields_are_not_evidence(harness: str, raw: bytes) -> None:
    assert inspect(harness, raw) == ("unparseable", None, "unknown")
