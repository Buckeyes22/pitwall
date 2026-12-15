"""Read-only installation evidence. Never run a candidate found on PATH."""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import shutil
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from pitwall import __version__

from . import profiles_toml
from .installation import (
    GENERATED_FILES,
    PLUGIN_HOSTS,
    REFERENCES,
    ROUTE_SHIM,
    InstallLocations,
    default_home,
    generated_source,
    plugins_source,
    shim_script,
)
from .profiles import profiles_path

UNKNOWN = "unknown"
_PACKAGE = Path(__file__).resolve().parent.parent
_MANIFEST = {
    "claude": ".claude-plugin/plugin.json",
    "codex": ".codex-plugin/plugin.json",
    "copilot": "plugin.json",
}


def _read(path: Path) -> bytes:
    try:
        if path.is_file() and path.stat().st_size <= 4_000_000:
            return path.read_bytes()
    except OSError:
        pass
    return b""


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest() if data else UNKNOWN


def _groups(parser: bytes) -> bool | str:
    # Older packages lack capability metadata. Read the parser's literal
    # allowlist without importing it or running an arbitrary PATH candidate.
    try:
        for node in ast.walk(ast.parse(parser.decode("utf-8"))):
            if (
                isinstance(node, ast.Assign)
                and isinstance(node.value, ast.Set)
                and any(isinstance(t, ast.Name) and t.id == "known_sections" for t in node.targets)
            ):
                fields = {item.value for item in node.value.elts if isinstance(item, ast.Constant)}
                if {"models", "schemaVersion"} <= fields and len(fields) == len(node.value.elts):
                    return "groups" in fields
    except ValueError, SyntaxError, RecursionError:
        pass
    return UNKNOWN


def _adaptive_groups(parser: bytes) -> bool | str:
    # The group-key allowlist is the literal set subtracted from ``set(block)``.
    # Read it without importing the other build or running a PATH candidate.
    try:
        for node in ast.walk(ast.parse(parser.decode("utf-8"))):
            if not (
                isinstance(node, ast.BinOp)
                and isinstance(node.op, ast.Sub)
                and isinstance(node.right, ast.Set)
                and isinstance(node.left, ast.Call)
                and isinstance(node.left.func, ast.Name)
                and node.left.func.id == "set"
                and len(node.left.args) == 1
                and not node.left.keywords
                and isinstance(node.left.args[0], ast.Name)
                and node.left.args[0].id == "block"
            ):
                continue
            fields = {
                item.value
                for item in node.right.elts
                if isinstance(item, ast.Constant) and isinstance(item.value, str)
            }
            if len(fields) != len(node.right.elts):
                continue
            if "adaptive" in fields:
                return True
            if "members" in fields:
                return False
    except ValueError, SyntaxError, RecursionError:
        pass
    return UNKNOWN


def _adaptive_configured(parsed: Mapping[str, Any]) -> bool:
    groups = parsed.get("groups")
    if not isinstance(groups, dict):
        return False
    return any(isinstance(block, dict) and "adaptive" in block for block in groups.values())


def _identity(package: Path) -> dict[str, Any]:
    stamp = _read(package / "REVISION").strip()
    parser = _read(package / "agents/profiles.py")
    registry = _read(package / "agents/resources/config/harness-registry.json")
    return {
        "buildRevision": stamp.decode()
        if re.fullmatch(rb"[a-f0-9]{40}|[a-f0-9]{64}", stamp)
        else UNKNOWN,
        "registrySha256": _digest(registry),
        "parserSha256": _digest(parser),
        "routeGroups": _groups(parser),
        "adaptiveGroups": _adaptive_groups(parser),
    }


def _candidates(env: Mapping[str, str]) -> list[str]:
    commands: list[str] = []
    if not env.get("PATH"):
        return commands
    for directory in env["PATH"].split(os.pathsep):
        candidate = Path(directory) / "pitwall"
        if candidate.is_file() and os.access(candidate, os.X_OK):
            target = str(candidate.resolve())
            if target not in commands:
                commands.append(target)
    return commands


def _target_package(command: Path) -> Path | None:
    prefix = command.parent.parent
    for root in (prefix / "lib/python3.14/site-packages", prefix / "src", prefix.parent / "src"):
        package = root / "pitwall"
        if (package / "agents/profiles.py").is_file():
            return package
    return None


def _plugin(host: str, path: Path) -> dict[str, Any]:
    manifest = _read(path / _MANIFEST[host])
    try:
        data = json.loads(manifest)
    except ValueError, RecursionError:
        data = {}
    version = data.get("version") if isinstance(data, dict) else None
    skill = REFERENCES.parent / "SKILL.md"
    stale = _read(path / skill) != _read(plugins_source() / host / skill) or any(
        _read(path / REFERENCES / name) != _read(generated_source() / name)
        for name in GENERATED_FILES
    )
    return {
        "path": str(path),
        "version": version
        if isinstance(version, str) and re.fullmatch(r"[0-9][0-9a-zA-Z.+-]{0,63}", version)
        else UNKNOWN,
        "manifestSha256": _digest(manifest),
        "skillSha256": _digest(_read(path / skill)),
        "staleSkill": stale,
    }


def _plugins(
    env: Mapping[str, str], locations: InstallLocations
) -> tuple[dict[str, Any], list[str]]:
    inventory: dict[str, Any] = {}
    warnings = []
    for host in PLUGIN_HOSTS:
        override = {
            "claude": "CLAUDE_CONFIG_DIR",
            "codex": "CODEX_HOME",
            "copilot": "COPILOT_HOME",
        }[host]
        home = Path(env.get(override) or locations.home / f".{host}")
        cache = home / "plugins"
        if host != "copilot":
            cache /= "cache"
        name = "pitwall" if host == "claude" else f"pitwall-{host}"
        paths = {
            p.resolve()
            for n in (name, name.replace("pitwall", "subagent-model-routing"))
            for pattern in (n, f"*/{n}", f"*/{n}/*")
            for p in cache.glob(pattern)
            if (p / _MANIFEST[host]).is_file()
        }
        local = locations.plugins / host
        installed = _plugin(host, local) if local.is_dir() else None
        cached = [
            {**_plugin(host, p), "managedCache": p.name == name or p.parent.name == name}
            for p in sorted(paths)
        ]
        inventory[host] = {"installed": installed or UNKNOWN, "cached": cached}
        if len(paths) > 1:
            warnings.append(f"duplicate {host} plugin copies")
        for item in [*cached, installed]:
            if item and (
                item["staleSkill"]
                or item["manifestSha256"]
                != _digest(_read(plugins_source() / host / _MANIFEST[host]))
            ):
                warnings.append(f"stale {host} plugin or skill")
                break
    return inventory, warnings


def _mcode_version(env: Mapping[str, str], home: Path) -> str:
    """Read only the package manifest, never invoke a client or open its account store."""
    binary = (
        env.get("MCODE_BIN")
        or shutil.which("mcode", path=env.get("PATH", ""))
        or home / ".minimax-code/bin/mcode"
    )
    path = Path(binary)
    if not path.is_file():
        return "absent"
    for parent in path.resolve().parents[:4]:
        for manifest in (
            parent / "package.json",
            parent / "lib/node_modules/@minimax-ai/code/package.json",
        ):
            try:
                data = json.loads(_read(manifest))
            except ValueError, RecursionError:
                continue
            if isinstance(data, dict) and data.get("name") == "@minimax-ai/code":
                version = data.get("version")
                if isinstance(version, str) and re.fullmatch(r"\d+\.\d+\.\d+", version):
                    return version
    return UNKNOWN


def inspect_build(env: Mapping[str, str]) -> tuple[dict[str, Any], list[str], bool]:
    locations = InstallLocations.for_home(default_home(env), env)
    plugins, warnings = _plugins(env, locations)
    mcode = _mcode_version(env, locations.home)
    if mcode == "0.6.12":
        warnings.append(
            "mcode 0.6.12 requires --model minimax/MiniMax-M3.1-Flash-Preview or a separate client upgrade to 0.6.13+ for Flash"
        )
    elif mcode == UNKNOWN:
        warnings.append(
            "check mcode version separately; 0.6.12 requires minimax/MiniMax-M3.1-Flash-Preview"
        )
    commands = _candidates(env)
    entry = Path(sys.argv[0])
    executable = (
        str(entry.resolve())
        if entry.name == "pitwall" and entry.is_file()
        else str(Path(sys.executable).resolve())
    )
    if len(commands) > 1 or (commands and entry.name == "pitwall" and executable != commands[0]):
        warnings.append("check pitwall PATH precedence")
    shim = locations.scripts / ROUTE_SHIM
    canonical = os.access(shim, os.X_OK) and _read(shim) == shim_script(ROUTE_SHIM).encode()
    if shim.exists() and not canonical:
        warnings.append("unrecognized route shim")
    package = _target_package(Path(commands[0])) if commands else None
    active = _identity(package) if package else {}
    running = _identity(_PACKAGE)
    if active and active != running:
        warnings.append("PATH build differs from running build")
    config = profiles_path(env)
    grouped: bool | str
    adaptive: bool | str
    try:
        if config.exists():
            parsed = profiles_toml.parse(config.read_text(encoding="utf-8"))
            grouped = "groups" in parsed
            adaptive = _adaptive_configured(parsed)
        else:
            grouped = False
            adaptive = False
    except OSError, ValueError:
        grouped = UNKNOWN
        adaptive = UNKNOWN
        warnings.append("cannot determine profile requirements")
    incompatible = (grouped is True and active.get("routeGroups") is False) or (
        adaptive is True and active.get("adaptiveGroups") is False
    )
    if grouped is True and active.get("routeGroups", UNKNOWN) == UNKNOWN:
        warnings.append("PATH group support unknown")
    if adaptive is True and active.get("adaptiveGroups", UNKNOWN) == UNKNOWN:
        warnings.append("PATH adaptive group support unknown")
    details = {
        **running,
        "packageVersion": __version__ if __version__ != "0+unknown" else UNKNOWN,
        "executable": executable,
        "packagePath": str(_PACKAGE),
        "mcodeVersion": mcode,
        "schemaRange": {
            "profiles": [1, 1],
            "dispatchResult": [1, 1],
            "outcome": [2, 2],
            "doctor": [1, 1],
        },
        "pathCandidates": commands,
        "pathBuild": active or UNKNOWN,
        "routeShim": str(shim),
        "shimTarget": commands[0] if canonical and commands else UNKNOWN,
        "groupsConfigured": grouped,
        "adaptiveConfigured": adaptive,
        "plugins": plugins,
        "warnings": warnings,
    }
    return details, warnings, incompatible
