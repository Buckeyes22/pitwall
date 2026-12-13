"""Pinned, offline upgrades of a staged Pitwall wheel. No host commands."""

from __future__ import annotations

import argparse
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
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from . import installation as install
from .build_identity import UNKNOWN, _target_package, inspect_build
from .installation import InstallationError, InstallLocations
from .mcp_registration import RegistrationError, plan_registration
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
    if report["pendingWorkflows"]:
        problems.append("finish or suspend pending workflows before switching")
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
    for host, inventory in details["plugins"].items():
        copies = inventory["cached"]
        if len(copies) > 1:
            problems.append(f"resolve duplicate {host} plugin caches before switching")
        elif copies:
            root = loc.plugins / host
            cache = Path(copies[0]["path"])
            if not cache.is_relative_to(home):
                problems.append(f"{host} cache outside home")
                continue
            for path, content in list(planned.items()):
                if path.is_relative_to(root):
                    copy = cache / path.relative_to(root)
                    expected[copy] = expected.get(path)
                    planned[copy] = content
    manifest["mcpCommand"] = str(launcher)
    for host, registration in manifest["mcpRegistrations"].items():
        try:
            plan = plan_registration(host, env, home, command=str(launcher))
        except RegistrationError, KeyError, ValueError:
            problems.append(f"cannot safely update {host} channel registration")
            continue
        if plan.commands:
            problems.append(
                f"{host} channel registration requires its host CLI; point it at the stable launcher separately"
            )
        elif plan.changed:
            expected[plan.path] = registration["installedSha256"]
            planned[plan.path] = plan.after.encode()
            registration["installedSha256"] = _hash(planned[plan.path])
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
        if found == _hash(data) and (not install._executable(path) or os.access(path, os.X_OK)):
            continue
        if found not in ("missing", expected.get(path)) and path != loc.manifest:
            problems.append(f"user-edited or unmanaged file: {path}")
        else:
            writes[path] = data
    report["changes"] = [str(p) for p in writes]
    if not problems:
        pin = [
            report,
            os.readlink(launcher),
            _file_id(profiles_path(env)),
            {str(p): [before[p], _hash(b)] for p, b in planned.items()},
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
    if not (launcher.parent / doc["old"]).is_file():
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
    doc = {"old": os.readlink(launcher), "new": str(candidate), "files": entries}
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
                    "pending workflows require the compatible reader; rollback suspended"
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
