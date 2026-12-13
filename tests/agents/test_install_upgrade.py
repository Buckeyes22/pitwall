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
