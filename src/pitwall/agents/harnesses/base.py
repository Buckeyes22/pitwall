"""Typed harness-adapter contract."""

from __future__ import annotations

import codecs
import hashlib
import json
import math
import os
import re
import shutil
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pitwall.agents.errors import UsageError
from pitwall.agents.token_usage import ParsedOutput, TokenUsage, as_int

#: Largest prompt an adapter may place in argv. Linux caps one argument at
#: MAX_ARG_STRLEN (128 KiB); the margin leaves room for the flag around it.
ARGV_PROMPT_LIMIT_BYTES = 120 * 1024

_MODEL_FLAGS = ("-m", "--model")

_SECRET_VALUE = re.compile(
    r"""(?:
        (?:sk|pk|rk)-[A-Za-z0-9_-]{16,}
      | gh[pousr]_[A-Za-z0-9]{20,}
      | github_pat_[A-Za-z0-9_]{20,}
      | xox[abprs]-[A-Za-z0-9-]{10,}
      | xai-[A-Za-z0-9]{20,}
      | hf_[A-Za-z0-9]{20,}
      | AKIA[0-9A-Z]{16}
      | AIza[0-9A-Za-z_-]{30,}
      | eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}
    )""",
    re.VERBOSE,
)
_AUTH_SCHEME = re.compile(r"\b(?:Bearer|Basic)\s+\S{12,}", re.IGNORECASE)
_OPAQUE_TOKEN = re.compile(r"[A-Za-z0-9_+=-]{32,}")


def parse_duration_seconds(raw: str) -> float:
    """Seconds in ``raw`` (a number with an optional s/m/h/d suffix).

    Raises ValueError unless the result is finite and positive.
    """
    multipliers = {"s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0}
    suffix = raw[-1:].lower()
    seconds = float(raw[:-1]) * multipliers[suffix] if suffix in multipliers else float(raw)
    if not math.isfinite(seconds) or seconds <= 0:
        raise ValueError(f"not a positive finite duration: {raw!r}")
    return seconds


def _looks_secret(value: str) -> bool:
    if _SECRET_VALUE.search(value) or _AUTH_SCHEME.search(value):
        return True
    return (
        _OPAQUE_TOKEN.fullmatch(value) is not None
        and any(character.isdigit() for character in value)
        and any(character.isalpha() for character in value)
    )


@dataclass(slots=True)
class ParsedRequest:
    source: str
    model: str
    extra_args: list[str]
    has_model_override: bool = False
    adapter_data: dict[str, str] = field(default_factory=dict)


@dataclass(slots=True)
class PreparedCommand:
    argv: list[str]
    env: dict[str, str]
    stdin: bytes | None
    sanitized_args: list[str]


class HarnessAdapter:
    """Translate dispatches for harnesses using stdin, argv, or file prompt delivery."""

    harness_id = ""
    prompt_delivery = "stdin"
    #: True for a harness that always prints its answer: exit 0 with nothing on stdout
    #: (or only whitespace) means it did no work, and dispatch records exit 77 instead.
    empty_stdout_is_failure = False
    binary_override_env: str | None = None
    preflight_binary = True
    missing_binary_ledger = "none"
    start_ledger_before_prompt = False
    # True when the harness takes the model as a leading positional argument
    # (``<model> <prompt-source>``); ``runs resume` must re-emit it. False for
    # harnesses whose model arrives through a replayed flag or their own config.
    model_positional = False
    # How a custom OpenAI-compatible endpoint reaches this harness:
    # "none" (model-bound vendor CLI), "env" (per-process variables), or
    # "config-sync" (the harness reads its own config file; see profiles sync).
    endpoint_delivery = "none"
    # Effort values a workflow task may request (a literal, so the release
    # inventory can read it). None: the harness has no effort control, so
    # workflow validation rejects any effort. Empty: the control exists but its
    # values are not enumerable here.
    effort_values: tuple[str, ...] | None = None
    # True for vendor CLIs that serve only their registered models: a workflow
    # task naming another model is rejected.
    model_bound = False
    # File-delivery adapters normally read the caller's own prompt file. True
    # copies the prompt into the dispatch's private run directory (mode 0600)
    # for every dispatch and removes it when the run ends.
    private_prompt_file = False
    # How dispatch reads the harness's answer and usage: "text" passes stdout through;
    # "json" parses machine-readable stdout back into the answer; "usage-file" reads a
    # report written beside stdout.
    output_mode = "text"

    def parse_output(self, raw: bytes) -> ParsedOutput:
        """Answer text and token usage from the harness's raw stdout (json mode)."""
        return ParsedOutput(raw, None)

    def parse_usage_file(self, data: Any) -> TokenUsage | None:
        """Token usage from the harness's own report file (usage-file mode)."""
        del data
        return None

    def detect_soft_denial(self, exit_code: int, stderr_tail: bytes) -> str | None:
        """A reason when the harness exited 0 without doing the work; None otherwise.

        Dispatch calls this after a zero-exit run with the tail of the child's
        stderr; a non-None reason converts the run to exit 77 (EX_NOPERM).
        """
        del exit_code, stderr_tail
        return None

    @property
    def supported_efforts(self) -> frozenset[str] | None:
        """Effort values a workflow task may request; None when there is no control."""
        return None if self.effort_values is None else frozenset(self.effort_values)

    def workflow_args(self, model: str, effort: str | None, prompt_path: Path) -> list[str]:
        """Shim arguments (after the harness name) for one workflow task."""
        raise NotImplementedError(f"{self.harness_id} does not implement workflow_args")

    def endpoint_argv(self, name: str, entry: Mapping[str, Any]) -> list[str]:
        """Extra harness arguments for an endpoint route (e.g. a harness selector)."""
        del name, entry
        return []

    def endpoint_environment_extras(
        self, entry: Mapping[str, Any], env_updates: Mapping[str, str]
    ) -> dict[str, str]:
        """Variables derived from the registry-mapped endpoint variables."""
        del entry, env_updates
        return {}

    def endpoint_sync_status(
        self,
        name: str,
        entry: Mapping[str, Any],
        env: Mapping[str, str],
        home: Path,
    ) -> str:
        """Whether a route's endpoint is materialized in this harness's own config.

        Returns "not-required" for env/none delivery; config-sync adapters return
        "synced", "missing", or "stale".
        """
        del name, entry, env, home
        return "not-required"

    def endpoint_sync_commands(
        self,
        entries: Mapping[str, Mapping[str, Any]],
        env: Mapping[str, str],
        home: Path,
    ) -> list[list[str]]:
        """argv commands that materialize entries; ``{env:VAR}`` is applied later."""
        del entries, env, home
        return []

    def plan_endpoint_sync(
        self,
        entries: Mapping[str, Mapping[str, Any]],
        env: Mapping[str, str],
        home: Path,
    ) -> tuple[Path, str, str] | list[tuple[Path, str, str]]:
        """Return (config path, current text, text after materializing ``entries``)."""
        raise NotImplementedError(f"{self.harness_id} does not support profiles sync")

    def usage(self) -> str:
        raise NotImplementedError

    def parse(self, argv: list[str], env: Mapping[str, str], home: Path) -> ParsedRequest:
        raise NotImplementedError

    def resolve_binary(self, env: Mapping[str, str], home: Path) -> str | None:
        raise NotImplementedError

    def missing_binary_message(self) -> str:
        raise NotImplementedError

    def preflight(
        self,
        request: ParsedRequest,
        binary: str,
        env: Mapping[str, str],
    ) -> dict[str, str]:
        return {}

    def prepare(
        self,
        request: ParsedRequest,
        binary: str,
        prompt: bytes,
        env: Mapping[str, str],
        preflight_data: Mapping[str, str],
    ) -> PreparedCommand:
        raise NotImplementedError

    @staticmethod
    def parse_model_flag(arguments: list[str], default: str) -> tuple[str, bool]:
        """Return the model named by ``-m X``, ``--model X``, ``--model=X`` or ``-m=X``.

        The last occurrence wins. The flag reports whether the caller overrode
        ``default``.
        """
        model, overridden = default, False
        previous = ""
        for argument in arguments:
            if previous in _MODEL_FLAGS:
                model, overridden = argument, True
            else:
                for flag in _MODEL_FLAGS:
                    if argument.startswith(f"{flag}="):
                        model, overridden = argument.removeprefix(f"{flag}="), True
            previous = argument
        return model, overridden

    def check_prompt_size(self, prompt: bytes) -> None:
        """Refuse a prompt an argv-delivering harness cannot receive in one argument."""
        if self.prompt_delivery == "argv" and len(prompt) > ARGV_PROMPT_LIMIT_BYTES:
            raise UsageError(
                f"{self.harness_id}-shim: prompt is {len(prompt)} bytes; {self.harness_id} takes "
                f"its prompt as a command-line argument, which is limited to "
                f"{ARGV_PROMPT_LIMIT_BYTES} bytes"
            )

    def argv_prompt_text(self, prompt: bytes) -> str:
        """Prompt text for argv delivery, after the size check."""
        self.check_prompt_size(prompt)
        return self.prompt_text(prompt)

    @staticmethod
    def require_args(argv: list[str], count: int, usage: str) -> None:
        if len(argv) < count:
            raise UsageError(usage)

    @staticmethod
    def which(command: str, env: Mapping[str, str]) -> str | None:
        return shutil.which(command, path=env.get("PATH"))

    @staticmethod
    def unrestricted(env: Mapping[str, str]) -> bool:
        """Bypass the child CLI's sandbox and approvals only on an explicit opt-in."""
        return env.get("PITWALL_AGENTS_UNRESTRICTED") == "1"

    def policy_profile(
        self,
        env: Mapping[str, str],
        preflight_data: Mapping[str, str] | None = None,
    ) -> str:
        """Which sandbox/approval policy the child CLI actually runs under.

        `unrestricted` means the shim suppressed the CLI's own prompting;
        `cli-policy` means the CLI keeps enforcing whatever it enforces. An
        adapter whose bypass depends on preflight discovery overrides this.
        """
        return "unrestricted" if self.unrestricted(env) else "cli-policy"

    @staticmethod
    def prompt_text(prompt: bytes) -> str:
        # Bash command substitution strips every trailing newline. Decode with
        # replacement so malformed prompt bytes cannot crash lifecycle cleanup.
        return prompt.rstrip(b"\n").decode("utf-8", errors="replace")

    @staticmethod
    def sanitize_args(arguments: list[str]) -> list[str]:
        sensitive_names = ("api-key", "apikey", "token", "secret", "password", "authorization")
        sanitized: list[str] = []
        redact_next = False
        for argument in arguments:
            lowered = argument.lower()
            if redact_next:
                sanitized.append("<redacted>")
                redact_next = False
                continue
            if argument.startswith("-") and any(name in lowered for name in sensitive_names):
                if "=" in argument:
                    sanitized.append(argument.split("=", 1)[0] + "=<redacted>")
                else:
                    sanitized.append(argument)
                    redact_next = True
                continue
            if argument.startswith("--") and "=" in argument:
                flag, value = argument.split("=", 1)
                sanitized.append(f"{flag}=<redacted>" if _looks_secret(value) else argument)
                continue
            sanitized.append("<redacted>" if _looks_secret(argument) else argument)
        return sanitized


_ASCII_WS_BYTES = frozenset(b" \t\n\r\x0b\x0c")
_LEADING_ASCII_WS = re.compile(rb"[\t\n\x0b\x0c\r ]*")
_NON_EOL_RE = re.compile(rb"[^\r\n]+")
_LARGE_JSON_BYTES = 64 * 1024
_LARGE_STRING_BYTES = 4096
_UTF8_CHUNK_BYTES = 64 * 1024


@dataclass(frozen=True, slots=True)
class JsonByteSpan:
    """Reference to a large JSON string literal inside an existing bytes buffer."""

    raw: bytes
    start: int
    end: int
    has_escape: bool


def _unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate response field")
    return fields


def _skip_ascii_ws(raw: bytes, pos: int, end: int) -> int:
    match = _LEADING_ASCII_WS.match(raw, pos, end)
    return match.end() if match is not None else pos


def ascii_strip_bounds(raw: bytes, start: int = 0, end: int | None = None) -> tuple[int, int]:
    """Return ``(start, end)`` bounds stripped of ASCII whitespace without copying."""
    stop = len(raw) if end is None else end
    pos = _skip_ascii_ws(raw, start, stop)
    while stop > pos and raw[stop - 1] in _ASCII_WS_BYTES:
        stop -= 1
    return pos, stop


def _utf8_char_end(raw: bytes, pos: int, end: int) -> int:
    if (raw[pos] & 0xC0) == 0x80:
        raise ValueError("invalid UTF-8 sequence")
    char_end = pos + 1
    limit = min(pos + 4, end)
    while char_end < limit and (raw[char_end] & 0xC0) == 0x80:
        char_end += 1
    if char_end < end and (raw[char_end] & 0xC0) == 0x80:
        raise ValueError("invalid UTF-8 sequence")
    return char_end


def _utf8_char_start(raw: bytes, pos: int, end: int) -> int:
    char_start = end - 1
    floor = max(pos, end - 4)
    while char_start > floor and (raw[char_start] & 0xC0) == 0x80:
        char_start -= 1
    if (raw[char_start] & 0xC0) == 0x80:
        raise ValueError("invalid UTF-8 sequence")
    return char_start


def trim_warnings_bounds(raw: bytes, *, strip_unicode_ws: bool = False) -> tuple[int, int]:
    """Return ``(start, end)`` bounds matching ``without_warnings(raw)`` + strip without copying."""
    end = len(raw)
    pos = 3 if raw.startswith(b"\xef\xbb\xbf") else 0
    pos = _skip_ascii_ws(raw, pos, end)
    while pos + 8 <= end and raw[pos : pos + 8].lower() == b"warning:":
        nl = raw.find(b"\n", pos, end)
        if nl == -1:
            return 0, 0
        pos = _skip_ascii_ws(raw, nl + 1, end)
    while end > pos and raw[end - 1] in _ASCII_WS_BYTES:
        end -= 1
    if strip_unicode_ws and pos < end:
        while pos < end and raw[pos] >= 0x80:
            char_end = _utf8_char_end(raw, pos, end)
            if raw[pos:char_end].decode("utf-8").isspace():
                pos = _skip_ascii_ws(raw, char_end, end)
            else:
                break
        while end > pos and raw[end - 1] >= 0x80:
            char_start = _utf8_char_start(raw, pos, end)
            if raw[char_start:end].decode("utf-8").isspace():
                end = char_start
                while end > pos and raw[end - 1] in _ASCII_WS_BYTES:
                    end -= 1
            else:
                break
    return pos, end


def validate_utf8_chunks(raw: bytes, start: int, end: int) -> None:
    """Validate UTF-8 in bounded 64 KiB chunks without materializing a whole-buffer str."""
    decoder = codecs.getincrementaldecoder("utf-8")("strict")
    view = memoryview(raw)
    for pos in range(start, end, _UTF8_CHUNK_BYTES):
        decoder.decode(view[pos : min(pos + _UTF8_CHUNK_BYTES, end)], final=False)
    decoder.decode(b"", final=True)


def _is_high_surrogate_hex(raw: bytes, hex_start: int) -> bool:
    if hex_start + 4 > len(raw):
        return False
    b0 = raw[hex_start]
    b1 = raw[hex_start + 1]
    return b0 in (ord("d"), ord("D")) and b1 in (
        ord("8"),
        ord("9"),
        ord("a"),
        ord("A"),
        ord("b"),
        ord("B"),
    )


def iter_unescaped_str_chunks(
    raw: bytes, start: int, end: int, chunk_size: int = _UTF8_CHUNK_BYTES
) -> Iterator[str]:
    """Yield decoded ``str`` chunks for the interior of a JSON string literal."""
    if chunk_size <= 0:
        raise ValueError("chunk_size must be positive")
    pos = start
    while pos < end:
        nxt = min(pos + chunk_size, end)
        if nxt < end:
            while nxt > pos and (raw[nxt] & 0xC0) == 0x80:
                nxt -= 1
            if nxt == pos:
                # Backing off past a multi-byte character can reach pos only when
                # chunk_size < 4 on a valid 4-byte lead, or when bytes are invalid UTF-8.
                if chunk_size < 4 and (raw[pos] & 0xC0) == 0xC0:
                    nxt = _utf8_char_end(raw, pos, end)
                else:
                    raise ValueError("invalid UTF-8 sequence in JSON string")
            k = nxt
            while k > pos and raw[k - 1] == 0x5C:
                k -= 1
            if (nxt - k) % 2 == 1:
                if raw[nxt : nxt + 1] == b"u":
                    u_pos = nxt - 1
                    nxt = min(nxt + 5, end)
                    if (
                        _is_high_surrogate_hex(raw, u_pos + 2)
                        and nxt + 6 <= end
                        and raw[nxt : nxt + 2] == b"\\u"
                    ):
                        nxt += 6
                else:
                    nxt += 1
                    limit = min(nxt + 3, end)
                    while nxt < limit and (raw[nxt] & 0xC0) == 0x80:
                        nxt += 1
                    if nxt < end and (raw[nxt] & 0xC0) == 0x80:
                        raise ValueError("invalid UTF-8 sequence in JSON string")
            else:
                for offset in (2, 3, 4, 5, 6):
                    u_pos = nxt - offset
                    if u_pos >= pos and raw[u_pos : u_pos + 2] == b"\\u":
                        bk = u_pos
                        while bk > pos and raw[bk - 1] == 0x5C:
                            bk -= 1
                        if (u_pos - bk) % 2 == 0:
                            nxt = min(u_pos + 6, end)
                            if (
                                _is_high_surrogate_hex(raw, u_pos + 2)
                                and nxt + 6 <= end
                                and raw[nxt : nxt + 2] == b"\\u"
                            ):
                                nxt += 6
                            break
        yield json.loads(b'"' + raw[pos:nxt] + b'"')
        pos = nxt


def _validate_and_hash_span(raw: bytes, start: int, end: int, *, digest: bool) -> str | None:
    hasher = hashlib.sha256() if digest else None
    for chunk in iter_unescaped_str_chunks(raw, start, end):
        if hasher is not None:
            hasher.update(chunk.encode("utf-8", errors="surrogatepass"))
    return hasher.hexdigest() if hasher is not None else None


def scan_json_with_spans(
    raw: bytes,
    start: int,
    end: int,
    *,
    check_duplicates: bool = False,
) -> tuple[Any, dict[str, JsonByteSpan]]:
    """Parse ``raw[start:end]`` while keeping large string literals as byte spans."""
    hook = _unique_fields if check_duplicates else None
    if end - start <= _LARGE_JSON_BYTES:
        return json.loads(raw[start:end], object_pairs_hook=hook), {}

    marker_prefix = f" __PW SPAN {os.urandom(8).hex()} "
    key_prefix = f" __PW KEY {os.urandom(8).hex()} "
    chunks: list[bytes] = []
    spans: dict[str, JsonByteSpan] = {}
    pos = start
    while pos < end:
        q = raw.find(b'"', pos, end)
        if q == -1:
            chunks.append(raw[pos:end])
            break
        chunks.append(raw[pos : q + 1])
        str_start = q + 1
        search_pos = str_start
        while True:
            cq = raw.find(b'"', search_pos, end)
            if cq == -1:
                raise ValueError("unterminated JSON string")
            bs = cq - 1
            while bs >= str_start and raw[bs] == 0x5C:
                bs -= 1
            if (cq - 1 - bs) % 2 == 0:
                str_end = cq
                break
            search_pos = cq + 1

        if str_end - str_start <= _LARGE_STRING_BYTES:
            chunks.append(raw[str_start : str_end + 1])
        else:
            after = _skip_ascii_ws(raw, str_end + 1, end)
            is_key = after < end and raw[after] == 0x3A
            key_digest = _validate_and_hash_span(raw, str_start, str_end, digest=is_key)
            if is_key:
                token = f"{key_prefix}{key_digest}__"
            else:
                has_escape = raw.find(b"\\", str_start, str_end) != -1
                token = f"{marker_prefix}{len(spans)}__"
                spans[token] = JsonByteSpan(raw, str_start, str_end, has_escape)
            chunks.append(token.encode("ascii") + b'"')
        pos = str_end + 1

    skeleton = b"".join(chunks)
    del chunks
    return json.loads(skeleton, object_pairs_hook=hook), spans


def parse_json_document_with_spans(raw: bytes) -> tuple[Any | None, dict[str, JsonByteSpan]]:
    """Bounded replacement for ``json_document(raw)`` returning ``(doc, spans)``."""
    start, end = trim_warnings_bounds(raw)
    if start >= end:
        return None, {}
    try:
        return scan_json_with_spans(raw, start, end, check_duplicates=False)
    except ValueError, RecursionError:
        return None, {}


def _is_unicode_blank_line(raw: bytes, ls: int, le: int) -> bool:
    pos = _skip_ascii_ws(raw, ls, le)
    if pos >= le:
        return True
    if raw[pos] in (0x7B, 0x5B):  # '{' or '[' fast path
        return False
    while pos < le:
        byte = raw[pos]
        if byte < 0x80:
            if byte in _ASCII_WS_BYTES or 0x1C <= byte <= 0x1F:
                pos += 1
                continue
            return False
        if (byte & 0xC0) == 0x80:
            return False
        char_end = pos + 1
        limit = min(pos + 4, le)
        while char_end < limit and (raw[char_end] & 0xC0) == 0x80:
            char_end += 1
        if char_end < le and (raw[char_end] & 0xC0) == 0x80:
            return False
        try:
            ch = raw[pos:char_end].decode("utf-8")
        except UnicodeDecodeError:
            return False
        if ch.isspace() or ch == "\ufeff":
            pos = char_end
            continue
        return False
    return True


def iter_json_line_bounds(
    raw: bytes, start: int = 0, end: int | None = None
) -> Iterator[tuple[int, int]]:
    """Yield ``(line_start, line_end)`` for non-blank lines without copying ``raw``."""
    stop = len(raw) if end is None else end
    for match in _NON_EOL_RE.finditer(raw, start, stop):
        ls, le = match.start(), match.end()
        if not _is_unicode_blank_line(raw, ls, le):
            yield ls, le


def resolve_json_value(value: Any, spans: Mapping[str, JsonByteSpan]) -> str | JsonByteSpan | None:
    """Resolve a JSON string field to either a ``str`` or a ``JsonByteSpan``."""
    if not isinstance(value, str):
        return None
    return spans.get(value, value)


def decode_json_span(span: JsonByteSpan) -> str:
    """Decode a ``JsonByteSpan`` into a Python ``str``."""
    if not span.has_escape:
        return span.raw[span.start : span.end].decode("utf-8")
    return "".join(iter_unescaped_str_chunks(span.raw, span.start, span.end))


def resolve_json_object(value: Any, spans: Mapping[str, JsonByteSpan]) -> Any:
    """Recursively resolve any ``JsonByteSpan`` placeholders inside *value*."""
    if isinstance(value, str):
        span = spans.get(value)
        return decode_json_span(span) if span is not None else value
    if isinstance(value, list):
        return [resolve_json_object(item, spans) for item in value]
    if isinstance(value, dict):
        return {key: resolve_json_object(item, spans) for key, item in value.items()}
    return value


def span_is_nonempty(value: str | JsonByteSpan) -> bool:
    """Return True iff the string or span contains non-whitespace characters."""
    if isinstance(value, str):
        return bool(value.strip())
    for chunk in iter_unescaped_str_chunks(value.raw, value.start, value.end):
        if chunk.strip():
            return True
    return False


def _span_prefix(value: str | JsonByteSpan, length: int, *, strip_leading: bool) -> str:
    if isinstance(value, str):
        text = value.lstrip() if strip_leading else value
        return text[:length]
    collected: list[str] = []
    remaining = length
    started = not strip_leading
    for chunk in iter_unescaped_str_chunks(value.raw, value.start, value.end):
        part = chunk if started else chunk.lstrip()
        if not part:
            continue
        started = True
        collected.append(part[:remaining])
        remaining -= len(part[:remaining])
        if remaining <= 0:
            break
    return "".join(collected)


def span_stripped_prefix(value: str | JsonByteSpan, length: int) -> str:
    """Return up to ``length`` chars after leading whitespace without materializing whole span."""
    return _span_prefix(value, length, strip_leading=True)


def span_startswith(value: str | JsonByteSpan, prefix: str) -> bool:
    """Return True iff *value* starts with *prefix* without materializing a large span."""
    if not prefix:
        return True
    return _span_prefix(value, len(prefix), strip_leading=False).startswith(prefix)


def encode_answer_parts(
    parts: Sequence[str | JsonByteSpan], *, join_newline: bool = False
) -> bytes:
    """Materialize answer bytes with trailing newline from resolved parts with minimal copies."""
    if len(parts) == 1:
        only = parts[0]
        if isinstance(only, str):
            if not only:
                return b""
            encoded = only.encode("utf-8")
            del only
            return encoded + b"\n"
        if only.end == only.start:
            return b""
        if not only.has_escape:
            return b"".join((memoryview(only.raw)[only.start : only.end], b"\n"))
        chunks = [
            chunk.encode("utf-8")
            for chunk in iter_unescaped_str_chunks(only.raw, only.start, only.end)
        ]
        if not any(chunks):
            return b""
        chunks.append(b"\n")
        return b"".join(chunks)

    segments: list[bytes | memoryview] = []
    has_content = False
    for idx, part in enumerate(parts):
        if join_newline and idx > 0:
            segments.append(b"\n")
            has_content = True
        if isinstance(part, str):
            if part:
                segments.append(part.encode("utf-8"))
                has_content = True
        elif part.end > part.start:
            if not part.has_escape:
                segments.append(memoryview(part.raw)[part.start : part.end])
                has_content = True
            else:
                for chunk in iter_unescaped_str_chunks(part.raw, part.start, part.end):
                    if chunk:
                        segments.append(chunk.encode("utf-8"))
                        has_content = True
    if not has_content:
        return b""
    segments.append(b"\n")
    return b"".join(segments)


def parts_match_answer(
    parts: Sequence[str | JsonByteSpan],
    answer: bytes,
    *,
    join_newline: bool = False,
) -> bool:
    """Check whether stripped answer bytes of ``parts`` are non-empty and match ``answer``."""
    a_start, a_end = ascii_strip_bounds(answer)
    if a_start >= a_end:
        return False

    if len(parts) == 1:
        only = parts[0]
        if isinstance(only, JsonByteSpan) and not only.has_escape:
            s_start, s_end = ascii_strip_bounds(only.raw, only.start, only.end)
            if s_start >= s_end:
                return False
            return memoryview(only.raw)[s_start:s_end] == memoryview(answer)[a_start:a_end]

    ans_view = memoryview(answer)
    a_pos = a_start
    started = False
    pending_ws = bytearray()

    def feed_piece(raw_piece: bytes | memoryview) -> bool:
        nonlocal a_pos, started
        piece = memoryview(raw_piece)
        if not piece:
            return True
        if not started:
            idx = 0
            n = len(piece)
            while idx < n and piece[idx] in _ASCII_WS_BYTES:
                idx += 1
            if idx == n:
                return True
            started = True
            piece = piece[idx:]
        n = len(piece)
        tail = n
        while tail > 0 and piece[tail - 1] in _ASCII_WS_BYTES:
            tail -= 1
        if tail == 0:
            pending_ws.extend(piece)
            return True
        if pending_ws:
            ws_len = len(pending_ws)
            if a_pos + ws_len > a_end or ans_view[a_pos : a_pos + ws_len] != pending_ws:
                return False
            a_pos += ws_len
            pending_ws.clear()
        body = piece[:tail]
        if a_pos + tail > a_end or ans_view[a_pos : a_pos + tail] != body:
            return False
        a_pos += tail
        if tail < n:
            pending_ws.extend(piece[tail:])
        return True

    for idx, part in enumerate(parts):
        if join_newline and idx > 0 and not feed_piece(b"\n"):
            return False
        if isinstance(part, str):
            if part and not feed_piece(part.encode("utf-8")):
                return False
        elif part.end > part.start:
            if not part.has_escape:
                if not feed_piece(memoryview(part.raw)[part.start : part.end]):
                    return False
            else:
                for chunk in iter_unescaped_str_chunks(part.raw, part.start, part.end):
                    if chunk and not feed_piece(chunk.encode("utf-8")):
                        return False
    return started and a_pos == a_end


def iter_json_lines_with_spans(
    raw: bytes,
) -> Iterator[tuple[dict[str, Any], dict[str, JsonByteSpan]]]:
    """Yield ``(event_dict, spans)`` line-by-line, ignoring blank, malformed, and non-dict lines."""
    for ls, le in iter_json_line_bounds(raw):
        try:
            value, spans = scan_json_with_spans(raw, ls, le, check_duplicates=False)
        except ValueError, RecursionError:
            continue
        if isinstance(value, dict):
            yield value, spans


def parse_result_array_output(raw: bytes) -> ParsedOutput:
    """Parse Claude/Qwen-style JSON array output with bounded copies."""
    data, spans = parse_json_document_with_spans(raw)
    if not isinstance(data, list):
        return ParsedOutput(b"", None)
    result = next(
        (
            item
            for item in reversed(data)
            if isinstance(item, dict) and item.get("type") == "result"
        ),
        None,
    )
    del data
    if result is None:
        return ParsedOutput(b"", None)
    resolved = resolve_json_value(result.get("result"), spans)
    answer = encode_answer_parts([resolved]) if resolved is not None else b""
    usage_data = result.get("usage")
    if not isinstance(usage_data, dict):
        return ParsedOutput(answer, None)
    inp, out = as_int(usage_data.get("input_tokens")), as_int(usage_data.get("output_tokens"))
    if inp is None or out is None:
        return ParsedOutput(answer, None)
    cache_read = as_int(usage_data.get("cache_read_input_tokens"))
    cache_write = as_int(usage_data.get("cache_creation_input_tokens"))
    cost = result.get("total_cost_usd")
    return ParsedOutput(
        answer,
        TokenUsage(
            inp,
            out,
            cache_read_tokens=cache_read,
            cache_write_tokens=cache_write,
            total_tokens=inp + out + (cache_read or 0) + (cache_write or 0),
            cost_usd=cost
            if isinstance(cost, (int, float)) and not isinstance(cost, bool) and cost >= 0
            else None,
        ),
    )
