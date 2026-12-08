"""Read-only inventory of every registered harness: installed, version, contract facts, route usage."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any
from urllib import error, parse, request

from ..endpoints import ENDPOINT_USER_AGENT
from ..http_urls import open_http_url
from ..process import run_bounded_capture
from ..profiles import entry_harness
from ..setup import environment_with_user_bins, resolve_harness_binary

PROBE_TIMEOUT = 5.0
PROBE_MAX_BYTES = 64 * 1024
VERSION_WIDTH = 60
VERSION_RE = re.compile(r"\d+\.\d+\.\d+(?:-[\w.]+)?")
LATEST_VERSION_TIMEOUT = 8.0


@dataclass(frozen=True, slots=True)
class HarnessRow:
    id: str
    display_name: str
    installed: str | None
    version: str | None
    kind: str
    endpoint_delivery: str
    effort: str
    default_model_source: str
    routes: tuple[str, ...]
    latest: str | None = None
    update_available: bool | None = None

    def to_dict(self, *, include_updates: bool = False) -> dict[str, Any]:
        payload = asdict(self)
        rendered = {
            "id": payload["id"],
            "displayName": payload["display_name"],
            "installed": payload["installed"],
            "version": payload["version"],
            "kind": payload["kind"],
            "endpointDelivery": payload["endpoint_delivery"],
            "effort": payload["effort"],
            "defaultModelSource": payload["default_model_source"],
            "routes": list(payload["routes"]),
        }
        if include_updates:
            rendered["latest"] = payload["latest"]
            rendered["updateAvailable"] = payload["update_available"]
        return rendered


def latest_version(
    source: Mapping[str, str],
    *,
    opener: Callable[..., Any] = open_http_url,
    timeout: float = LATEST_VERSION_TIMEOUT,
) -> str | None:
    """Ask one source for its latest published version; any failure answers ``None``."""

    try:
        if "npm" in source:
            quoted = parse.quote(source["npm"], safe="@")
            url = f"https://registry.npmjs.org/{quoted}/latest"
            with opener(
                request.Request(url, headers={"User-Agent": ENDPOINT_USER_AGENT}),
                timeout=timeout,
            ) as response:
                payload = json.loads(response.read().decode("utf-8"))
            text = payload.get("version")
            if not isinstance(text, str):
                return None
        else:
            with opener(
                request.Request(source["url"], headers={"User-Agent": ENDPOINT_USER_AGENT}),
                timeout=timeout,
            ) as response:
                text = response.read().decode("utf-8", errors="replace").strip()
    except Exception as exc:  # reason: any lookup failure is reported as "no answer", never fatal
        if isinstance(exc, error.HTTPError):
            exc.close()
        return None
    match = VERSION_RE.search(text)
    return match.group(0) if match else None


def _numeric_version(text: str | None) -> tuple[tuple[int, int, int], bool] | None:
    match = VERSION_RE.search(text) if text else None
    if match is None:
        return None
    numeric, separator, _ = match.group(0).partition("-")
    major, minor, patch = numeric.split(".")
    return (int(major), int(minor), int(patch)), bool(separator)


def update_available(installed: str | None, latest: str | None) -> bool | None:
    """Whether ``latest`` is newer; ``None`` when either side is unreadable."""

    current = _numeric_version(installed)
    newest = _numeric_version(latest)
    if current is None or newest is None:
        return None
    if current[0] == newest[0]:
        return current[1] and not newest[1]
    return newest[0] > current[0]


def effort_label(harness: Mapping[str, Any]) -> str:
    effort = harness["effort"]
    kind, key, values = effort["kind"], effort.get("key"), list(effort.get("values") or [])
    if kind == "none" or not key:
        return "-"
    joined = "|".join(values) if values else "<harness-defined>"
    return f"{key} {joined}" if kind == "harness-flag" else f"-c {key}={joined}"


def probe_version(
    binary: str,
    verify_args: Sequence[str],
    env: Mapping[str, str],
    *,
    timeout_seconds: float = PROBE_TIMEOUT,
) -> str | None:
    try:
        result = run_bounded_capture(
            [binary, *verify_args],
            env=dict(env),
            timeout_seconds=timeout_seconds,
            max_bytes=PROBE_MAX_BYTES,
        )
    except OSError, ValueError:
        return None
    if getattr(result, "timed_out", False) or result.returncode != 0:
        return None
    for stream in (result.stdout or b"", result.stderr or b""):
        for line in stream.decode("utf-8", errors="replace").splitlines():
            if line.strip():
                return line.strip()[:VERSION_WIDTH]
    return None


def inspect_harnesses(
    registry: Mapping[str, Any],
    installers: Mapping[str, Any],
    routes_config: Mapping[str, Any] | None,
    env: Mapping[str, str],
    home: Path,
    *,
    probe: Callable[..., str | None] = probe_version,
    check_updates: bool = False,
    opener: Callable[..., Any] | None = None,
) -> list[HarnessRow]:
    http_opener = open_http_url if opener is None else opener
    detection_env = environment_with_user_bins(env, home)
    usage: dict[str, list[str]] = {harness_id: [] for harness_id in registry["harnesses"]}
    if routes_config:
        for name, entry in routes_config["models"].items():
            usage.setdefault(entry_harness(entry, routes_config["defaults"], registry), []).append(
                name
            )
    rows: list[HarnessRow] = []
    for harness_id in sorted(registry["harnesses"]):
        harness = registry["harnesses"][harness_id]
        installed = resolve_harness_binary(harness_id, detection_env, home)
        recipe = installers.get("harnesses", {}).get(harness_id, {})
        verify_args = tuple(recipe.get("verifyArgs") or ("--version",))
        version = probe(installed, verify_args, detection_env) if installed else None
        latest = None
        update = None
        source = recipe.get("latestVersionSource")
        if check_updates and installed and isinstance(source, Mapping):
            latest = latest_version(source, opener=http_opener)
            update = update_available(version, latest)
        rows.append(
            HarnessRow(
                id=harness_id,
                display_name=str(harness["displayName"]),
                installed=installed,
                version=version,
                kind=str(harness["harnessKind"]),
                endpoint_delivery=str(harness["endpointDelivery"]),
                effort=effort_label(harness),
                default_model_source=str(harness["defaultModel"]["source"]),
                routes=tuple(sorted(usage.get(harness_id, []))),
                latest=latest,
                update_available=update,
            )
        )
    return rows


def _update_cell(row: HarnessRow) -> str:
    if not row.installed:
        return "-"
    if row.latest is None:
        return "?"
    return row.latest if row.update_available else "-"


def render_table(rows: Sequence[HarnessRow], *, check_updates: bool = False) -> str:
    header: tuple[str, ...] = (
        "harness",
        "installed",
        "version",
        "kind",
        "endpoint",
        "effort",
        "routes",
    )
    if check_updates:
        header += ("update",)

    def cell_for(row: HarnessRow) -> tuple[str, ...]:
        base = (
            row.id,
            row.installed or "-",
            row.version or "-",
            row.kind,
            row.endpoint_delivery,
            row.effort,
            str(len(row.routes)),
        )
        return (*base, _update_cell(row)) if check_updates else base

    cells = [cell_for(row) for row in rows]
    widths = [
        max(len(header[index]), *(len(cell[index]) for cell in cells))
        if cells
        else len(header[index])
        for index in range(len(header))
    ]
    lines = ["  ".join(text.ljust(widths[index]) for index, text in enumerate(header)).rstrip()]
    lines.extend(
        "  ".join(text.ljust(widths[index]) for index, text in enumerate(cell)).rstrip()
        for cell in cells
    )
    return "\n".join(lines) + "\n"
