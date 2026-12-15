"""Disposable home rehearsal. Only inert providers and packaged local data."""

from __future__ import annotations

import json
import os
import shutil
from collections.abc import Iterator
from pathlib import Path

import pytest

from pitwall.agents import build_identity, installation
from pitwall.agents import installation_upgrade as upgrade
from pitwall.agents.installation import InstallationError, InstallLocations
from pitwall.agents.paths import state_root
from pitwall.agents.profiles import profiles_path
from tests.agents.shim_test_support import ShimSandbox
from tests.agents.test_route_groups import routes, start


@pytest.fixture
def staged(
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[tuple[ShimSandbox, dict[str, str], Path, Path, InstallLocations]]:
    sandbox = ShimSandbox()
    try:
        data = routes()
        del data["groups"]
        env = start(sandbox, data)
        launcher = sandbox.home / ".local/bin/pitwall"
        launcher.parent.mkdir(parents=True)
        old = sandbox.root / "old/bin/pitwall"
        old.parent.mkdir(parents=True)
        shutil.copy2(sandbox.bin / "pitwall", old)
        launcher.symlink_to(old)
        env["PATH"] = os.pathsep.join([str(launcher.parent), str(sandbox.bin)])
        installation.install(
            env,
            sandbox.home,
            harnesses=("codex",),
            plugin_hosts=(),
            runner=lambda _: pytest.fail("host command"),
        )
        loc = InstallLocations.for_home(sandbox.home, env)
        candidate = sandbox.root / "new/bin/pitwall"
        candidate.parent.mkdir(parents=True)
        shutil.copy2(old, candidate)
        package = sandbox.root / "new/src/pitwall"
        package.mkdir(parents=True)
        (package / "REVISION").write_text("a" * 40)
        monkeypatch.setattr(build_identity, "_PACKAGE", package)
        monkeypatch.setattr(
            upgrade, "_verify_wheel", lambda command: upgrade._hash(command.read_bytes())
        )
        yield sandbox, env, launcher, candidate, loc
    finally:
        sandbox.cleanup()


@pytest.mark.parametrize("groups", [False, True], ids=["october", "december"])
def test_rehearsal(staged, groups: bool) -> None:
    sandbox, env, launcher, candidate, loc = staged
    original = launcher.resolve()
    old = original.parent.parent
    package = old / "src/pitwall/agents"
    package.mkdir(parents=True)
    fields = '"models","schemaVersion"' + (',"groups"' if groups else "")
    (package / "profiles.py").write_text(f"known_sections = {{{fields}}}")
    shutil.copytree(installation.plugins_source(), old / "plugins")
    shutil.copytree(installation.generated_source(), package / "resources/generated")
    manifest = json.loads(loc.manifest.read_bytes())
    del manifest["fileHashes"]
    loc.manifest.write_text(json.dumps(manifest))
    skill = Path("codex") / installation.REFERENCES.parent / "SKILL.md"
    for base in (old / "plugins", loc.plugins):
        (base / skill).write_text("previous skill")
    cache = sandbox.home / ".codex/plugins/cache/pitwall-local/pitwall-codex/prior"
    shutil.copytree(loc.plugins / "codex", cache)
    missing = loc.plugins / "copilot/plugin.json"
    missing.unlink()
    snapshot_config = Path(manifest["mcpRegistrations"]["codex"]["path"])
    original_config = snapshot_config.read_bytes()
    sandbox.write_routes(routes())
    original_profiles = profiles_path(env).read_bytes()
    preview = upgrade.upgrade(env, candidate)
    assert not preview["blockers"], preview["blockers"]
    assert preview["build"]["pathBuild"]["routeGroups"] is groups
    assert preview["build"]["schemaRange"]["outcome"] == [2, 2]
    if not groups:
        assert "plain" in str(preview["build"]["warnings"])
    assert not missing.exists()
    assert not (state_root(env) / "upgrades").exists()
    assert preview["build"]["plugins"]["codex"]["cached"][0]["staleSkill"]
    assert str(missing) in preview["changes"]
    assert "sk-a" not in json.dumps(preview)
    pin = preview["sha256"]
    upgrade.upgrade(env, candidate, apply=pin)
    assert missing.is_file()
    assert launcher.resolve() == candidate
    assert str(launcher) in snapshot_config.read_text()
    backup = state_root(env) / "upgrades" / (pin + ".json")
    assert backup.stat().st_mode & 0o777 == 0o600
    assert backup.parent.stat().st_mode & 0o777 == 0o700
    assert str(profiles_path(env)) not in backup.read_text()
    fresh = (installation.plugins_source() / skill).read_bytes()
    assert (cache / installation.REFERENCES.parent / "SKILL.md").read_bytes() == fresh
    evidence = state_root(env) / "runs/after/outcome.json"
    evidence.parent.mkdir(parents=True)
    evidence.write_text('{"schemaVersion":2}')
    pending = state_root(env) / "workflows/demo/state.json"
    pending.parent.mkdir(parents=True)
    pending.write_text('{"status":"running"}')
    with pytest.raises(InstallationError, match="pending"):
        upgrade.upgrade(env, candidate, rollback=pin)
    pending.write_text('{"status":"succeeded"}')
    upgrade.upgrade(env, candidate, rollback=pin)
    assert launcher.resolve() == original
    assert not missing.exists()
    assert profiles_path(env).read_bytes() == original_profiles
    assert snapshot_config.read_bytes() == original_config
    assert (loc.plugins / skill).read_text() == "previous skill"
    assert evidence.is_file()
    if not groups:
        data = routes()
        del data["groups"]
        env["PITWALL_AGENTS_PROFILES"] = str(sandbox.root / "plain.toml")
        from tests.agents.profiles_fixture import write_profiles

        write_profiles(profiles_path(env), data)
    result = sandbox.run_route(["a", str(sandbox.prompt("hello"))], env=env)
    assert result.returncode == 0, result.stderr


_ADAPTIVE_ROLLBACK_WARNING = (
    "the previous parser rejects a group's adaptive table; remove the adaptive tables, "
    "or set PITWALL_AGENTS_PROFILES to a copy without them, before rollback"
)


def _write_path_parser(launcher: Path, source: str) -> None:
    package = launcher.resolve().parent.parent / "src/pitwall/agents"
    package.mkdir(parents=True, exist_ok=True)
    (package / "profiles.py").write_text(source)


def test_preview_warns_only_when_the_path_parser_rejects_adaptive(staged) -> None:
    """The rollback preview warns only when an adaptive table meets a parser that rejects it."""
    from tests.agents.profiles_fixture import write_profiles

    _, env, launcher, candidate, _ = staged
    older = 'known_sections = {"models", "schemaVersion", "groups"}\nunknown = set(block) - {"members"}\n'
    newer = (
        'known_sections = {"models", "schemaVersion", "groups"}\n'
        'unknown = set(block) - {"members", "adaptive"}\n'
    )
    for source, opted, warned in ((older, True, True), (older, False, False), (newer, True, False)):
        _write_path_parser(launcher, source)
        data = routes()
        if opted:
            data["groups"]["cheap-read"]["adaptive"] = {
                "classes": ["code-repair"],
                "cohortPercent": 20,
            }
        write_profiles(profiles_path(env), data)
        preview = upgrade.upgrade(env, candidate)
        warnings = preview["build"]["warnings"]
        assert preview["build"]["pathBuild"]["adaptiveGroups"] is (source == newer)
        assert preview["build"]["adaptiveConfigured"] is opted
        assert warnings.count(_ADAPTIVE_ROLLBACK_WARNING) == (1 if warned else 0)


def test_partial_install_restores_prior_state(staged, monkeypatch: pytest.MonkeyPatch) -> None:
    _, env, launcher, candidate, loc = staged
    old = launcher.resolve()
    prior = loc.manifest.read_bytes()
    missing = loc.scripts / "route-shim.sh"
    missing.unlink()
    pin = upgrade.upgrade(env, candidate)["sha256"]

    def fail_before_switch(*args):
        raise OSError("interrupted")

    monkeypatch.setattr(upgrade, "_switch", fail_before_switch)
    with pytest.raises(OSError, match="interrupted"):
        upgrade.upgrade(env, candidate, apply=pin)
    assert launcher.resolve() == old and not missing.exists()
    assert loc.manifest.read_bytes() == prior


def test_edited_files_broken_links_and_bad_pin(staged) -> None:
    _, env, launcher, candidate, loc = staged
    pin = upgrade.upgrade(env, candidate)["sha256"]
    candidate.write_text("different contents")
    with pytest.raises(InstallationError, match="preview"):
        upgrade.upgrade(env, candidate, apply=pin)
    shim = loc.scripts / "codex-shim.sh"
    shim.write_text("private changes")
    launcher.unlink()
    launcher.symlink_to("absent")
    report = upgrade.upgrade(env, candidate)
    assert "sha256" not in report
    assert "user-edited" in str(report["blockers"]) and "symlink" in str(report["blockers"])
    assert "private changes" not in json.dumps(report)
    assert shim.read_text() == "private changes"


def test_preview_mcode_does_not_execute_binary(staged) -> None:
    sandbox, env, _, candidate, _ = staged
    directory = sandbox.root / "npm"
    directory.mkdir()
    command = directory / "mcode"
    command.write_text("#!/bin/sh\nexit 99")
    (directory / "package.json").write_text('{"name":"@minimax-ai/code","version":"0.6.12"}')
    env["MCODE_BIN"] = str(command)
    profiles_path(env).write_text(
        '[agents.profiles.models.minimax]\nharness="mcode"\nmodel="minimax/MiniMax-M3.1-Flash"\n'
    )
    preview = upgrade.upgrade(env, candidate)
    assert "0.6.12" in str(preview["blockers"])
    assert "MiniMax-M3.1-Flash-Preview" in str(preview["build"]["warnings"])
    profiles_path(env).write_text(
        profiles_path(env).read_text().replace('Flash"', 'Flash-Preview"')
    )
    assert not upgrade.upgrade(env, candidate)["blockers"]


def test_preview_cli_refuses_failed_verification(
    staged, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from pitwall.agents import cli

    _, env, launcher, candidate, _ = staged
    original = launcher.resolve()

    def rejected(_: Path) -> str:
        raise InstallationError("invalid")

    monkeypatch.setattr(upgrade, "_verify_wheel", rejected)
    monkeypatch.setattr(upgrade.sys, "argv", [str(candidate)])
    monkeypatch.setattr(upgrade.os, "environ", env)
    assert cli.main(["install", "--preview"]) == 2
    report = json.loads(capsys.readouterr().out)
    assert "RECORD" in str(report["blockers"]) and "sha256" not in report
    assert launcher.resolve() == original


def test_rollback_refuses_later_edits(staged) -> None:
    _, env, launcher, candidate, loc = staged
    pin = upgrade.upgrade(env, candidate)["sha256"]
    upgrade.upgrade(env, candidate, apply=pin)
    manifest = json.loads(loc.manifest.read_bytes())
    config = Path(manifest["mcpRegistrations"]["codex"]["path"])
    config.write_text("user changes")
    with pytest.raises(InstallationError, match="edited since upgrade"):
        upgrade.upgrade(env, candidate, rollback=pin)
    assert config.read_text() == "user changes"
    assert launcher.resolve() == candidate


def test_shared_channels_only_change_owned_field_and_keep_backups(staged) -> None:
    sandbox, env, launcher, candidate, loc = staged
    previous = str(launcher.resolve())
    manifest = json.loads(loc.manifest.read_bytes())
    codex = Path(manifest["mcpRegistrations"]["codex"]["path"])
    codex.write_bytes(b"# unrelated preference\r\n" + codex.read_bytes().replace(b"\n", b"\r\n"))
    claude = sandbox.home / ".claude.json"
    entry = upgrade.mcp.render_entry("claude", previous)
    config = {"user": {"token": "fixture-private"}, "mcpServers": {"pitwall-channel": entry}}
    claude.write_bytes(json.dumps(config, indent=3).encode() + b"\r\n")
    manifest["mcpRegistrations"]["claude"] = {
        "path": str(claude),
        "created": True,
        "backup": None,
        "installedSha256": upgrade._hash(b""),
    }
    loc.manifest.write_text(json.dumps(manifest))
    prior = {p: p.read_bytes() for p in (codex, claude)}
    preview = upgrade.upgrade(env, candidate)
    assert not preview["blockers"]
    assert "fixture-private" not in json.dumps(preview)
    upgrade.upgrade(env, candidate, apply=preview["sha256"])
    updated = json.loads(loc.manifest.read_bytes())
    for name, file in [("codex", codex), ("claude", claude)]:
        registration = updated["mcpRegistrations"][name]
        assert registration["created"] is False and registration["installedSha256"] is None
        assert file.read_bytes() == prior[file].replace(previous.encode(), str(launcher).encode())
    upgrade.upgrade(env, candidate, rollback=preview["sha256"])
    assert all(file.read_bytes() == original for file, original in prior.items())


def test_repeat_upgrade_leaves_shared_channel_files_untouched(staged) -> None:
    sandbox, env, launcher, candidate, loc = staged
    preview = upgrade.upgrade(env, candidate)
    assert not preview["blockers"], preview["blockers"]
    upgrade.upgrade(env, candidate, apply=preview["sha256"])
    manifest = json.loads(loc.manifest.read_bytes())
    assert manifest["mcpCommand"] == str(launcher)
    # A user's own server runs the same launcher, so the channel command occurs twice.
    command = str(launcher)
    servers = {
        "pitwall-channel": upgrade.mcp.render_entry("claude", command),
        "pitwall_broker": {"type": "stdio", "command": command, "args": ["mcp", "serve", "broker"]},
    }
    config = {"user": {"token": "fixture-private"}, "mcpServers": servers}
    claude = sandbox.home / ".claude.json"
    claude.write_bytes(json.dumps(config, indent=3).encode() + b"\r\n")
    manifest["mcpRegistrations"]["claude"] = {
        "path": str(claude),
        "created": True,
        "backup": None,
        "installedSha256": upgrade._hash(b""),
    }
    loc.manifest.write_text(json.dumps(manifest))
    second = sandbox.root / "newer/bin/pitwall"
    second.parent.mkdir(parents=True)
    shutil.copy2(candidate, second)
    tracked = [claude, loc.manifest, *(Path(p) for p in manifest["files"])]

    def snapshot() -> dict[Path, bytes | None]:
        return {p: p.read_bytes() if p.is_file() else None for p in tracked}

    prior = snapshot()
    preview = upgrade.upgrade(env, second)
    assert not preview["blockers"], preview["blockers"]
    assert "fixture-private" not in json.dumps(preview)
    assert str(claude) not in preview["changes"]
    upgrade.upgrade(env, second, apply=preview["sha256"])
    assert launcher.resolve() == second
    assert claude.read_bytes() == prior[claude]
    upgrade.upgrade(env, second, rollback=preview["sha256"])
    assert launcher.resolve() == candidate
    assert snapshot() == prior


def _register_claude_channel(sandbox: ShimSandbox, loc: InstallLocations, command: str) -> Path:
    """A user-scope ``.claude.json`` that carries the pitwall channel entry.

    The file is a host's own: the upgrade only rewrites the channel entry, and
    only when the entry names the command the manifest recorded.
    """
    claude = sandbox.home / ".claude.json"
    entry = upgrade.mcp.render_entry("claude", command)
    config = {"user": {"token": "fixture-private"}, "mcpServers": {"pitwall-channel": entry}}
    claude.write_bytes(json.dumps(config, indent=3).encode() + b"\r\n")
    manifest = json.loads(loc.manifest.read_bytes())
    manifest["mcpRegistrations"]["claude"] = {
        "path": str(claude),
        "created": True,
        "backup": None,
        "installedSha256": upgrade._hash(b""),
    }
    loc.manifest.write_text(json.dumps(manifest))
    return claude


def _second_candidate(sandbox: ShimSandbox, candidate: Path) -> Path:
    """A staged wheel the upgrade can switch to, separate from the active CLI."""
    second = sandbox.root / "newer/bin/pitwall"
    second.parent.mkdir(parents=True)
    shutil.copy2(candidate, second)
    return second


def test_unwritten_host_config_does_not_stale_the_pin(staged) -> None:
    """A host config the upgrade does not write may change under it.

    Claude Code rewrites ``~/.claude.json`` whenever it runs, so pinning a
    channel that needs no retarget made every reviewed preview go stale
    before it could be applied.
    """
    sandbox, env, launcher, candidate, loc = staged
    first = upgrade.upgrade(env, candidate)
    assert not first["blockers"], first["blockers"]
    upgrade.upgrade(env, candidate, apply=first["sha256"])
    # The manifest now names the launcher, so a channel entry that already
    # names the launcher needs no retarget and the file is never written.
    claude = _register_claude_channel(sandbox, loc, str(launcher))
    second = _second_candidate(sandbox, candidate)
    preview = upgrade.upgrade(env, second)
    assert not preview["blockers"], preview["blockers"]
    assert str(claude) not in preview["changes"]
    pin = preview["sha256"]
    # The host rewrites its own config while the operator reviews the preview.
    data = json.loads(claude.read_bytes())
    data["recentSession"] = {"id": "unrelated"}
    claude.write_bytes(json.dumps(data, indent=3).encode() + b"\r\n")
    upgrade.upgrade(env, second, apply=pin)
    assert launcher.resolve() == second


def test_changed_host_config_needing_a_retarget_refuses(staged) -> None:
    """A channel entry that no longer names the managed command is not retargeted."""
    sandbox, env, launcher, candidate, loc = staged
    first = upgrade.upgrade(env, candidate)
    assert not first["blockers"], first["blockers"]
    upgrade.upgrade(env, candidate, apply=first["sha256"])
    claude = _register_claude_channel(sandbox, loc, str(launcher))
    second = _second_candidate(sandbox, candidate)
    preview = upgrade.upgrade(env, second)
    assert not preview["blockers"], preview["blockers"]
    pin = preview["sha256"]
    data = json.loads(claude.read_bytes())
    data["mcpServers"]["pitwall-channel"]["command"] = str(sandbox.root / "old/bin/pitwall")
    claude.write_bytes(json.dumps(data, indent=3).encode() + b"\r\n")
    with pytest.raises(InstallationError, match="preview"):
        upgrade.upgrade(env, second, apply=pin)
    assert launcher.resolve() == candidate


def test_written_file_changed_after_the_preview_refuses(staged) -> None:
    _, env, _, candidate, loc = staged
    missing = loc.plugins / "copilot/plugin.json"
    missing.unlink()
    preview = upgrade.upgrade(env, candidate)
    assert not preview["blockers"], preview["blockers"]
    assert str(missing) in preview["changes"]
    missing.write_bytes(b"# edited after the preview\n")
    with pytest.raises(InstallationError, match="preview"):
        upgrade.upgrade(env, candidate, apply=preview["sha256"])


def test_edited_profiles_refuse(staged) -> None:
    _, env, _, candidate, _ = staged
    preview = upgrade.upgrade(env, candidate)
    assert not preview["blockers"], preview["blockers"]
    profiles = profiles_path(env)
    profiles.write_bytes(profiles.read_bytes() + b"\n")
    with pytest.raises(InstallationError, match="preview"):
        upgrade.upgrade(env, candidate, apply=preview["sha256"])


def test_changed_launcher_target_refuses(staged) -> None:
    sandbox, env, launcher, candidate, _ = staged
    preview = upgrade.upgrade(env, candidate)
    assert not preview["blockers"], preview["blockers"]
    other = sandbox.root / "other/bin/pitwall"
    other.parent.mkdir(parents=True)
    shutil.copy2(launcher.resolve(), other)
    launcher.unlink()
    launcher.symlink_to(other)
    with pytest.raises(InstallationError, match="preview"):
        upgrade.upgrade(env, candidate, apply=preview["sha256"])


@pytest.mark.parametrize("host", upgrade.mcp.CHANNEL_HARNESSES)
def test_retarget_only_one_unchanged_channel(tmp_path: Path, host: str) -> None:
    env = {"HOME": str(tmp_path)}
    old = "/old/bin/pitwall"
    new = "/bin/pitwall"
    if host == "claude":
        entry = upgrade.mcp.render_entry(host, old)
        before = json.dumps({"mcpServers": {"pitwall-channel": entry}}).encode()
    else:
        before = upgrade.mcp.plan_registration(host, env, tmp_path, command=old).after.encode()
    assert upgrade._retarget(host, before, old, new) == before.replace(old.encode(), new.encode())
    with pytest.raises(ValueError):
        upgrade._retarget(host, before.replace(b'"serve"', b'"modified"'), old, new)
    with pytest.raises(ValueError):
        upgrade._retarget(host, before, old + "/other", new)


def test_retarget_rejects_ambiguous_command_or_unrelated_field(staged) -> None:
    _, env, launcher, candidate, loc = staged
    path = Path(json.loads(loc.manifest.read_bytes())["mcpRegistrations"]["codex"]["path"])
    original = path.read_bytes()
    old = str(launcher.resolve()).encode()
    for changed in [original, original.replace(old, b"/other/pitwall")]:
        path.write_bytes(changed + b"\n# " + old + b"\n")
        assert "codex" in str(upgrade.upgrade(env, candidate)["blockers"])
    claude = upgrade.mcp.render_entry("claude", old.decode())
    entry = json.dumps(claude).replace('"command":', '"command":"bad", "command":')
    with pytest.raises(ValueError, match="ambiguous"):
        upgrade._retarget(
            "claude",
            ('{"mcpServers":{"pitwall-channel":' + entry + "}}").encode(),
            old.decode(),
            str(launcher),
        )


def _shared_channel_file(home: Path, host: str, command: str, *, modified: bool = False) -> bytes:
    """The channel entry for *command*, which an unrelated part of the file repeats.

    JSON hosts carry a second server on the same command, as a user's ``pitwall_broker`` does;
    TOML and YAML hosts carry a comment naming it.
    """

    if host == "claude":
        entry = upgrade.mcp.render_entry(host, command)
        before = json.dumps({"mcpServers": {upgrade.mcp.CHANNEL_SERVER_NAME: entry}}).encode()
    else:
        before = upgrade.mcp.plan_registration(
            host, {"HOME": str(home)}, home, command=command
        ).after.encode()
    if modified:
        before = before.replace(b'"serve"', b'"modified"')
    if host in upgrade.mcp._TOML_HARNESSES or host in upgrade.mcp.CHANNEL_YAML_SECTION:
        return before + b"# started from " + command.encode() + b"\n"
    data = json.loads(before)
    upgrade.mcp._get_section(data, host)["pitwall_broker"] = {
        "command": command,
        "args": ["mcp", "serve", "broker"],
    }
    return (json.dumps(data, indent=2) + "\n").encode()


@pytest.mark.parametrize("host", upgrade.mcp.CHANNEL_HARNESSES)
def test_retarget_same_executable_keeps_file_with_unrelated_occurrences(
    tmp_path: Path, host: str
) -> None:
    command = "/bin/pitwall"
    before = _shared_channel_file(tmp_path, host, command)
    assert before.count(command.encode()) == 2
    assert upgrade._retarget(host, before, command, command) == before
    changed = _shared_channel_file(tmp_path, host, command, modified=True)
    with pytest.raises(ValueError, match="modified channel"):
        upgrade._retarget(host, changed, command, command)
    if host in upgrade.mcp.CHANNEL_YAML_SECTION:
        entry = upgrade.mcp.render_entry(host, command)
        key = next(name for name, value in entry.items() if value == command)
        duplicate = before.replace(
            f'"{key}":'.encode(), f'"{key}": "/other/pitwall", "{key}":'.encode()
        )
        assert duplicate != before
        with pytest.raises(ValueError, match="ambiguous"):
            upgrade._retarget(host, duplicate, command, command)


@pytest.mark.parametrize("host", upgrade.mcp.CHANNEL_HARNESSES)
def test_retarget_changed_executable_rejects_unrelated_occurrences(
    tmp_path: Path, host: str
) -> None:
    old = "/old/bin/pitwall"
    before = _shared_channel_file(tmp_path, host, old)
    with pytest.raises(ValueError, match="ambiguous channel executable"):
        upgrade._retarget(host, before, old, "/new/bin/pitwall")


def test_compatible_codex_overrides_and_side_by_side_legacy_cache(staged) -> None:
    sandbox, env, _, candidate, loc = staged
    root = loc.plugins / "codex"
    hooks = root / "hooks/hooks.json"
    script = root / "hooks/steer-gate.py"
    hooks.write_bytes(hooks.read_bytes().replace(b'"timeout": 15', b'"timeout": 75'))
    script.write_bytes(
        script.read_bytes().replace(
            b"TIMEOUT_SECONDS = 10", b"TIMEOUT_SECONDS = 60  # longer local timeout"
        )
    )
    cached = sandbox.home / ".codex/plugins/cache"
    current = cached / "pitwall-local/pitwall-codex/current"
    legacy = cached / "legacy" / f"{installation.REFERENCES.parent.name}-codex" / "older"
    shutil.copytree(root, current)
    shutil.copytree(root, legacy)
    old_skill = legacy / installation.REFERENCES.parent / "SKILL.md"
    old_skill.write_text("legacy content")
    protected = {
        p: p.read_bytes()
        for base in (root, current)
        for p in (base / "hooks/hooks.json", base / "hooks/steer-gate.py")
    }
    preview = upgrade.upgrade(env, candidate)
    assert "duplicate codex" in str(preview["build"]["warnings"])
    assert not preview["blockers"]
    assert set(preview["preservedHooks"]) == {str(p) for p in protected}
    assert not any(path.startswith(str(legacy)) for path in preview["changes"])
    upgrade.upgrade(env, candidate, apply=preview["sha256"])
    installation.uninstall(env, sandbox.home, runner=lambda _: pytest.fail("host command"))
    assert old_skill.read_text() == "legacy content"
    assert all(path.read_bytes() == data for path, data in protected.items())


@pytest.mark.parametrize("change", ["timeout", "logic", "matcher"])
def test_incompatible_steering_is_never_preserved(staged, change: str) -> None:
    _, env, _, candidate, loc = staged
    hooks = loc.plugins / "codex/hooks/hooks.json"
    gate = loc.plugins / "codex/hooks/steer-gate.py"
    hooks.write_bytes(hooks.read_bytes().replace(b'"timeout": 15', b'"timeout": 75'))
    gate.write_bytes(gate.read_bytes().replace(b"TIMEOUT_SECONDS = 10", b"TIMEOUT_SECONDS = 60"))
    if change == "timeout":
        hooks.write_bytes(hooks.read_bytes().replace(b'"timeout": 75', b'"timeout": 900'))
    elif change == "logic":
        gate.write_bytes(gate.read_bytes() + b"\nprint('edited')\n")
    else:
        hooks.write_bytes(hooks.read_bytes().replace(b'"matcher": "*"', b'"matcher": "Read"'))
    report = upgrade.upgrade(env, candidate)
    assert report["blockers"] and not report["preservedHooks"]


def test_duplicate_yaml_command_is_not_retargeted(tmp_path: Path) -> None:
    old = "/old/bin/pitwall"
    before = upgrade.mcp.plan_registration(
        "hermes", {"HOME": str(tmp_path)}, tmp_path, command=old
    ).after.encode()
    duplicate = before.replace(b'"command":', b'"command": "/other/pitwall", "command":')
    with pytest.raises(ValueError, match="ambiguous"):
        upgrade._retarget("hermes", duplicate, old, "/bin/pitwall")


def test_integral_toml_timeouts_keep_original_spelling():
    import re

    from pitwall.agents.installation_upgrade import _retarget
    from pitwall.agents.mcp_registration import render_entry

    before = re.sub(r"(timeout_sec\s*=\s*\d+)", r"\1.0", render_entry("codex", "/old")).encode()
    assert b".0" in before
    assert _retarget("codex", before, "/old", "/new") == before.replace(b"/old", b"/new")


@pytest.mark.parametrize("damage", ["queue", "permissions", "replacement"])
def test_rollback_requires_quiescence_and_intact_executable(staged, damage):
    _, env, launcher, candidate, loc = staged
    previous = launcher.resolve()
    pin = upgrade.upgrade(env, candidate)["sha256"]
    upgrade.upgrade(env, candidate, apply=pin)
    manifest = loc.manifest.read_bytes()
    if damage == "queue":
        path = state_root(env) / "queues" / "repo" / "queue.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"tasks": [{"state": "pending", "strictIdentity": True}]}))
    elif damage == "permissions":
        previous.chmod(0o600)
    else:
        previous.write_text("replaced")
    with pytest.raises(InstallationError, match="queue|executable"):
        upgrade.upgrade(env, candidate, rollback=pin)
    assert launcher.resolve() == candidate and loc.manifest.read_bytes() == manifest
