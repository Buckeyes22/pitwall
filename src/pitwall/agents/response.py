"""Inspect provider evidence independently of transport success and usage accounting."""

from __future__ import annotations

import json
import re
from typing import Any

from .harnesses import get_adapter
from .token_usage import without_warnings

# Only explicit aliases from the routing registry and family facts. Never strip
# arbitrary provider prefixes or snapshot suffixes to manufacture a match.
_CLAUDE_ALIASES = {
    "haiku": ("claude-haiku-5.5", "claude-haiku-5-5"),
    "sonnet": ("claude-sonnet-5.5", "claude-sonnet-5-5"),
    "opus": ("claude-opus-5.5", "claude-opus-5-5"),
    "fable": ("claude-fable-5.2", "claude-fable-5-2"),
}
_STREAMS = {
    "codex": ("turn.started", "turn.completed"),
    "opencode": ("step_start", "step_finish"),
    "pi": ("agent_start", "agent_end"),
}
_DOCUMENTS = {"agy": "response", "grok": "text", "mcode": "output"}
_ERROR = re.compile(
    r"^(?:\[API Error:|(?:API[ _-]?)?Error:|Fatal:|Traceback[: (]|RATE_LIMIT:|"
    r"ProviderBusinessError:|HTTP(?:/\d(?:\.\d)?)? [45]\d\d\b|"
    r"Rate limit exceeded\.?$|Rate limit exceeded\. Please try again later\.?$)",
    re.I,
)
_MODEL = re.compile(r"[a-zA-Z0-9_][a-zA-Z0-9._/+:@#-]{0,255}")


def _decode(raw: str | bytes) -> Any:
    def unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        fields = dict(pairs)
        if len(fields) != len(pairs):
            raise ValueError("duplicate response field")
        return fields

    return json.loads(raw, object_pairs_hook=unique_fields)


def _observed(data: dict[str, Any]) -> str | None:
    model = data.get("model", data.get("modelID"))
    provider = data.get("provider", data.get("providerID"))
    if isinstance(model, dict):
        provider = model.get("providerId")
        model = model.get("modelId")
    usage = data.get("modelUsage")
    if model is None and isinstance(usage, dict) and len(usage) == 1:
        model = next(iter(usage))
    if not isinstance(model, str) or not _MODEL.fullmatch(model):
        return None
    if (
        isinstance(provider, str)
        and _MODEL.fullmatch(provider)
        and not model.startswith(provider + "/")
    ):
        return f"{provider}/{model}"
    return model


def _identity(harness: str, requested: str, observed: str | None) -> str:
    if not observed or not requested or requested == f"{harness}-default":
        return "unknown"
    if harness == "claude" and observed in _CLAUDE_ALIASES.get(requested, ()):
        return "match"
    if harness == "mcode":
        requested = requested.partition("#")[0]
    return "match" if requested == observed else "mismatch"


def _outcome(data: dict[str, Any]) -> str | None:
    if (
        data.get("type") in ("error", "turn.failed", "response.failed")
        or data.get("error")
        or data.get("is_error") is True
        or data.get("failed") is True
        or data.get("success") is False
        or str(data.get("subtype", "")).startswith("error")
        or str(data.get("status", "")).lower() in ("error", "failed", "failure")
    ):
        return "provider-error"
    if (
        data.get("completed") is False
        or data.get("truncated") is True
        or str(data.get("status", "")).lower() in ("incomplete", "cancelled", "aborted", "running")
    ):
        return "incomplete"
    stop = data.get(
        "stopReason", data.get("stop_reason", data.get("finish_reason", data.get("reason")))
    )
    if stop in ("error", "failed", "refusal", "content_filter"):
        return "provider-error"
    if stop in (
        "length",
        "max_tokens",
        "max_output_tokens",
        "tool_use",
        "tool_calls",
        "tool-calls",
        "toolUse",
        "aborted",
        "cancelled",
        "pause_turn",
    ):
        return "incomplete"
    return None


def _stream(harness: str, events: list[dict[str, Any]]) -> tuple[str, str | None]:
    start, end = _STREAMS[harness]
    session_model = None
    model = None
    text = False
    done = False
    outcome = None
    for event in events:
        kind = event.get("type")
        if not isinstance(kind, str):
            return _outcome(event) or "unparseable", model
        if kind == "warning":
            continue
        if (harness == "codex" and kind == "thread.started") or (
            harness == "pi" and kind == "session"
        ):
            session_model = model = _observed(event)
        if kind == start or (harness == "pi" and kind == "turn_start"):
            # A retry may inherit explicit session metadata, never a previous turn's model.
            model = _observed(event) or session_model
            text = done = False
            outcome = None
        if kind not in ("agent_settled", "auto_retry_end") and kind != end:
            done = False
        if error := _outcome(event):
            outcome = error
        if kind == end:
            model = _observed(event) or model
            done = True
        if harness == "codex" and kind == "item.completed":
            item = event.get("item")
            if not isinstance(item, dict):
                return "unparseable", model
            text = item.get("type") == "agent_message" and _nonempty(item.get("text"))
        elif harness == "opencode" and kind in ("text", "step_finish"):
            part = event.get("part")
            if not isinstance(part, dict):
                return "unparseable", model
            if kind == "text":
                text = text or _nonempty(part.get("text"))
            else:
                model = _observed(part) or model
                outcome = _outcome(part) or outcome
        elif harness == "pi" and kind in ("message_end", "turn_end", "agent_end"):
            message = event.get("message")
            messages = event.get("messages")
            if isinstance(messages, list) and messages:
                message = messages[-1]
            if isinstance(message, dict) and message.get("role") == "assistant":
                model = _observed(message) or model
                outcome = _outcome(message) or outcome
                content = message.get("content")
                if isinstance(content, list):
                    text = any(
                        isinstance(piece, dict)
                        and piece.get("type") == "text"
                        and _nonempty(piece.get("text"))
                        for piece in content
                    )
    if outcome:
        return outcome, model
    if not done:
        return "incomplete", model
    return ("valid" if text else "empty"), model


def _nonempty(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _structured(harness: str, value: Any) -> tuple[str, str | None]:
    if isinstance(value, dict) and (error := _outcome(value)):
        return error, _observed(value)
    if harness in ("claude", "qwen"):
        if not isinstance(value, list) or not all(isinstance(x, dict) for x in value):
            return "unparseable", None
        if not value:
            return "empty", None
        record = value[-1]
        field = "result"
        if record.get("type") != "result" and not _outcome(record):
            return "incomplete", None
    elif harness in _DOCUMENTS and isinstance(value, dict):
        record = value
        field = _DOCUMENTS[harness]
    else:
        return "unparseable", None
    model = _observed(record)
    if problem := _outcome(record):
        return problem, model
    if "is_error" in record and not isinstance(record["is_error"], bool):
        return "unparseable", model
    if harness == "agy" and record.get("status") not in (None, "OK", "SUCCESS"):
        return "incomplete", model
    if harness == "mcode" and record.get("status") != "succeeded":
        return "incomplete", model
    if field not in record or not isinstance(record[field], str):
        return "unparseable", model
    text = record[field].strip()
    if harness == "qwen" and text.startswith("[API Error:"):
        return "provider-error", model
    return ("valid" if text else "empty"), model


def _inspect(
    harness: str, raw: bytes, answer: bytes, report: bytes | None
) -> tuple[str, str | None]:
    model = None
    if harness == "hermes" and report:
        data = _decode(report)
        if not isinstance(data, dict):
            return "unparseable", None
        model = _observed(data)
        if failure := _outcome(data):
            return failure, model
    text = without_warnings(raw).decode().strip()
    if not text:
        return "empty", model
    if "\x00" in text:
        return "unparseable", model
    last = text.rsplit("\n", 1)[-1].strip()
    if _ERROR.match(last) or text.startswith("Traceback"):
        return "provider-error", model
    if not text.startswith(("{", "[")):
        if last.startswith(("{", "[")):
            terminal = _decode(last)
            if isinstance(terminal, dict) and (error := _outcome(terminal)):
                return error, model
            # Don't let log lines hide an unparsed envelope in raw fallback.
            return "unparseable", model
        return ("valid" if answer.strip() else "empty"), model
    if harness in _STREAMS:
        events = [_decode(line) for line in text.splitlines() if line.strip()]
        if not all(isinstance(event, dict) for event in events):
            return "unparseable", None
        status, model = _stream(harness, events)
    else:
        status, model = _structured(harness, _decode(text))
    if status == "valid":
        parsed = get_adapter(harness).parse_output(raw)
        if not parsed.answer.strip() or parsed.answer.strip() != answer.strip():
            return "unparseable", model
    return status, model


def inspect_response(
    harness: str, raw: bytes, answer: bytes, requested: str, *, usage_report: bytes | None = None
) -> tuple[str, str | None, str]:
    """Check the selected answer against provider output, retaining reported identity."""
    try:
        status, model = _inspect(harness, raw, answer, usage_report)
    except ValueError, RecursionError, OverflowError:
        return "unparseable", None, "unknown"
    return status, model, _identity(harness, requested, model)
