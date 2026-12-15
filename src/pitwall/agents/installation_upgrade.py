"""Pinned, offline upgrades of a staged Pitwall wheel. No host commands."""

from __future__ import annotations

import argparse
import ast
import base64
import fcntl
import hashlib
import importlib.metadata
import json
import os
import re
import shutil
import stat
import sys
import tomllib
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from . import installation as install
from . import mcp_registration as mcp
from . import yaml_channel
from .build_identity import UNKNOWN, _target_package, inspect_build
from .capability_inventory import CHANNEL_SERVER_NAME, CHANNEL_YAML_SECTION, channel_config_path
from .installation import InstallationError, InstallLocations
from .paths import state_root
from .profiles import ProfilesError, load_profiles, profiles_path
from .registry import load_registry

type Files = dict[Path, bytes]


def _hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _verify_wheel(candidate: Path) -> str:
    """Require the staged CLI's own package and verify its installed RECORD hashes."""
    package = Path(__file__).resolve().parents[1]
    dist = importlib.metadata.distribution("pitwall")
    if (
        _target_package(candidate) != package
        or Path(str(dist.locate_file("pitwall"))).resolve() != package
    ):
        raise InstallationError("run the absolute CLI from a separately staged wheel")
    hashes: dict[str, str] = {}
    for item in dist.files or ():
        if not str(item).startswith("pitwall/") or item.suffix == ".pyc":
            continue
        digest = hashlib.sha256(item.read_binary()).digest()
        if (
            not item.hash
            or item.hash.mode != "sha256"
            or item.hash.value != base64.urlsafe_b64encode(digest).decode().rstrip("=")
        ):
            raise InstallationError("staged wheel failed RECORD verification")
        hashes[str(item)] = digest.hex()
    if not {"pitwall/REVISION", "pitwall/agents/installation_upgrade.py"} <= hashes.keys():
        raise InstallationError("stage a stamped wheel with RECORD hashes")
    hashes["launcher"] = _hash(candidate.read_bytes())
    return _hash(json.dumps(hashes, sort_keys=True).encode())


def _pending(env: Mapping[str, str]) -> int:
    pending = 0
    for state in (state_root(env) / "workflows").glob("*/state.json"):
        try:
            data = json.loads(state.read_bytes())
            if not isinstance(data, dict) or data.get("status") not in {
                "succeeded",
                "cancelled",
                "failed",
            }:
                pending += 1
        except OSError, ValueError:
            pending += 1
    for queue in (state_root(env) / "queues").glob("*/queue.json"):
        try:
            tasks = json.loads(queue.read_bytes())["tasks"]
            if not isinstance(tasks, list):
                raise ValueError("invalid task list")
            pending += sum(
                1
                for task in tasks
                if not isinstance(task, dict)
                or task.get("state") not in {"succeeded", "merged", "cancelled"}
            )
        except OSError, ValueError, TypeError, KeyError:
            pending += 1
    return pending


def _legacy(locations: InstallLocations, launcher: Path) -> Files:
    """Prior manifests listed owned paths but no hashes. Recover expected bytes statically."""
    package = _target_package(launcher.resolve())
    if not package:
        return {}
    source = package / "agents/plugins"
    if not source.is_dir():
        source = package.parent.parent / "plugins"
    try:
        return install._plan_writes(
            source, locations, generated=package / "agents/resources/generated"
        )
    except OSError, InstallationError, ValueError, KeyError:
        return {}


def _file_id(path: Path) -> str:
    if path.is_symlink() or path.parent.resolve() != path.parent:
        raise InstallationError(f"refusing linked destination: {path}")
    if not path.exists():
        return "missing"
    if not path.is_file():
        raise InstallationError(f"expected a regular file: {path}")
    return _hash(path.read_bytes())


def _unique(items: list[tuple[str, Any]]) -> dict[str, Any]:
    obj = dict(items)
    if len(obj) != len(items):
        raise ValueError("ambiguous JSON")
    return obj


def _check_channel(host: str, content: bytes, command: str) -> None:
    """Reject changed channel settings, even where the old executable still occurs."""
    expected = mcp.render_entry(host, command)
    text = content.decode("utf-8")
    if host in mcp._TOML_HARNESSES:
        expected = tomllib.loads(expected)["mcp_servers"][CHANNEL_SERVER_NAME]
        entry = tomllib.loads(text)["mcp_servers"][CHANNEL_SERVER_NAME]
        # Hosts may serialize integral timeout seconds as TOML floats.
        for timeout_key in ("startup_timeout_sec", "tool_timeout_sec"):
            seconds = entry.get(timeout_key)
            if isinstance(seconds, float) and seconds.is_integer():
                entry[timeout_key] = int(seconds)
    elif host in CHANNEL_YAML_SECTION:
        section = CHANNEL_YAML_SECTION[host]
        entry = yaml_channel.read_entry(text, section, CHANNEL_SERVER_NAME)
        # safe_load keeps the last duplicate. Check the keys along this path
        # before trusting the effective command, including block-style rewrites.
        import yaml  # type: ignore[import-untyped]  # reason: PyYAML ships no type stubs

        node = yaml.compose(text, Loader=yaml.SafeLoader)
        for key in (section, CHANNEL_SERVER_NAME, None):
            if not isinstance(node, yaml.MappingNode):
                raise ValueError("invalid YAML channel")
            fields = _unique([(name.value, value) for name, value in node.value])
            if key is not None:
                node = fields[key]
    else:
        data = json.loads(text, object_pairs_hook=_unique)
        entry = mcp._get_section(data, host)[CHANNEL_SERVER_NAME]
    if json.dumps(entry, sort_keys=True) != json.dumps(expected, sort_keys=True):
        raise ValueError("modified channel")


def _retarget(host: str, before: bytes, old: str, new: str) -> bytes:
    """Change exactly one occurrence in a confirmed managed command field.

    A repeat upgrade finds the channel on the launcher already (``old == new``): the entry is
    still checked, then the file is returned unchanged, however often the launcher also occurs
    in entries the user owns.
    """
    _check_channel(host, before, old)
    if old == new:
        return before
    if not Path(old).is_absolute() or before.count(old.encode()) != 1:
        raise ValueError("ambiguous channel executable")
    after = before.replace(old.encode(), new.encode(), 1)
    _check_channel(host, after, new)
    if host in CHANNEL_YAML_SECTION:
        yaml_channel._check_result(
            before.decode(),
            after.decode(),
            CHANNEL_YAML_SECTION[host],
            CHANNEL_SERVER_NAME,
            mcp.render_entry(host, new),
        )
    return after


_WHEEL_URL = re.compile(
    rb"https://github\.com/Buckeyes22/pitwall/releases/download/v([0-9][0-9A-Za-z.]+)/pitwall-\1-py3-none-any\.whl"
)


def _timeout_overrides(root: Path, planned: Files) -> set[Path]:
    """Preserve only bounded Codex timeout increases with identical steering logic."""
    hooks = root / "hooks/hooks.json"
    gate = root / "hooks/steer-gate.py"
    if not all(p in planned and p.is_file() and not p.is_symlink() for p in (hooks, gate)):
        return set()
    try:
        existing = json.loads(hooks.read_bytes(), object_pairs_hook=_unique)
        outer = existing["hooks"]["PreToolUse"][0]["hooks"][0]
        timeout = outer["timeout"]
        outer["timeout"] = 15
        if (
            type(timeout) is not int
            or not 15 <= timeout <= 75
            or existing != json.loads(planned[hooks])
        ):
            return set()
        script = gate.read_bytes()
        seconds = re.search(rb"(?m)^TIMEOUT_SECONDS = ([0-9]+)\b", script)
        if not seconds or not 10 <= int(seconds[1]) <= min(timeout - 5, 60):
            return set()
        normalized = script[: seconds.start(1)] + b"10" + script[seconds.end(1) :]
        if not ast.compare(
            ast.parse(_WHEEL_URL.sub(b"release-url", normalized).decode()),
            ast.parse(_WHEEL_URL.sub(b"release-url", planned[gate]).decode()),
        ):
            return set()
        return {
            p for p, changed in ((hooks, timeout > 15), (gate, int(seconds[1]) > 10)) if changed
        }
    except OSError, ValueError, KeyError, IndexError, SyntaxError, TypeError, RecursionError:
        return set()


def _prepare(
    env: Mapping[str, str], candidate: Path
) -> tuple[dict[str, Any], Files, dict[Path, str]]:
    home = install.default_home(env).resolve()
    loc = InstallLocations.for_home(home, env)
    launcher = home / ".local/bin/pitwall"
    details, _, _ = inspect_build(env)
    problems: list[str] = []
    report: dict[str, Any] = {
        "build": details,
        "launcher": str(launcher),
        "candidate": str(candidate),
        "pendingWorkflows": _pending(env),
        "blockers": problems,
        "profiles": str(profiles_path(env)),
        "shims": {},
    }
    if (
        details["groupsConfigured"]
        and isinstance(details["pathBuild"], dict)
        and details["pathBuild"]["routeGroups"] is False
    ):
        details["warnings"].append(
            "the previous parser rejects groups even for plain profiles; set PITWALL_AGENTS_PROFILES to a plain copy before rollback"
        )
    if (
        details["adaptiveConfigured"]
        and isinstance(details["pathBuild"], dict)
        and details["pathBuild"]["adaptiveGroups"] is False
    ):
        details["warnings"].append(
            "the previous parser rejects a group's adaptive table; remove the adaptive tables, or set PITWALL_AGENTS_PROFILES to a copy without them, before rollback"
        )
    if report["pendingWorkflows"]:
        problems.append("finish or suspend pending workflows or queues before switching")
    if (
        not launcher.is_symlink()
        or not launcher.is_file()
        or shutil.which("pitwall", path=env.get("PATH", "")) != str(launcher)
    ):
        problems.append("restore the working user-local pitwall symlink first on PATH")
    if candidate == launcher.resolve():
        problems.append("stage the candidate separately from the active CLI")
    try:
        report["candidateSha256"] = _verify_wheel(candidate)
    except OSError, InstallationError, importlib.metadata.PackageNotFoundError:
        problems.append("stage a separate stamped wheel and verify its RECORD hashes")
    if details["buildRevision"] == UNKNOWN:
        problems.append("candidate lacks a build revision")
    try:
        profiles = load_profiles(env, registry=load_registry())
    except ProfilesError:
        profiles = {}
        problems.append("candidate cannot read the profiles; check them with doctor")
    if details["mcodeVersion"] == "0.6.12" and any(
        model.get("harness") == "mcode"
        and model.get("model") != "minimax/MiniMax-M3.1-Flash-Preview"
        for model in profiles.get("models", {}).values()
    ):
        problems.append(
            "pin Preview for mcode 0.6.12 or upgrade the client separately before switching"
        )
    manifest = install._read_manifest(loc)
    if not manifest:
        problems.append("missing install manifest; restore the prior installation first")
        return report, {}, {}
    planned = install._plan_writes(install.plugins_source(), loc)
    owned = {Path(p) for p in manifest["files"]}
    recorded = manifest.get("fileHashes", {})
    prior = _legacy(loc, launcher)
    expected = {p: recorded.get(str(p), _hash(prior[p]) if p in prior else None) for p in owned}
    manifest["fileHashes"] = {str(p): _hash(b) for p, b in planned.items()}
    manifest["files"] = sorted(str(p) for p in owned | planned.keys())
    manifest["directories"].extend(
        str(p)
        for p in install._missing_directories(list(planned))
        if str(p) not in manifest["directories"]
    )
    codex_roots = [loc.plugins / "codex"]
    for host, inventory in details["plugins"].items():
        # The standalone predecessor may be enabled side by side. Inventory
        # and warn in doctor, but never treat its files as this plugin's.
        copies = [item for item in inventory["cached"] if item["managedCache"]]
        if len(copies) > 1:
            problems.append(f"resolve duplicate {host} plugin caches before switching")
        elif copies:
            root = loc.plugins / host
            cache = Path(copies[0]["path"])
            if not cache.is_relative_to(home):
                problems.append(f"{host} cache outside home")
                continue
            if host == "codex":
                codex_roots.append(cache)
            for path, content in list(planned.items()):
                if path.is_relative_to(root):
                    copy = cache / path.relative_to(root)
                    expected[copy] = expected.get(path)
                    planned[copy] = content
    preserved = set().union(*(_timeout_overrides(root, planned) for root in codex_roots))
    report["preservedHooks"] = sorted(str(p) for p in preserved)
    for override in preserved:
        manifest["fileHashes"].pop(str(override), None)
    manifest["files"] = sorted(set(manifest["files"]) - set(report["preservedHooks"]))
    original = manifest["mcpCommand"]
    manifest["mcpCommand"] = str(launcher)
    for host, registration in manifest["mcpRegistrations"].items():
        try:
            path = channel_config_path(host, env, home)
            if str(path) != registration["path"] or not path.is_file() or path.is_symlink():
                raise ValueError("channel path has changed")
            prior_config = path.read_bytes()
            updated = _retarget(host, prior_config, original, str(launcher))
        except OSError, KeyError, ValueError, TypeError, RecursionError:
            problems.append(f"cannot safely update {host} channel registration")
            continue
        expected[path] = _hash(prior_config)
        planned[path] = updated
        if registration.get("installedSha256") == expected[path] and host != "claude":
            registration["installedSha256"] = _hash(updated)
        else:
            # Only the channel is ours. A future uninstall must keep this
            # shared file and its backups even when it is otherwise empty.
            registration["created"] = False
            registration["installedSha256"] = None
    planned[loc.manifest] = (json.dumps(manifest, indent=2) + "\n").encode()
    writes: Files = {}
    before: dict[Path, str] = {}
    for path, data in planned.items():
        try:
            found = _file_id(path)
        except InstallationError:
            problems.append(f"unsafe or linked destination: {path}")
            continue
        before[path] = found
        if path.parent == loc.scripts:
            report["shims"][path.name] = (
                "missing"
                if found == "missing"
                else "current"
                if found == _hash(data) and os.access(path, os.X_OK)
                else "changed"
            )
        if path in preserved or (
            found == _hash(data) and (not install._executable(path) or os.access(path, os.X_OK))
        ):
            continue
        if found not in ("missing", expected.get(path)) and path != loc.manifest:
            problems.append(f"user-edited or unmanaged file: {path}")
        else:
            writes[path] = data
    report["changes"] = [str(p) for p in writes]
    if not problems:
        # Pin the files the upgrade writes, not every file it plans. A host
        # config whose channel needs no retarget is not written, and its own
        # host rewrites it whenever it runs: pinning it made a reviewed preview
        # go stale before it could be applied. The report keeps the list of
        # writes, so a config that now needs a retarget changes the pin.
        pinned = {str(p): [before[p], _hash(b)] for p, b in writes.items()}
        pinned[str(loc.manifest)] = [before[loc.manifest], _hash(planned[loc.manifest])]
        pin = [
            report,
            os.readlink(launcher),
            _file_id(profiles_path(env)),
            pinned,
        ]
        report["sha256"] = _hash(json.dumps(pin, sort_keys=True).encode())
    return report, writes, before


def _switch(launcher: Path, target: str) -> None:
    temporary = launcher.with_name(".pitwall-" + uuid.uuid4().hex)
    temporary.symlink_to(target)
    try:
        os.replace(temporary, launcher)
    finally:
        temporary.unlink(missing_ok=True)


def _restore(snapshot: Path, launcher: Path) -> None:
    if (
        snapshot.is_symlink()
        or snapshot.stat().st_uid != os.getuid()
        or snapshot.stat().st_mode & 0o077
    ):
        raise InstallationError("snapshot must be private and owned by the current user")
    doc = json.loads(snapshot.read_bytes())
    previous = launcher.parent / doc["old"]
    if (
        not previous.is_file()
        or not os.access(previous, os.X_OK)
        or previous.is_symlink()
        or _hash(previous.read_bytes()) != doc.get("oldDigest")
    ):
        raise InstallationError("the previous executable is unavailable")
    if os.readlink(launcher) not in {doc["old"], doc["new"]}:
        raise InstallationError("launcher changed after upgrade")
    for entry in doc["files"]:
        path = Path(entry["path"])
        if _file_id(path) not in {entry["before"], entry["after"]}:
            raise InstallationError(f"edited since upgrade, refusing rollback: {path}")
        if (
            entry["before"] != "missing"
            and _hash(base64.b64decode(entry["bytes"])) != entry["before"]
        ):
            raise InstallationError("damaged backup")
    for entry in reversed(doc["files"]):
        path = Path(entry["path"])
        if entry["before"] == "missing":
            path.unlink(missing_ok=True)
        else:
            install._write_atomic(path, base64.b64decode(entry["bytes"]), entry["mode"])
    if os.readlink(launcher) != doc["old"]:
        _switch(launcher, doc["old"])


def _apply(
    snapshot: Path, launcher: Path, candidate: Path, writes: Files, before: dict[Path, str]
) -> None:
    entries = []
    for path, data in writes.items():
        found = _file_id(path)
        if found != before[path]:
            raise InstallationError("installation changed during upgrade")
        entries.append(
            {
                "path": str(path),
                "before": found,
                "after": _hash(data),
                "bytes": base64.b64encode(path.read_bytes()).decode() if path.exists() else "",
                "mode": stat.S_IMODE(path.stat().st_mode) if path.exists() else None,
            }
        )
    previous = launcher.parent / os.readlink(launcher)
    if previous.is_symlink() or not previous.is_file() or not os.access(previous, os.X_OK):
        raise InstallationError("the previous executable is unavailable")
    doc = {
        "old": os.readlink(launcher),
        "oldDigest": _hash(previous.read_bytes()),
        "new": str(candidate),
        "files": entries,
    }
    snapshot.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if snapshot.exists() and snapshot.read_bytes() != json.dumps(doc).encode():
        raise InstallationError("snapshot already exists; inspect the prior upgrade")
    install._write_atomic(snapshot, json.dumps(doc).encode(), 0o600)
    try:
        for path, data in writes.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            install._write_atomic(path, data, 0o755 if install._executable(path) else 0o600)
            if _file_id(path) != _hash(data):
                raise InstallationError("post-write hash mismatch")
        _switch(launcher, str(candidate))
    except BaseException:
        _restore(snapshot, launcher)
        raise


def upgrade(
    env: Mapping[str, str],
    candidate: Path,
    *,
    apply: str | None = None,
    rollback: str | None = None,
) -> dict[str, Any]:
    if apply is None and rollback is None:
        return _prepare(env, candidate)[0]
    pin = rollback if rollback is not None else apply
    if not pin or not re.fullmatch("[0-9a-f]{64}", pin):
        raise InstallationError("supply the SHA256 returned by --preview")
    launcher = install.default_home(env).resolve() / ".local/bin/pitwall"
    snapshot = state_root(env) / "upgrades" / (pin + ".json")
    if (
        launcher.parent.resolve() != launcher.parent
        or snapshot.parent.resolve() != snapshot.parent
        or snapshot.is_symlink()
    ):
        raise InstallationError("refusing linked launcher directory or backup location")
    fd = os.open(launcher.parent, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if rollback is not None:
            if _pending(env):
                raise InstallationError(
                    "pending workflows or queues require the compatible reader; rollback suspended"
                )
            _restore(snapshot, launcher)
            return {"restored": pin}
        report, writes, before = _prepare(env, candidate)
        if report.get("sha256") != pin:
            raise InstallationError("preview blocked or changed; rerun --preview")
        _apply(snapshot, launcher, candidate, writes, before)
        return {"upgraded": pin}
    finally:
        os.close(fd)


def upgrade_cli(args: argparse.Namespace) -> int:
    try:
        if args.harnesses or args.plugin_hosts:
            raise InstallationError("preview, upgrade and rollback cannot register hosts")
        report = upgrade(
            os.environ, Path(sys.argv[0]).resolve(), apply=args.upgrade, rollback=args.rollback
        )
    except InstallationError as exc:
        print(f"pitwall agents install: {exc}", file=sys.stderr)
        return 2
    except OSError, ValueError, KeyError, TypeError, AttributeError:
        print(
            "pitwall agents install: unreadable or malformed installation; check files and snapshot",
            file=sys.stderr,
        )
        return 2
    print(json.dumps(report, indent=2))
    return 2 if report.get("blockers") else 0
