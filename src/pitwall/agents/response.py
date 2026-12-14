"""Inspect provider evidence independently of transport success and usage accounting."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from .harnesses.base import (
    JsonByteSpan,
    ascii_strip_bounds,
    iter_json_line_bounds,
    parts_match_answer,
    resolve_json_value,
    scan_json_with_spans,
    span_is_nonempty,
    span_startswith,
    span_stripped_prefix,
    trim_warnings_bounds,
    validate_utf8_chunks,
)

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
_ERROR_SAMPLE_BYTES = 128


def _decode(raw: bytes) -> tuple[Any, dict[str, JsonByteSpan]]:
    return scan_json_with_spans(raw, 0, len(raw), check_duplicates=True)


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


def _outcome(data: dict[str, Any], spans: Mapping[str, JsonByteSpan] | None = None) -> str | None:
    subtype = data.get("subtype")
    resolved_subtype = resolve_json_value(subtype, spans) if spans else None
    subtype_is_error = (
        span_startswith(resolved_subtype, "error")
        if resolved_subtype is not None
        else str(subtype if subtype is not None else "").startswith("error")
    )
    if (
        data.get("type") in ("error", "turn.failed", "response.failed")
        or data.get("error")
        or data.get("is_error") is True
        or data.get("failed") is True
        or data.get("success") is False
        or subtype_is_error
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


def _nonempty(value: object, spans: dict[str, JsonByteSpan]) -> bool:
    resolved = resolve_json_value(value, spans)
    return resolved is not None and span_is_nonempty(resolved)


def _stream_inspect(
    harness: str, raw: bytes, start: int, end: int
) -> tuple[str, str | None, list[str | JsonByteSpan]]:
    start_kind, end_kind = _STREAMS[harness]
    session_model = None
    model = None
    text = False
    done = False
    outcome = None
    codex_last_text: str | JsonByteSpan | None = None
    opencode_parts: list[str | JsonByteSpan] = []
    pi_parts: list[str | JsonByteSpan] = []

    for ls, le in iter_json_line_bounds(raw, start, end):
        event, spans = scan_json_with_spans(raw, ls, le, check_duplicates=True)
        if not isinstance(event, dict):
            return "unparseable", None, []
        kind = event.get("type")
        if not isinstance(kind, str):
            return _outcome(event, spans) or "unparseable", model, []
        if kind == "warning":
            continue
        if (harness == "codex" and kind == "thread.started") or (
            harness == "pi" and kind == "session"
        ):
            session_model = model = _observed(event)
        if kind == start_kind or (harness == "pi" and kind == "turn_start"):
            # A retry may inherit explicit session metadata, never a previous turn's model.
            model = _observed(event) or session_model
            text = done = False
            outcome = None
        if kind not in ("agent_settled", "auto_retry_end") and kind != end_kind:
            done = False
        if error := _outcome(event, spans):
            outcome = error
        if kind == end_kind:
            model = _observed(event) or model
            done = True
        if harness == "codex" and kind == "item.completed":
            item = event.get("item")
            if not isinstance(item, dict):
                return "unparseable", model, []
            is_agent_msg = item.get("type") == "agent_message"
            resolved = resolve_json_value(item.get("text"), spans) if is_agent_msg else None
            if is_agent_msg and resolved is not None:
                codex_last_text = resolved
            text = is_agent_msg and resolved is not None and span_is_nonempty(resolved)
        elif harness == "opencode" and kind in ("text", "step_finish"):
            part = event.get("part")
            if not isinstance(part, dict):
                return "unparseable", model, []
            if kind == "text":
                resolved = resolve_json_value(part.get("text"), spans)
                if resolved is not None:
                    opencode_parts.append(resolved)
                    text = text or span_is_nonempty(resolved)
            else:
                model = _observed(part) or model
                outcome = _outcome(part, spans) or outcome
        elif harness == "pi" and kind in ("message_end", "turn_end", "agent_end"):
            message = event.get("message")
            messages = event.get("messages")
            if isinstance(messages, list) and messages:
                message = messages[-1]
            if isinstance(message, dict) and message.get("role") == "assistant":
                model = _observed(message) or model
                outcome = _outcome(message, spans) or outcome
                content = message.get("content")
                if isinstance(content, list):
                    text = any(
                        isinstance(piece, dict)
                        and piece.get("type") == "text"
                        and _nonempty(piece.get("text"), spans)
                        for piece in content
                    )
            if kind == "message_end":
                msg_end = event.get("message")
                if isinstance(msg_end, dict) and msg_end.get("role") == "assistant":
                    end_content = msg_end.get("content")
                    if isinstance(end_content, list):
                        current_parts: list[str | JsonByteSpan] = []
                        for piece in end_content:
                            if isinstance(piece, dict) and piece.get("type") == "text":
                                resolved = resolve_json_value(piece.get("text"), spans)
                                if resolved is not None:
                                    current_parts.append(resolved)
                        pi_parts = current_parts

    if outcome:
        return outcome, model, []
    if not done:
        return "incomplete", model, []
    if not text:
        return "empty", model, []
    if harness == "codex":
        return "valid", model, [codex_last_text] if codex_last_text is not None else []
    if harness == "opencode":
        return "valid", model, opencode_parts
    return "valid", model, pi_parts


def _structured(
    harness: str, value: Any, spans: dict[str, JsonByteSpan]
) -> tuple[str, str | None, str | JsonByteSpan | None]:
    if isinstance(value, dict) and (error := _outcome(value, spans)):
        return error, _observed(value), None
    if harness in ("claude", "qwen"):
        if not isinstance(value, list) or not all(isinstance(x, dict) for x in value):
            return "unparseable", None, None
        if not value:
            return "empty", None, None
        record = value[-1]
        field = "result"
        if record.get("type") != "result" and not _outcome(record, spans):
            return "incomplete", None, None
    elif harness in _DOCUMENTS and isinstance(value, dict):
        record = value
        field = _DOCUMENTS[harness]
    else:
        return "unparseable", None, None
    model = _observed(record)
    if problem := _outcome(record, spans):
        return problem, model, None
    if "is_error" in record and not isinstance(record["is_error"], bool):
        return "unparseable", model, None
    if harness == "agy" and record.get("status") not in (None, "OK", "SUCCESS"):
        return "incomplete", model, None
    if harness == "mcode" and record.get("status") != "succeeded":
        return "incomplete", model, None
    if field not in record:
        return "unparseable", model, None
    resolved = resolve_json_value(record[field], spans)
    if resolved is None:
        return "unparseable", model, None
    if harness == "qwen" and span_stripped_prefix(resolved, 11).startswith("[API Error:"):
        return "provider-error", model, None
    if not span_is_nonempty(resolved):
        return "empty", model, None
    return "valid", model, resolved


def _last_line_bounds(raw: bytes, start: int, end: int) -> tuple[int, int]:
    nl = raw.rfind(b"\n", start, end)
    ls = start if nl == -1 else nl + 1
    ls, le = ascii_strip_bounds(raw, ls, end)
    while ls < le and raw[ls] >= 0x80:
        if (raw[ls] & 0xC0) == 0x80:
            raise ValueError("invalid UTF-8 sequence")
        char_end = ls + 1
        limit = min(le, ls + 4)
        while char_end < limit and (raw[char_end] & 0xC0) == 0x80:
            char_end += 1
        if char_end < le and (raw[char_end] & 0xC0) == 0x80:
            raise ValueError("invalid UTF-8 sequence")
        if raw[ls:char_end].decode("utf-8").isspace():
            ls, le = ascii_strip_bounds(raw, char_end, le)
        else:
            break
    return ls, le


def _matches_error_line(raw: bytes, ls: int, le: int) -> bool:
    if ls >= le:
        return False
    cut = min(le, ls + _ERROR_SAMPLE_BYTES)
    if cut < le:
        while cut > ls and (raw[cut] & 0xC0) == 0x80:
            cut -= 1
    sample = raw[ls:cut].decode("utf-8")
    if cut < le:
        sample += "x"
    return bool(_ERROR.match(sample))


def _inspect(
    harness: str, raw: bytes, answer: bytes, report: bytes | None
) -> tuple[str, str | None]:
    model = None
    if harness == "hermes" and report:
        data, report_spans = _decode(report)
        if not isinstance(data, dict):
            return "unparseable", None
        model = _observed(data)
        if failure := _outcome(data, report_spans):
            return failure, model
    start, end = trim_warnings_bounds(raw, strip_unicode_ws=True)
    if start >= end:
        return "empty", model
    if raw.find(b"\x00", start, end) != -1:
        validate_utf8_chunks(raw, start, end)
        return "unparseable", model

    ls, le = _last_line_bounds(raw, start, end)
    is_json_start = raw[start : start + 1] in (b"{", b"[")
    if not is_json_start:
        validate_utf8_chunks(raw, start, end)
        if _matches_error_line(raw, ls, le) or raw[start : start + 9] == b"Traceback":
            return "provider-error", model
        if raw[ls : ls + 1] in (b"{", b"["):
            terminal, terminal_spans = scan_json_with_spans(raw, ls, le, check_duplicates=True)
            if isinstance(terminal, dict) and (error := _outcome(terminal, terminal_spans)):
                return error, model
            # Don't let log lines hide an unparsed envelope in raw fallback.
            return "unparseable", model
        return ("valid" if answer and not answer.isspace() else "empty"), model

    if ls > start and _matches_error_line(raw, ls, le):
        validate_utf8_chunks(raw, start, end)
        return "provider-error", model

    if harness in _STREAMS:
        status, model, parts = _stream_inspect(harness, raw, start, end)
        if status == "valid" and not parts_match_answer(
            parts, answer, join_newline=(harness == "opencode")
        ):
            return "unparseable", model
        return status, model

    value, spans = scan_json_with_spans(raw, start, end, check_duplicates=True)
    status, model, resolved = _structured(harness, value, spans)
    del value
    if status == "valid" and (resolved is None or not parts_match_answer([resolved], answer)):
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
