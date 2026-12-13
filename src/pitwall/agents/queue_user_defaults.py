"""User-level queue defaults from the ``[agents.queue]`` table of ``pitwall.toml``.

The queue path must stay light: this module reads the file with stdlib ``tomllib`` and
uses the existing agents resolver for its path. The queue validators are imported only
inside :func:`_read`, so importing this module loads neither pydantic nor the settings
model.
"""

from __future__ import annotations

import tomllib
from collections.abc import Callable, Mapping
from typing import Any

from .profiles import profiles_path

__all__ = ["load", "problems"]

_SECTIONS = ("push", "concurrency")


def _problem(section: str, key: str, error: Exception) -> str:
    """Turn a queue validator message into a keyed ``agents.queue`` problem line."""

    message = str(error)
    field, separator, detail = message.partition(" must be")
    if separator:
        prefix = f"{section}."
        relative = field[len(prefix) :] if field.startswith(prefix) else key
        return f"agents.queue.{section}.{relative}: must be{detail}"
    return f"agents.queue.{section}.{key}: {message}"


def _table(value: Any) -> Mapping[str, Any] | None:
    return value if isinstance(value, Mapping) else None


def _read(env: Mapping[str, str]) -> tuple[dict[str, dict[str, Any]], list[str]]:
    result: dict[str, dict[str, Any]] = {"push": {}, "concurrency": {}}
    reports: list[str] = []
    try:
        with profiles_path(env).open("rb") as handle:
            document = tomllib.load(handle)
    except OSError, tomllib.TOMLDecodeError:
        return result, reports
    agents = _table(document.get("agents"))
    if agents is None:
        return result, reports
    queue = _table(agents.get("queue"))
    if queue is None:
        return result, reports
    from .queue_store import QueueError, _validate_concurrency, _validate_push_section

    validators: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
        "push": _validate_push_section,
        "concurrency": _validate_concurrency,
    }
    for section in _SECTIONS:
        values = _table(queue.get(section))
        if values is None:
            continue
        for key, value in values.items():
            try:
                validated = validators[section]({key: value})
            except QueueError as exc:
                reports.append(_problem(section, key, exc))
                continue
            result[section].update(validated)
    return result, reports


def load(env: Mapping[str, str]) -> dict[str, dict[str, Any]]:
    """The valid ``[agents.queue]`` defaults; invalid keys are dropped, never raised."""

    effective, _ = _read(env)
    return effective


def problems(env: Mapping[str, str]) -> list[str]:
    """Reasons the ``[agents.queue]`` defaults were not fully applied."""

    _, reports = _read(env)
    return reports
