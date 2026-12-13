"""Normalize the first error line of gate output into a stable signature.

The signature exists so the same failure on two commits or in two worktrees is one
failure: only the error text survives normalization, with volatile values replaced by
fixed tokens. The module performs no I/O and has no dependencies outside the standard
library.
"""

from __future__ import annotations

import hashlib
import re

__all__ = ["normalize_first_error", "signature"]

_TRACEBACK = "Traceback (most recent call last):"

_SECRET_PATTERNS = (
    re.compile(r"\bsk-[A-Za-z0-9_-]{6,}\b"),
    re.compile(r"(?i)\bBearer\s+\S+"),
)

# Absolute, relative and Windows paths; at least one separator is required so ordinary
# words are not treated as paths. The lookbehind keeps an already-emitted token intact.
_PATH_PATTERN = re.compile(r"(?<![\w<])(?:[A-Za-z]:[\\/]|\.{0,2}/)?(?:[\w.@+-]+[\\/])[\w.@+-]*")

_UUID_PATTERN = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
)
_ADDRESS_PATTERN = re.compile(r"\b0x[0-9a-fA-F]+\b")
_SHA_PATTERN = re.compile(r"\b[0-9a-fA-F]{7,40}\b")
_TIME_PATTERN = re.compile(r"\b\d{2}:\d{2}:\d{2}(?:\.\d+)?\b")
_LINE_NUMBER_PATTERN = re.compile(r"(?<=:)\d+")


def _normalize_line(line: str) -> str:
    text = line.strip()
    for pattern in _SECRET_PATTERNS:
        text = pattern.sub("<secret>", text)
    text = _PATH_PATTERN.sub("<path>", text)
    text = _TIME_PATTERN.sub("<time>", text)
    text = _UUID_PATTERN.sub("<id>", text)
    text = _ADDRESS_PATTERN.sub("<sha>", text)
    text = _SHA_PATTERN.sub("<sha>", text)
    return _LINE_NUMBER_PATTERN.sub("<n>", text)


def _looks_like_error(stripped: str) -> bool:
    if stripped == "E" or stripped.startswith("E "):
        return True
    if stripped.startswith("Error"):
        return True
    if stripped.startswith("error:"):
        return True
    return stripped.startswith("FAILED")


def normalize_first_error(output: str) -> str | None:
    """Return the first error-looking line, normalized, or None when empty or green.

    A traceback's final exception line wins over every earlier line. That is the first
    non-empty, unindented line after the last traceback header, so wrapper output after
    the exception cannot change the signature. When a header is present but no such line
    follows (truncated output), the usual scan applies. Otherwise the first line that
    starts with ``E ``, ``Error``, ``error:`` or ``FAILED`` is the signature source.
    Progress noise before that line is skipped.
    """
    lines = output.splitlines()
    traceback_index: int | None = None
    for index, line in enumerate(lines):
        if _TRACEBACK in line:
            traceback_index = index
    if traceback_index is not None:
        for candidate in lines[traceback_index + 1 :]:
            if not candidate.strip():
                continue
            if candidate[0].isspace():
                continue
            return _normalize_line(candidate)
    for line in lines:
        stripped = line.strip()
        if stripped and _looks_like_error(stripped):
            return _normalize_line(line)
    return None


def signature(command_name: str, normalized: str | None) -> str:
    """Return 16 hexadecimal characters of the sha256 over command and error text."""
    payload = f"{command_name}\x00{normalized or ''}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]
