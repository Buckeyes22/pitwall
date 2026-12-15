"""Offline, read-only checks for the CLI and plugins that the route shim sees."""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

import pytest

from pitwall.agents import doctor
from pitwall.agents.build_identity import UNKNOWN
from pitwall.agents.installation import (
    GENERATED_FILES,
    REFERENCES,
    ROUTE_SHIM,
    generated_source,
    plugins_source,
    shim_script,
)


def candidate(prefix: Path, *, groups: bool, adaptive: bool | None = None) -> Path:
    command = prefix / "bin/pitwall"
    command.parent.mkdir(parents=True)
    command.write_text(f"#!/bin/sh\ntouch '{prefix}/executed'\n")
    command.chmod(0o700)
    package = prefix / "lib/python3.14/site-packages/pitwall"
    (package / "agents").mkdir(parents=True)
    fields = ["models", "endpoints", "harnesses", "defaults", "pitwall", "schemaVersion"]
    if groups:
        fields.append("groups")
    source = "known_sections = {" + ", ".join(map(repr, fields)) + "}\n"
    if adaptive is not None:
        keys = ["members", "adaptive"] if adaptive else ["members"]
        source += "unknown = set(block) - {" + ", ".join(map(repr, keys)) + "}\n"
    (package / "agents/profiles.py").write_text(source)
    (package / "REVISION").write_text(("f" if groups else "a") * 40)
    return command


def test_old_path_parser_rejects_even_plain_routes_until_groups_removed(tmp_path: Path) -> None:
    old = candidate(tmp_path / "old", groups=False)
    new = candidate(tmp_path / "new", groups=True)
    shim = tmp_path / ".claude/scripts" / ROUTE_SHIM
    shim.parent.mkdir(parents=True)
    shim.write_text(shim_script(ROUTE_SHIM))
    shim.chmod(0o700)
    config = tmp_path / "profiles.toml"
    plain = '[agents.profiles.models.a]\nmodel = "a"\n[agents.profiles.models.b]\nmodel = "b"\n'
    grouped = plain + '[agents.profiles.groups.g]\nmembers = ["a", "b"]\n'
    config.write_text(grouped)
    env = {
        "HOME": str(tmp_path),
        "PITWALL_AGENTS_PROFILES": str(config),
        "PATH": os.pathsep.join([str(old.parent), str(new.parent)]),
    }
    report = doctor.run_doctor(None, env, installation_only=True)
    check = next(c for c in report["checks"] if c["id"] == "runtime.build")
    assert check["status"] == "FAIL"
    assert "PITWALL_AGENTS_PROFILES" in check["remediation"]
    assert "plain profile" in check["remediation"]
    details = check["details"]
    assert details["shimTarget"] == str(old)
    assert details["pathCandidates"] == [str(old), str(new)]
    assert details["pathBuild"]["routeGroups"] is False
    assert details["pathBuild"]["buildRevision"] == "a" * 40
    assert details["routeGroups"] is True
    assert details["schemaRange"]["profiles"] == [1, 1]
    assert details["packageVersion"]
    assert len(details["registrySha256"]) == 64
    assert config.read_text() == grouped
    recovered = tmp_path / "plain.toml"
    recovered.write_text(plain)
    assert doctor._check_build({**env, "PITWALL_AGENTS_PROFILES": str(recovered)}).status == "WARN"
    upgraded = doctor._check_build({**env, "PATH": str(new.parent)})
    assert upgraded.status != "FAIL"
    assert upgraded.details and upgraded.details["pathBuild"]["routeGroups"] is True
    assert upgraded.details["pathBuild"]["parserSha256"] != details["pathBuild"]["parserSha256"]
    assert not list(tmp_path.rglob("executed"))


def test_adaptive_group_parser_and_configured_profiles(tmp_path: Path) -> None:
    """A PATH parser's group-key allowlist is read from source, and the profiles file reports the table."""
    profiles = tmp_path / "profiles.toml"
    plain = '[agents.profiles.models.a]\nmodel = "a"\n'
    grouped = plain + '[agents.profiles.groups.g]\nmembers = ["a", "b"]\n'
    opted = (
        grouped
        + '[agents.profiles.groups.g.adaptive]\nclasses = ["code-repair"]\ncohortPercent = 20\n'
    )
    old = candidate(tmp_path / "a4", groups=True, adaptive=False)
    current = candidate(tmp_path / "a5", groups=True, adaptive=True)
    unrecognized = candidate(tmp_path / "other", groups=True)

    def check(command: Path, text: str):
        profiles.write_text(text)
        return doctor._check_build(
            {
                "HOME": str(tmp_path),
                "PITWALL_AGENTS_PROFILES": str(profiles),
                "PATH": str(command.parent),
            }
        )

    lacking = check(old, opted)
    assert lacking.status == "FAIL"
    assert lacking.details
    assert lacking.details["adaptiveGroups"] is True
    assert lacking.details["pathBuild"]["adaptiveGroups"] is False
    assert lacking.details["pathBuild"]["routeGroups"] is True
    assert lacking.details["adaptiveConfigured"] is True
    assert "adaptive table" in lacking.summary
    assert lacking.remediation and "adaptive tables" in lacking.remediation

    supported = check(current, opted)
    assert supported.status != "FAIL"
    assert supported.details
    assert supported.details["pathBuild"]["adaptiveGroups"] is True
    assert supported.details["adaptiveConfigured"] is True
    assert "PATH adaptive group support unknown" not in supported.summary

    unknown = check(unrecognized, opted)
    assert unknown.status == "WARN"
    assert unknown.details
    assert unknown.details["pathBuild"]["adaptiveGroups"] == UNKNOWN
    assert unknown.details["adaptiveConfigured"] is True
    assert "PATH adaptive group support unknown" in unknown.summary

    absent = check(old, grouped)
    assert absent.status != "FAIL"
    assert absent.details
    assert absent.details["adaptiveConfigured"] is False
    assert "adaptive table" not in absent.summary

    no_groups = check(old, plain)
    assert no_groups.details
    assert no_groups.details["adaptiveConfigured"] is False

    profiles.write_text("[\n")
    broken = doctor._check_build(
        {
            "HOME": str(tmp_path),
            "PITWALL_AGENTS_PROFILES": str(profiles),
            "PATH": str(old.parent),
        }
    )
    assert broken.details
    assert broken.details["adaptiveConfigured"] == UNKNOWN
    assert broken.status != "FAIL"
    assert not list(tmp_path.rglob("executed"))


def test_missing_provenance_is_unknown_and_untrusted_values_stay_private(tmp_path: Path) -> None:
    config = tmp_path / "settings.toml"
    config.write_text('[agents.profiles.groups]\n[broker]\napi_key="fixture-private"\n')
    env = {
        "HOME": str(tmp_path),
        "PATH": str(tmp_path),
        "PITWALL_AGENTS_PROFILES": str(config),
        "TOKEN": "fixture-private",
    }
    before = set(tmp_path.rglob("*"))
    check = doctor._check_build(env)
    assert check.status == "WARN"
    assert check.details and check.details["pathBuild"] == UNKNOWN
    assert check.details["shimTarget"] == UNKNOWN
    assert "fixture-private" not in json.dumps(check.details)
    assert set(tmp_path.rglob("*")) == before


@pytest.mark.parametrize("host", ["codex", "claude", "copilot"])
def test_cached_skills_detect_same_version_drift_and_duplicates(tmp_path: Path, host: str) -> None:
    name = "pitwall" if host == "claude" else f"pitwall-{host}"
    cache = tmp_path / f".{host}/plugins"
    if host != "copilot":
        cache /= "cache"
    copy = cache / "pitwall-local" / name / "v1"
    shutil.copytree(plugins_source() / host, copy)
    (copy / REFERENCES).mkdir(exist_ok=True, parents=True)
    for file in GENERATED_FILES:
        shutil.copyfile(generated_source() / file, copy / REFERENCES / file)
    env = {
        "HOME": str(tmp_path),
        "PATH": str(tmp_path),
        "PITWALL_AGENTS_PROFILES": str(tmp_path / "absent"),
    }
    check = doctor._check_build(env)
    assert check.details
    record = check.details["plugins"][host]["cached"][0]
    assert record["version"] != UNKNOWN
    assert record["staleSkill"] is False
    duplicate = copy.with_name("v2")
    shutil.copytree(copy, duplicate)
    (duplicate / REFERENCES.parent / "SKILL.md").write_text("fixture-private")
    stale = doctor._check_build(env)
    assert stale.status == "WARN"
    assert stale.details and stale.details["plugins"][host]["cached"][1]["staleSkill"] is True
    assert f"duplicate {host}" in stale.summary
    assert f"stale {host}" in stale.summary
    assert "fixture-private" not in json.dumps(stale.details)
