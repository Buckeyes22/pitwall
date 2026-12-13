"""Gate configuration snapshot shared by workflow runs and the project queue.

Gates are argv arrays, never shell strings. A configuration names the commands
that run on every delivery (``quick``), on the integration tip or the base
(``full``), and before a fresh checkout (``setup``). The runtime hashes the
command snapshot so evidence from one configuration cannot satisfy another.

Configuration is parsed from untrusted documents, so every value is validated
here rather than trusted by the gate runner.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

DEFAULT_TIMEOUT_SECONDS = 600.0

_ALLOWED_KEYS = {"quick", "full", "setup", "slots", "baseGate", "timeoutSeconds"}


class GateConfigError(ValueError):
    """Raised when a gate configuration violates the runtime contract."""


def _fail(message: str) -> None:
    raise GateConfigError(message)


def _normalize_timeout(value: Any, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        _fail(f"{field} must be a number of seconds")
    timeout = float(value)
    if not math.isfinite(timeout) or timeout <= 0:
        _fail(f"{field} must be a positive number of seconds")
    return timeout


def _normalize_argv(value: Any, field: str) -> tuple[str, ...]:
    if isinstance(value, str) or not isinstance(value, Sequence) or not value:
        _fail(f"{field} must be a non-empty array of strings")
    argv: list[str] = []
    for index, arg in enumerate(value):
        if not isinstance(arg, str) or not arg:
            _fail(f"{field}[{index}] must be a non-empty string")
        argv.append(arg)
    return tuple(argv)


def _parse_commands(value: Any, field: str, timeout_seconds: float) -> tuple[GateCommand, ...]:
    if value is None:
        return ()
    if isinstance(value, str) or not isinstance(value, Sequence):
        _fail(f"{field} must be a list of argv arrays")
    commands: list[GateCommand] = []
    for index, command in enumerate(value):
        argv = _normalize_argv(command, f"{field}[{index}]")
        commands.append(GateCommand(argv=argv, timeout_seconds=timeout_seconds))
    return tuple(commands)


@dataclass(frozen=True)
class GateCommand:
    """One gate command as an argv array with its own timeout."""

    argv: tuple[str, ...]
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS

    def __post_init__(self) -> None:
        object.__setattr__(self, "argv", _normalize_argv(self.argv, "argv"))
        object.__setattr__(
            self,
            "timeout_seconds",
            _normalize_timeout(self.timeout_seconds, "timeout_seconds"),
        )


@dataclass(frozen=True)
class GateConfig:
    """An immutable gate snapshot."""

    quick: tuple[GateCommand, ...]
    full: tuple[GateCommand, ...]
    setup: tuple[GateCommand, ...]
    slots: int = 1
    base_gate: bool = False

    def __post_init__(self) -> None:
        for name in ("quick", "full", "setup"):
            commands = getattr(self, name)
            if not isinstance(commands, tuple) or not all(
                isinstance(command, GateCommand) for command in commands
            ):
                _fail(f"{name} must be a tuple of GateCommand values")
        if isinstance(self.slots, bool) or not isinstance(self.slots, int) or self.slots < 1:
            _fail("slots must be a positive integer")
        if not isinstance(self.base_gate, bool):
            _fail("base_gate must be a boolean")

    def _commands_payload(self) -> dict[str, list[dict[str, Any]]]:
        def encoded(commands: tuple[GateCommand, ...]) -> list[dict[str, Any]]:
            return [
                {"argv": list(command.argv), "timeoutSeconds": command.timeout_seconds}
                for command in commands
            ]

        return {
            "quick": encoded(self.quick),
            "full": encoded(self.full),
            "setup": encoded(self.setup),
        }

    def setup_hash(self) -> str:
        """Return the sha256 of the canonical JSON command snapshot.

        Slots and ``base_gate`` do not change what runs, so they are excluded:
        changing either does not invalidate existing evidence.
        """

        canonical = json.dumps(
            self._commands_payload(),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def with_extra(self, extra: Sequence[Sequence[str]], *, timeout_seconds: float) -> GateConfig:
        """Return a copy with ``extra`` commands appended to ``quick``.

        Configured commands are never removed or reordered.
        """

        timeout = _normalize_timeout(timeout_seconds, "timeout_seconds")
        if isinstance(extra, str) or not isinstance(extra, Sequence):
            _fail("extra must be a sequence of argv arrays")
        added: list[GateCommand] = []
        for index, command in enumerate(extra):
            argv = _normalize_argv(command, f"extra[{index}]")
            added.append(GateCommand(argv=argv, timeout_seconds=timeout))
        return replace(self, quick=self.quick + tuple(added))


def parse_gate_config(value: Mapping[str, Any] | None) -> GateConfig:
    """Validate a mapping into a :class:`GateConfig`.

    ``None`` produces an empty configuration. The accepted keys are ``quick``,
    ``full``, ``setup`` (each a list of non-empty argv arrays), ``slots`` (a
    positive integer), ``baseGate`` (a boolean) and ``timeoutSeconds`` (a
    positive number applied to every command, default 600).
    """

    if value is None:
        return GateConfig(quick=(), full=(), setup=())
    if not isinstance(value, Mapping):
        _fail("gates must be an object")
    extras = set(value) - _ALLOWED_KEYS
    if extras:
        joined = ", ".join(sorted(str(key) for key in extras))
        _fail(f"gates has unknown fields: {joined}")

    timeout_seconds = _normalize_timeout(
        value.get("timeoutSeconds", DEFAULT_TIMEOUT_SECONDS), "gates.timeoutSeconds"
    )
    quick = _parse_commands(value.get("quick"), "gates.quick", timeout_seconds)
    full = _parse_commands(value.get("full"), "gates.full", timeout_seconds)
    setup = _parse_commands(value.get("setup"), "gates.setup", timeout_seconds)

    slots = value.get("slots", 1)
    if isinstance(slots, bool) or not isinstance(slots, int):
        _fail("gates.slots must be a positive integer")

    base_gate = value.get("baseGate", False)
    if not isinstance(base_gate, bool):
        _fail("gates.baseGate must be a boolean")

    return GateConfig(
        quick=quick,
        full=full,
        setup=setup,
        slots=slots,
        base_gate=base_gate,
    )
