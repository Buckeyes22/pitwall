"""Classify a failed run into a provider limit kind and read its reset time.

The classifier reads only the tail of a run directory's logs, matches a fixed
pattern precedence so the most actionable cause wins, and extracts the reset
time the provider printed. It has no dependency outside the standard library
and ``pitwall.security``.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone, tzinfo
from pathlib import Path

from pitwall.security.redaction import redact_text

__all__ = [
    "EVIDENCE_MAX",
    "Failure",
    "KINDS",
    "MAX_RESET_DAYS",
    "classify_run",
    "classify_text",
    "failure_text",
]

KINDS: tuple[str, ...] = ("quota", "rate", "credit", "auth", "restricted", "other")
EVIDENCE_MAX = 200
MAX_RESET_DAYS = 35

TAIL_BYTES = 65536
STDERR_TAIL_LINES = 40
STDOUT_TAIL_LINES = 20
_ERROR_EVENT_TYPES = frozenset({"error", "turn.failed", "retry"})
_MONTHS = {
    "jan": 1,
    "feb": 2,
    "mar": 3,
    "apr": 4,
    "may": 5,
    "jun": 6,
    "jul": 7,
    "aug": 8,
    "sep": 9,
    "oct": 10,
    "nov": 11,
    "dec": 12,
}
_UTC_PLUS_8 = timezone(timedelta(hours=8))

_CLASS_PATTERNS: tuple[tuple[str, tuple[re.Pattern[str], ...]], ...] = (
    (
        "restricted",
        (
            re.compile(r"account (?:has been )?(?:suspended|disabled|banned|deactivated)", re.I),
            re.compile(r"access (?:has been )?restricted", re.I),
            re.compile(r"violat\w* (?:of )?(?:our |the )?(?:usage |acceptable use )?polic", re.I),
        ),
    ),
    (
        "auth",
        (
            re.compile(r"\b401\b"),
            re.compile(r"unauthori[sz]ed", re.I),
            re.compile(r"invalid[ _-]?api[ _-]?key", re.I),
            re.compile(r"authentication (?:failed|error)", re.I),
            re.compile(r"not (?:logged|signed) in", re.I),
            re.compile(r"please (?:log|sign) in", re.I),
            re.compile(r"login required", re.I),
            re.compile(r"token (?:has )?expired", re.I),
        ),
    ),
    (
        "quota",
        (
            re.compile(r"usage limit", re.I),
            re.compile(r"hit your (?:usage )?limit", re.I),
            re.compile(r"quota (?:has been |is )?(?:exhausted|exceeded)", re.I),
            re.compile(r"insufficient_quota", re.I),
            re.compile(r"limit reached for \d+ ?(?:hour|day|week|month)", re.I),
            re.compile(r"1-month quota", re.I),
            re.compile(r"limit exhausted", re.I),
            re.compile(r"(?:weekly|monthly)\s*/\s*(?:weekly|monthly)\s+limit", re.I),
            re.compile(r'"?code"?\s*:\s*\\?"?1310\b', re.I),
            re.compile(r"provider\.quota", re.I),
        ),
    ),
    (
        "credit",
        (
            re.compile(r"insufficient (?:balance|credit|funds)", re.I),
            re.compile(r"credit balance (?:is )?too low", re.I),
            re.compile(r"out of credits", re.I),
            re.compile(r"payment required", re.I),
            re.compile(r"\b402\b"),
        ),
    ),
    (
        "rate",
        (
            re.compile(r"rate[ _-]?limit", re.I),
            re.compile(r"too many requests", re.I),
            re.compile(r"\b429\b"),
            re.compile(r"throttl", re.I),
        ),
    ),
)
_PER_MINUTE = re.compile(r"per (?:minute|second)|\brpm\b|\btpm\b|requests per|concurren", re.I)

_CODEX_RESET = re.compile(
    r"try again at (?P<mon>[A-Z][a-z]{2}) (?P<day>\d{1,2})(?:st|nd|rd|th)?, "
    r"(?P<year>\d{4}) (?P<hour>\d{1,2}):(?P<minute>\d{2}) ?(?P<ampm>AM|PM)",
    re.I,
)
_ISO_ZONED = re.compile(
    r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})"
)
_ISO_PRECEDERS = ("reset", "until", "again", "after")
_MONTH_DAY_UTC = re.compile(
    r"reset at (?P<month>\d{2})-(?P<day>\d{2}) "
    r"(?P<hour>\d{2}):(?P<minute>\d{2}):(?P<second>\d{2}) UTC",
    re.I,
)
_ZONELESS_RESET = re.compile(
    r"reset at (?P<date>\d{4}-\d{2}-\d{2}) (?P<time>\d{2}:\d{2}:\d{2})"
    r"(?!\s*(?:Z|[+-]\d{2}:?\d{2}))",
    re.I,
)
_RETRY_AFTER_MS = re.compile(r'"retryAfterMs":\s*(\d+)')
_TIMESTAMP_MS = re.compile(r'"timestamp":\s*(\d{13})')
_RELATIVE_RESET = re.compile(
    r"(?:try again|retry) (?:in|after) (\d+)\s*(s|sec|seconds?|m|min|minutes?|h|hours?)\b",
    re.I,
)
_REQUEST_ID = re.compile(r"\[[0-9a-f-]{8,}\]")
_OPAQUE_ID = re.compile(r"\[[A-Za-z0-9]{16,}\]")


@dataclass(frozen=True, slots=True)
class Failure:
    """A classified failure: its kind, the provider reset time, and the evidence line."""

    kind: str
    resets_at: datetime | None
    evidence: str
    source: str = "provider"

    @property
    def retryable(self) -> bool:
        return self.source != "hint" and self.kind in {"rate", "quota", "credit"}

    @property
    def cooldown_eligible(self) -> bool:
        return self.source != "hint" and self.kind in {"rate", "quota", "credit", "restricted"}


def failure_text(run_dir: Path) -> str:
    """Return the newest failure evidence from a run directory as one string."""
    parts: list[str] = []
    stderr = _last_lines(run_dir / "stderr.log", STDERR_TAIL_LINES)
    if stderr:
        parts.append(stderr)
    event = _last_error_event(run_dir)
    if event is not None:
        parts.append(event)
    stdout = _last_lines(run_dir / "stdout.log", STDOUT_TAIL_LINES)
    if stdout:
        parts.append(stdout)
    return "\n".join(parts)


def classify_text(text: str, *, now: datetime, local_tz: tzinfo | None = None) -> Failure:
    """Classify arbitrary failure text, extracting any reset time it printed."""
    normalized = text.replace("\u2018", "'").replace("\u2019", "'")
    kind = "other"
    match: re.Match[str] | None = None
    for candidate, patterns in _CLASS_PATTERNS:
        for pattern in patterns:
            found = pattern.search(normalized)
            if found is not None:
                kind = candidate
                match = found
                break
        if match is not None:
            break
    if kind == "quota" and _PER_MINUTE.search(normalized) is not None:
        kind = "rate"
    return Failure(
        kind=kind,
        resets_at=_reset_time(normalized, now=now, local_tz=local_tz),
        evidence=_evidence(normalized, match),
        source="hint",
    )


# Outside a provider envelope only complete, tested diagnostics are authoritative.
_DIAGNOSTIC = re.compile(
    r"(?:Error: |Error from provider \(Console\): |SessionStart Completed ERROR: )?"
    r"(?:Rate limit (?:exceeded|reached(?: for requests)?)|Too many requests"
    r"|You['’]ve hit your usage limit|You['’]ve reached your free Grok Build usage limit for now"
    r"|Usage limit(?: reached)?|Quota (?:has been )?(?:exhausted|exceeded)"
    r"|Your credit balance is too low to access the API|Insufficient (?:credit|balance)"
    r"|Your account has been (?:suspended|disabled|banned)|Access has been restricted"
    r"|Invalid API key|Authentication failed|Login required)"
    r"(?:[.,] (?:Please try again later|(?:Please )?try again (?:at|in) .+|resets? at .+"
    r"|Visit https://chatgpt\.com/.+|Get SuperGrok for .+))?\.?"
    r"|ProviderBusinessError: \[1308\]\[Usage limit reached for \d+ hour\..+\]\[\w+\]"
    r"|Error: Token Plan usage limit reached: .+\(2056\)"
    r'|RATE_LIMIT: 429: \{.+"type":\s*"rate_limit_error".+\}',
    re.I,
)
_STATUS = re.compile(
    r"(?:HTTP(?:/[\d.]+)? )?(?:401 Unauthorized|402 Payment Required|429 Too Many Requests)"
    r"|HTTP(?:/[\d.]+)? (?:401|402|429)",
    re.I,
)
_STATUS_KIND = {"401": "auth", "402": "credit", "429": "rate"}


def _event_failure(event: object, *, now: datetime, local_tz: tzinfo | None) -> Failure | None:
    """Read only provider error fields. Prompt, tool and response payloads are untrusted."""
    if not isinstance(event, dict):
        return None
    tag = event.get("type")
    if not (
        isinstance(tag, str)
        and tag in _ERROR_EVENT_TYPES
        or tag == "result"
        and event.get("is_error") is True
    ):
        return None
    error = event.get("error")
    details = error if isinstance(error, dict) else event
    message = error if isinstance(error, str) else details.get("message", event.get("result"))
    text = message if isinstance(message, str) else ""
    code = str(details.get("code", ""))
    provider_type = details.get("type")
    status = _STATUS_KIND.get(str(details.get("status", event.get("status"))))
    if code in ("1310", "insufficient_quota") or provider_type == "provider.quota":
        kind = "quota"
    elif status in ("auth", "credit"):
        kind = status
    elif _DIAGNOSTIC.fullmatch(text) or text.startswith(
        (
            "Your token-plan 1-month quota has been exhausted.",
            "Weekly/Monthly Limit Exhausted.",
        )
    ):
        kind = classify_text(text, now=now, local_tz=local_tz).kind
    elif code in ("1302", "rate_limit_exceeded") or provider_type in (
        "provider.rate-limit",
        "rate_limit_error",
    ):
        kind = "rate"
    elif text.lower() in ("rate limit", "insufficient_quota"):
        kind = "rate" if text.lower() == "rate limit" else "quota"
    else:
        kind = status or "other"
    timing = {
        key: value
        for key, value in (
            ("timestamp", event.get("timestamp")),
            ("retryAfterMs", details.get("retryAfterMs", event.get("retryAfterMs"))),
        )
        if isinstance(value, int) and not isinstance(value, bool)
    }
    reset = (
        _reset_time(text + " " + json.dumps(timing), now=now, local_tz=local_tz)
        if kind != "other"
        else None
    )
    return Failure(kind, reset, "", "transport" if status == kind else "event")


def _terminal_event(raw: str, *, capped: bool) -> object:
    """Accept a terminal JSON result, JSONL event or the final entry of a result array."""
    try:
        value = json.loads(raw)
    except ValueError, RecursionError:
        # A prompt or quoted fixture followed by an error-shaped object is
        # not an event stream. Allow one partial first record in a capped tail.
        lines = raw.splitlines()
        if len(lines) < 2:
            return None
        if capped:
            lines = lines[1:]
        try:
            for line in lines:
                value = json.loads(line)
                if not isinstance(value, dict) or not isinstance(value.get("type"), str):
                    return None
        except ValueError, RecursionError:
            return None
    return value[-1] if isinstance(value, list) and value else value


@dataclass(frozen=True, slots=True)
class _Stream:
    """A run log tail, the stream it came from and whether the read was capped."""

    name: str
    text: str
    capped: bool


def classify_run(run_dir: Path, *, now: datetime, local_tz: tzinfo | None = None) -> Failure:
    """Keep provider events, terminal diagnostics and informational hints separate."""
    # Rendered stdout can be an answer quoted verbatim from a successful event.
    raw = run_dir / "harness-output.jsonl"
    output = raw if raw.is_file() else run_dir / "stdout.log"
    output_text, output_capped = _read_tail(output)
    stderr_text, stderr_capped = _read_tail(run_dir / "stderr.log")
    streams = (
        _Stream(output.stem, output_text.strip(), output_capped),
        _Stream("stderr", stderr_text.strip(), stderr_capped),
    )
    for stream in streams:
        if not stream.text:
            continue
        signal = _event_failure(
            _terminal_event(stream.text, capped=stream.capped), now=now, local_tz=local_tz
        )
        if signal is not None:
            source = f"{stream.name}.{signal.source}"
            return Failure(signal.kind, signal.resets_at, f"{source}.{signal.kind}", source)
    for stream in reversed(streams):
        text = stream.text
        if _STATUS.fullmatch(text) or _DIAGNOSTIC.fullmatch(text):
            signal = classify_text(text, now=now, local_tz=local_tz)
            source = stream.name + (".transport" if _STATUS.fullmatch(text) else ".diagnostic")
            return Failure(signal.kind, signal.resets_at, f"{source}.{signal.kind}", source)
    # Preserve stderr hints for diagnosis without granting retry or rest authority.
    for stream in reversed(streams):
        if stream.text:
            hint = classify_text(stream.text, now=now, local_tz=local_tz)
            return Failure(
                hint.kind if stream.name == "stderr" else "other",
                None,
                f"{stream.name}.hint.{hint.kind}",
                "hint",
            )
    return Failure("other", None, "", "hint")


def _read_tail(path: Path) -> tuple[str, bool]:
    """Return the last TAIL_BYTES of a file and whether the read was capped.

    A capped read starts mid-file, so its first line is a partial record.
    """
    try:
        with path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - TAIL_BYTES))
            data = handle.read(TAIL_BYTES)
    except OSError:
        return "", False
    return data.decode("utf-8", errors="replace"), len(data) < size


def _tail_lines(text: str, *, capped: bool) -> list[str]:
    """Split a tail into lines, dropping the one partial first line of a capped read."""
    lines = text.splitlines()
    if capped and len(lines) > 1:
        lines = lines[1:]
    return lines


def _last_lines(path: Path, count: int) -> str:
    text, capped = _read_tail(path)
    lines = _tail_lines(text, capped=capped)
    return "\n".join(lines[-count:])


def _is_error_event(obj: object) -> bool:
    if not isinstance(obj, dict):
        return False
    if "error" in obj:
        return True
    event_type = obj.get("type")
    if isinstance(event_type, str) and event_type in _ERROR_EVENT_TYPES:
        return True
    message = obj.get("message")
    return isinstance(message, str) and "limit" in message.lower()


def _last_error_event(run_dir: Path) -> str | None:
    text, capped = _read_tail(run_dir / "harness-output.jsonl")
    for line in reversed(_tail_lines(text, capped=capped)):
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if _is_error_event(obj):
            return json.dumps(obj, ensure_ascii=False)
    stdout, _ = _read_tail(run_dir / "stdout.log")
    if not stdout.lstrip().startswith("["):
        return None
    try:
        array = json.loads(stdout)
    except json.JSONDecodeError:
        return None
    if not isinstance(array, list):
        return None
    for obj in reversed(array):
        if _is_error_event(obj):
            return json.dumps(obj, ensure_ascii=False)
    return None


def _reset_time(text: str, *, now: datetime, local_tz: tzinfo | None = None) -> datetime | None:
    zone = local_tz if local_tz is not None else datetime.now().astimezone().tzinfo
    reset = _codex_local_reset(text, zone=zone)
    if reset is None:
        reset = _iso_zoned_reset(text)
    if reset is None:
        reset = _month_day_utc_reset(text, now=now)
    if reset is None:
        reset = _zoneless_reset(text)
    if reset is None:
        reset = _retry_after_reset(text, now=now)
    if reset is None:
        reset = _relative_reset(text, now=now)
    if reset is None:
        return None
    utc_reset = reset.astimezone(UTC)
    if utc_reset < now or utc_reset > now + timedelta(days=MAX_RESET_DAYS):
        return None
    return utc_reset


def _codex_local_reset(text: str, *, zone: tzinfo | None) -> datetime | None:
    match = _CODEX_RESET.search(text)
    if match is None:
        return None
    month = _MONTHS.get(match.group("mon").lower())
    if month is None:
        return None
    if not 1 <= int(match.group("hour")) <= 12:
        return None
    hour = int(match.group("hour")) % 12
    if match.group("ampm").upper() == "PM":
        hour += 12
    try:
        return datetime(
            int(match.group("year")),
            month,
            int(match.group("day")),
            hour,
            int(match.group("minute")),
            tzinfo=zone,
        )
    except ValueError:
        return None


def _iso_zoned_reset(text: str) -> datetime | None:
    for match in _ISO_ZONED.finditer(text):
        prefix = text[max(0, match.start() - 40) : match.start()].lower()
        if not any(word in prefix for word in _ISO_PRECEDERS):
            continue
        raw = match.group(0)
        if raw.endswith(("Z", "z")):
            raw = raw[:-1] + "+00:00"
        try:
            return datetime.fromisoformat(raw)
        except ValueError:
            continue
    return None


def _month_day_utc_reset(text: str, *, now: datetime) -> datetime | None:
    match = _MONTH_DAY_UTC.search(text)
    if match is None:
        return None
    try:
        reset = datetime(
            now.year,
            int(match.group("month")),
            int(match.group("day")),
            int(match.group("hour")),
            int(match.group("minute")),
            int(match.group("second")),
            tzinfo=UTC,
        )
    except ValueError:
        return None
    if reset < now - timedelta(days=1):
        try:
            reset = reset.replace(year=now.year + 1)
        except ValueError:
            return None
    return reset


def _zoneless_reset(text: str) -> datetime | None:
    match = _ZONELESS_RESET.search(text)
    if match is None:
        return None
    try:
        return datetime.fromisoformat(f"{match.group('date')}T{match.group('time')}").replace(
            tzinfo=_UTC_PLUS_8
        )
    except ValueError:
        return None


def _retry_after_reset(text: str, *, now: datetime) -> datetime | None:
    match = _RETRY_AFTER_MS.search(text)
    if match is None:
        return None
    if len(match.group(1)) > 10:
        return None
    retry_ms = int(match.group(1))
    line_start = text.rfind("\n", 0, match.start()) + 1
    line_end = text.find("\n", match.end())
    if line_end == -1:
        line_end = len(text)
    timestamp = _TIMESTAMP_MS.search(text, line_start, line_end)
    if timestamp is not None:
        total_ms = int(timestamp.group(1)) + retry_ms
        return datetime.fromtimestamp(total_ms // 1000, tz=UTC) + timedelta(
            milliseconds=total_ms % 1000
        )
    return now + timedelta(milliseconds=retry_ms)


def _relative_reset(text: str, *, now: datetime) -> datetime | None:
    match = _RELATIVE_RESET.search(text)
    if match is None:
        return None
    if len(match.group(1)) > 7:
        return None
    amount = int(match.group(1))
    unit = match.group(2).lower()[0]
    if unit == "h":
        return now + timedelta(hours=amount)
    if unit == "m":
        return now + timedelta(minutes=amount)
    return now + timedelta(seconds=amount)


def _evidence(text: str, match: re.Match[str] | None) -> str:
    if match is None:
        for line in reversed(text.split("\n")):
            if line.strip():
                return _clean_evidence(line)
        return ""
    line_start = text.rfind("\n", 0, match.start()) + 1
    line_end = text.find("\n", match.start())
    if line_end == -1:
        line_end = len(text)
    return _clean_evidence(text[line_start:line_end])


def _clean_evidence(line: str) -> str:
    scrubbed = _OPAQUE_ID.sub("[id]", _REQUEST_ID.sub("[id]", line))
    return redact_text(scrubbed)[:EVIDENCE_MAX]
