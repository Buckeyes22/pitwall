"""CLI for the adaptive switch, explain's adaptive record, and route-group schemas."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import jsonschema
import pytest

from pitwall.agents import adaptive, adaptive_gate, cli, profiles, route_explain
from pitwall.agents.paths import state_root
from pitwall.agents.profiles import ProfilesError, validate_profiles
from pitwall.agents.registry import load_registry
from pitwall.agents.resources import read_resource_json
from tests.agents.test_observation_mode import (
    GROUP,
    MEMBERS,
    _explain_setup,
    _routes,
    _snapshot,
    _tree_digest,
)
from tests.agents.test_route_explain import (
    _base_env,
    _forbid_exec_and_network,
    _write_toml_profiles,
)

ROOT = Path(__file__).resolve().parents[2]
ROUTE_FIXTURES = ROOT / "tests" / "agents" / "fixtures" / "routes"
POSITIVE = ROUTE_FIXTURES / "positive" / "groups-adaptive.json"
GATE_FIXTURES = ROOT / "tests" / "fixtures" / "adaptive"
NEGATIVE_GROUPS = sorted((ROUTE_FIXTURES / "negative").glob("groups-*.json"))
NOTE = "note: no class is promoted; every group keeps configured order"


def _isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **extra: str) -> dict[str, str]:
    """A home, config and state root that are not the operator's."""

    env = _base_env(tmp_path, **extra)
    monkeypatch.setattr(os, "environ", env)
    return env


def _files(root: Path) -> dict[str, bytes]:
    if not root.exists():
        return {}
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def _switch(env: dict[str, str]) -> dict[str, Any]:
    document = json.loads(adaptive.switch_path(env).read_text(encoding="utf-8"))
    assert isinstance(document, dict)
    return document


def _schema_validator() -> jsonschema.Draft202012Validator:
    document = read_resource_json("schemas/routes.schema.json")
    jsonschema.Draft202012Validator.check_schema(document)
    return jsonschema.Draft202012Validator(document, format_checker=jsonschema.FormatChecker())


def _previous_explain(spec: str, snapshot_path: Path, *, json_output: bool) -> str:
    """What ``profiles resolve --explain`` printed before the adaptive section existed.

    The old command wrote the explain trace and nothing else. Regenerating that trace
    in this process keeps the snapshot clock, so the bytes can be compared exactly.
    """

    registry, config, home = cli._routes_context()
    snapshot = route_explain.load_snapshot(snapshot_path)
    trace = route_explain.explain(
        spec,
        env=os.environ,
        config=config,
        now=snapshot.now,
        policy=None,
        availability=snapshot,
        registry=registry,
        home=home,
    )
    if json_output:
        return json.dumps(trace, indent=2, sort_keys=True) + "\n"
    return route_explain.render_explain_text(trace)


def _explain(
    capsys: pytest.CaptureFixture[str], spec: str, snapshot_path: Path, *flags: str
) -> str:
    assert (
        cli.main(
            ["profiles", "resolve", spec, "--explain", "--snapshot", str(snapshot_path), *flags]
        )
        == 0
    )
    return capsys.readouterr().out


def test_status_text_lists_opted_in_groups_and_skips_the_rest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    env = _isolated(tmp_path, monkeypatch)
    routes = _routes(tmp_path)
    routes["groups"]["aaa-group"] = {
        "members": MEMBERS[:2],
        "adaptive": {"classes": ["other"]},
    }
    routes["groups"][GROUP]["adaptive"] = {
        "classes": ["tool-use", "extraction"],
        "cohortPercent": 7,
    }
    routes["groups"]["plain"] = {"members": MEMBERS[:2]}
    _write_toml_profiles(tmp_path, env, routes)

    assert cli.main(["adaptive", "status"]) == 0

    assert capsys.readouterr().out == (
        "switch: off\n"
        "group aaa-group: classes other cohort 10%\n"
        "group obs-group: classes tool-use,extraction cohort 7%\n"
        "no decisions\n"
    )


def test_status_text_names_a_verdict_and_an_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    env = _isolated(tmp_path, monkeypatch)
    report = GATE_FIXTURES / "report-promote.json"
    audit = GATE_FIXTURES / "audit-clean.json"
    assert (
        cli.main(["adaptive", "gate", "--report", str(report), "--audit", str(audit), "--record"])
        == 0
    )
    capsys.readouterr()
    decision = adaptive_gate.current_verdicts(env)["code-repair"]

    assert cli.main(["adaptive", "status"]) == 0
    assert capsys.readouterr().out == (
        "switch: off\n"
        "no opted-in groups\n"
        f"class code-repair: PROMOTE {decision.decision_id} {decision.policy_revision[:12]}\n"
    )

    adaptive.set_switch(env, "on", now="2026-12-15T00:00:00Z")
    env["PITWALL_AGENTS_ADAPTIVE"] = "off"
    assert cli.main(["adaptive", "status"]) == 0
    assert capsys.readouterr().out.splitlines()[0] == (
        "switch: on (overridden off by PITWALL_AGENTS_ADAPTIVE)"
    )


def test_status_json_is_the_status_document(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    env = _isolated(tmp_path, monkeypatch)
    routes = _routes(tmp_path)
    routes["groups"][GROUP]["adaptive"] = {"classes": ["code-repair"], "cohortPercent": 4}
    _write_toml_profiles(tmp_path, env, routes)

    assert cli.main(["adaptive", "status", "--json"]) == 0

    config = profiles.load_profiles(env, registry=load_registry())
    expected = adaptive.status_document(env, config)
    assert capsys.readouterr().out == json.dumps(expected, indent=2, sort_keys=True) + "\n"


def test_enable_notes_when_nothing_is_promoted_and_disable_clears_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    env = _isolated(tmp_path, monkeypatch)
    state = state_root(env)

    assert cli.main(["adaptive", "enable"]) == 0
    assert capsys.readouterr().out == f"adaptive switch: on\n{NOTE}\n"
    assert _switch(env)["state"] == "on"
    assert _files(state).keys() == {"adaptive/switch.json"}

    assert cli.main(["adaptive", "disable"]) == 0
    assert capsys.readouterr().out == "adaptive switch: off\n"
    assert _switch(env)["state"] == "off"
    assert _files(state).keys() == {"adaptive/switch.json"}


def test_enable_omits_the_note_when_a_class_is_promoted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    env = _isolated(tmp_path, monkeypatch)
    report = GATE_FIXTURES / "report-promote.json"
    audit = GATE_FIXTURES / "audit-clean.json"
    assert (
        cli.main(["adaptive", "gate", "--report", str(report), "--audit", str(audit), "--record"])
        == 0
    )
    capsys.readouterr()

    assert cli.main(["adaptive", "enable"]) == 0
    assert capsys.readouterr().out == "adaptive switch: on\n"
    assert _switch(env)["state"] == "on"


def test_disable_replaces_an_unreadable_switch_and_a_corrupt_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    env = _isolated(tmp_path, monkeypatch)
    path = adaptive.switch_path(env)
    path.parent.mkdir(parents=True)
    path.write_text("not json", encoding="utf-8")
    path.chmod(0)

    assert cli.main(["adaptive", "disable"]) == 0
    assert capsys.readouterr().out == "adaptive switch: off\n"
    assert _switch(env)["state"] == "off"
    assert path.stat().st_mode & 0o777 == 0o600

    path.write_text("{", encoding="utf-8")
    kept = path.parent / "decisions.jsonl"
    kept.write_bytes(b"keep\n")
    before = kept.read_bytes()

    assert cli.main(["adaptive", "disable"]) == 0
    assert _switch(env)["state"] == "off"
    assert kept.read_bytes() == before


def test_disable_creates_a_missing_state_directory_and_leaves_a_dispatch_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    env = _isolated(tmp_path, monkeypatch)
    state = state_root(env)
    assert not state.exists()

    assert cli.main(["adaptive", "disable"]) == 0
    assert capsys.readouterr().out == "adaptive switch: off\n"
    assert _files(state).keys() == {"adaptive/switch.json"}

    run = state / "runs" / "dispatch-1" / "run.json"
    run.parent.mkdir(parents=True)
    run.write_bytes(b'{"state":"running"}\n')
    before = _files(state)

    assert cli.main(["adaptive", "disable"]) == 0
    after = _files(state)
    assert set(after) == set(before)
    for name, content in before.items():
        if name != "adaptive/switch.json":
            assert after[name] == content
    assert json.loads(after["adaptive/switch.json"])["state"] == "off"


def test_invalid_profiles_block_status_but_not_the_switch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Status still needs the profiles file. ``enable`` and ``disable`` do not.

    This used to assert that ``status``, ``enable`` and ``disable`` all exited 78 and
    wrote nothing. That left the emergency rollback unable to clear the switch while
    a profiles file was invalid. ``disable`` now writes the switch and reads neither
    the profiles file nor the decision store. ``enable`` reads only the decision
    store, for the promotion note.
    """

    env = _isolated(tmp_path, monkeypatch)
    profiles_path = tmp_path / "profiles.toml"
    profiles_path.write_text("[agents.profiles\n", encoding="utf-8")
    env["PITWALL_AGENTS_PROFILES"] = str(profiles_path)

    assert cli.main(["adaptive", "status"]) == 78
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.count("\n") == 1
    assert captured.err.startswith("pitwall agents:")
    assert not state_root(env).exists()

    def _refuse_profiles(*_args: object, **_kwargs: object) -> dict[str, Any]:
        raise AssertionError("adaptive switch command read the profiles file")

    monkeypatch.setattr(profiles, "load_profiles", _refuse_profiles)
    monkeypatch.setattr(cli, "load_profiles", _refuse_profiles)
    reads = {"decisions": 0}
    real_load = adaptive_gate.load_decisions

    def _count_decisions(env_arg: dict[str, str]) -> list[object]:
        reads["decisions"] += 1
        return real_load(env_arg)

    monkeypatch.setattr(adaptive_gate, "load_decisions", _count_decisions)

    assert cli.main(["adaptive", "enable"]) == 0
    assert capsys.readouterr().out == f"adaptive switch: on\n{NOTE}\n"
    assert _switch(env)["state"] == "on"
    assert reads["decisions"] >= 1

    reads["decisions"] = 0
    assert cli.main(["adaptive", "disable"]) == 0
    assert capsys.readouterr().out == "adaptive switch: off\n"
    assert _switch(env)["state"] == "off"
    assert reads["decisions"] == 0


def test_status_distinguishes_an_empty_store_from_an_unreadable_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    env = _isolated(tmp_path, monkeypatch)
    _write_toml_profiles(tmp_path, env, _routes(tmp_path))

    assert cli.main(["adaptive", "status"]) == 0
    empty = capsys.readouterr().out
    assert empty.startswith("switch: off\n")
    assert empty.endswith("no decisions\n")

    path = adaptive_gate.decisions_path(env)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("not-json\n", encoding="utf-8")

    assert cli.main(["adaptive", "status"]) == 0
    broken = capsys.readouterr().out
    assert broken.startswith("switch: off\n")
    assert "decisions: unreadable (" in broken
    assert "is not JSON" in broken
    assert "no decisions" not in broken

    assert cli.main(["adaptive", "status", "--json"]) == 0
    document = json.loads(capsys.readouterr().out)
    assert document["switch"] == "off"
    assert isinstance(document["decisionsError"], str)
    assert "is not JSON" in document["decisionsError"]
    assert document["verdicts"] == {}


def test_explain_of_a_route_and_a_plain_group_matches_the_previous_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _forbid_exec_and_network(monkeypatch)
    env, snapshot_path = _explain_setup(tmp_path)
    monkeypatch.setattr(os, "environ", env)
    _snapshot(env, snapshot_path)

    for spec in (MEMBERS[0], GROUP, "no-such-model"):
        for json_output, flag in ((False, ()), (True, ("--json",))):
            previous = _previous_explain(spec, snapshot_path, json_output=json_output)
            assert _explain(capsys, spec, snapshot_path, *flag) == previous


def test_explain_appends_the_adaptive_decision_and_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _forbid_exec_and_network(monkeypatch)
    env = _base_env(tmp_path, PITWALL_AGENTS_TASK_CLASS="code-repair")
    routes = _routes(tmp_path)
    routes["groups"][GROUP]["adaptive"] = {"classes": ["code-repair"], "cohortPercent": 10}
    _write_toml_profiles(tmp_path, env, routes)
    monkeypatch.setattr(os, "environ", env)
    adaptive.set_switch(env, "on", now="2026-12-15T00:00:00Z")
    snapshot_path = tmp_path / "snapshot.json"
    _snapshot(env, snapshot_path)
    before = _tree_digest(tmp_path)
    previous = _previous_explain(GROUP, snapshot_path, json_output=False)
    previous_json = _previous_explain(GROUP, snapshot_path, json_output=True)

    text = _explain(capsys, GROUP, snapshot_path)
    payload = json.loads(_explain(capsys, GROUP, snapshot_path, "--json"))
    flagged = json.loads(
        _explain(capsys, GROUP, snapshot_path, "--json", "--task-class", "extraction")
    )

    from pitwall.agents.profiles_resolve import render_adaptive_text

    trace = json.loads(previous_json)
    assert text == previous + render_adaptive_text(payload["adaptive"])
    assert set(payload) == set(trace) | {"adaptive"}
    assert {key: payload[key] for key in trace} == trace
    assert payload["adaptive"]["reason"] == "no-promotion"
    assert flagged["adaptive"]["reason"] == "not-opted-in"
    assert _tree_digest(tmp_path) == before


def test_positive_groups_pass_the_schema_and_validate_profiles() -> None:
    document = json.loads(POSITIVE.read_text(encoding="utf-8"))
    _schema_validator().validate(document)

    normalized = validate_profiles(document, registry=load_registry())

    assert set(normalized["groups"]) == {"opted-in", "plain-pair"}
    assert "adaptive" not in normalized["groups"]["plain-pair"]
    assert normalized["groups"]["opted-in"]["adaptive"] == {
        "classes": ["code-repair", "extraction"],
        "cohortPercent": 15,
    }


@pytest.mark.parametrize("path", NEGATIVE_GROUPS, ids=lambda path: path.name)
def test_negative_group_fixtures_fail_the_schema_and_validate_profiles(path: Path) -> None:
    document = json.loads(path.read_text(encoding="utf-8"))
    assert _schema_validator().is_valid(document) is False

    base = json.loads(POSITIVE.read_text(encoding="utf-8"))
    base["groups"] = document["groups"]
    with pytest.raises(ProfilesError):
        validate_profiles(base, registry=load_registry())
