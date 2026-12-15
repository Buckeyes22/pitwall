"""The queue's group member loop follows an opted-in adaptive decision (F6)."""

from __future__ import annotations

import builtins
import json
import os
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from pitwall.agents import adaptive, profiles, queue_runner, route_explain
from pitwall.agents.paths import state_root
from pitwall.agents.queue_runner import _normalize_queue, _runtime_config, run_queue
from pitwall.agents.registry import load_registry
from pitwall.agents.scheduler import AttemptOutcome
from tests.agents.profiles_fixture import write_profiles
from tests.agents.shim_test_support import ShimSandbox
from tests.agents.test_adaptive_order import (
    CLASS,
    GROUP,
    INSIDE_20,
    MEMBERS,
    _group_decision,
    _group_env,
    _Verdict,
    _write_group,
)
from tests.agents.test_adaptive_order import (
    _dispatch as shim_dispatch,
)
from tests.agents.test_observation_mode import _ranked_store
from tests.agents.test_queue_runner import QueueFixture, queue_task

PROFILES = {
    "models": {
        "a": {"model": "alpha/model-a", "harness": "opencode"},
        "b": {"model": "beta/model-b", "harness": "opencode"},
    }
}
TABLE = {"classes": ["code-repair", "extraction"], "cohortPercent": 20}
KEYS = (
    "applied",
    "reason",
    "decisionId",
    "policyRevision",
    "cohortPercent",
    "configuredOrder",
    "appliedOrder",
    "recommenderReasons",
)


@pytest.fixture
def sandbox() -> Any:
    value = ShimSandbox()
    try:
        yield value
    finally:
        value.cleanup()


@pytest.fixture
def fixture(tmp_path: Path) -> QueueFixture:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
    (repo / "seed.txt").write_text("seed\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "seed.txt"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "seed"], check=True)
    env = {
        "PITWALL_AGENTS_STATE_HOME": str(tmp_path / "state"),
        "HOME": str(tmp_path / "home"),
        "PATH": os.environ.get("PATH", ""),
        "PITWALL_AGENTS_PROFILES": str(tmp_path / "pitwall.toml"),
    }
    return QueueFixture(tmp_path, repo, env)


def _prepare(sandbox: ShimSandbox, *, table: bool = True) -> tuple[dict[str, str], Any, Any]:
    _write_group(sandbox, adaptive_table=table)
    env = _group_env(sandbox, INSIDE_20)
    env["PITWALL_AGENTS_PROFILES"] = str(sandbox.config / "pitwall" / "pitwall.toml")
    registry = load_registry()
    routes = profiles.load_profiles(env, registry=registry)
    return env, registry, routes


def _select(
    env: dict[str, str],
    registry: Any,
    routes: Any,
    *,
    group: str | None = None,
    group_id: str | None = None,
    task_class: str | None = None,
    members: list[str] | None = None,
) -> tuple[Any, ...]:
    return queue_runner._select_free_member(
        list(MEMBERS if members is None else members),
        routes=routes,
        registry=registry,
        env=env,
        now=datetime.now(UTC),
        group=group,
        group_id=group_id,
        task_class=task_class,
    )


def _imports_during(call: Any) -> list[str]:
    imported: list[str] = []
    real_import = builtins.__import__

    def tracking(name: str, *args: Any, **kwargs: Any) -> Any:
        imported.append(name)
        return real_import(name, *args, **kwargs)

    builtins.__import__ = tracking
    try:
        call()
    finally:
        builtins.__import__ = real_import
    return imported


def _adaptive_imports(names: list[str]) -> list[str]:
    forbidden = {"adaptive", "recommend", "pitwall.agents.adaptive", "pitwall.agents.recommend"}
    return [
        name for name in names if name in forbidden or name.endswith((".adaptive", ".recommend"))
    ]


def _record(**overrides: Any) -> dict[str, Any]:
    configured = list(overrides.pop("configured", ["a", "b"]))
    applied = list(overrides.pop("applied_order", list(reversed(configured))))
    record = {
        "applied": True,
        "reason": "applied",
        "decisionId": "dec-1",
        "policyRevision": "rev-1",
        "cohortPercent": 20,
        "configuredOrder": configured,
        "appliedOrder": applied,
        "recommenderReasons": ["cheaper"],
    }
    record.update(overrides)
    return record


def test_a_group_without_a_table_does_not_import_or_record(sandbox: ShimSandbox) -> None:
    env, registry, routes = _prepare(sandbox, table=False)
    seen = _imports_during(lambda: _select(env, registry, routes, group=GROUP, group_id=INSIDE_20))
    assert _adaptive_imports(seen) == []

    selected = _select(env, registry, routes, group=GROUP, group_id=INSIDE_20)
    plain = _select(env, registry, routes)
    assert selected[0]["name"] == plain[0]["name"] == MEMBERS[0]
    assert selected[3] is None
    assert plain[3] is None
    assert selected[1:] == plain[1:]


def test_opted_in_group_uses_and_records_the_applied_order(
    sandbox: ShimSandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    env, registry, routes = _prepare(sandbox)
    _ranked_store(env, state_root(env))
    adaptive.set_switch(env, "on")
    monkeypatch.setattr(adaptive, "_current_verdicts", lambda _env: {CLASS: _Verdict("PROMOTE")})

    concrete, _refusals, _allowed, record = _select(
        env, registry, routes, group=GROUP, group_id=INSIDE_20
    )
    assert shim_dispatch(sandbox, env) == 0
    shim_first = _group_decision(env, INSIDE_20)["chosen"]["route"]

    assert concrete["name"] == shim_first == MEMBERS[2]
    assert record["reason"] == "applied"
    assert record["applied"] is True
    assert record["appliedOrder"] == [MEMBERS[2], MEMBERS[1], MEMBERS[0]]
    assert record["configuredOrder"] == MEMBERS
    assert set(record) == set(KEYS)


def test_switch_off_keeps_configured_order(sandbox: ShimSandbox) -> None:
    env, registry, routes = _prepare(sandbox)
    adaptive.set_switch(env, "off")

    concrete, _refusals, _allowed, record = _select(
        env, registry, routes, group=GROUP, group_id=INSIDE_20
    )

    assert concrete["name"] == MEMBERS[0]
    assert record["reason"] == "switch-off"
    assert record["applied"] is False
    assert record["appliedOrder"] == record["configuredOrder"] == MEMBERS


def test_a_decision_exception_keeps_configured_order(
    sandbox: ShimSandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    env, registry, routes = _prepare(sandbox)

    def explode(**_kwargs: Any) -> dict[str, Any]:
        raise RuntimeError("adaptive failed")

    monkeypatch.setattr(adaptive, "decide_order", explode)
    concrete, _refusals, _allowed, record = _select(
        env, registry, routes, group=GROUP, group_id=INSIDE_20
    )

    assert concrete["name"] == MEMBERS[0]
    assert record["reason"] == "error"
    assert record["applied"] is False
    assert record["decisionId"] is None
    assert record["appliedOrder"] == record["configuredOrder"] == MEMBERS
    assert record["recommenderReasons"] == []


def test_the_queue_task_class_overrides_the_environment(
    sandbox: ShimSandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    env, registry, routes = _prepare(sandbox)
    seen: list[Any] = []

    def capture(**kwargs: Any) -> dict[str, Any]:
        seen.append(kwargs["task_class"])
        return _record(configured=list(kwargs["members"]), applied_order=list(kwargs["members"]))

    monkeypatch.setattr(adaptive, "decide_order", capture)
    _select(env, registry, routes, group=GROUP, group_id=INSIDE_20, task_class="extraction")
    assert (seen[-1].name, seen[-1].source) == ("extraction", "cli")

    _select(env, registry, routes, group=GROUP, group_id=INSIDE_20)
    assert (seen[-1].name, seen[-1].source) == (CLASS, "env")


def _configure(fixture: QueueFixture, *, adaptive_table: bool) -> None:
    groups: dict[str, Any] = {"g": {"members": ["a", "b"]}}
    if adaptive_table:
        groups["g"]["adaptive"] = dict(TABLE)
    write_profiles(Path(fixture.env["PITWALL_AGENTS_PROFILES"]), {**PROFILES, "groups": groups})


def test_normalize_persists_the_applied_order_and_a_plain_group_writes_nothing(
    fixture: QueueFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []

    def reverse(**kwargs: Any) -> dict[str, Any]:
        calls.append(kwargs["group"])
        return _record(configured=list(kwargs["members"]))

    monkeypatch.setattr(adaptive, "decide_order", reverse)
    _configure(fixture, adaptive_table=True)
    fixture.store.add([queue_task(title="grouped", mode="read", route={"group": "g"})])
    document = fixture.store.read()
    registry = load_registry()
    _normalize_queue(
        fixture.store, fixture.repo, document, _runtime_config(fixture.store, None), registry
    )

    saved = fixture.store.read()["tasks"][0]
    assert saved["adaptive"]["reason"] == "applied"
    assert saved["adaptive"]["appliedOrder"] == ["b", "a"]
    assert saved["adaptive"]["configuredOrder"] == ["a", "b"]
    assert saved["route"] == {"group": "g"}
    assert calls == ["g"]


def test_a_group_without_a_table_is_not_rewritten(
    fixture: QueueFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    def explode(**_kwargs: Any) -> dict[str, Any]:
        raise AssertionError("decide_order")

    monkeypatch.setattr(adaptive, "decide_order", explode)
    _configure(fixture, adaptive_table=False)
    fixture.store.add([queue_task(title="grouped", mode="read", route={"group": "g"})])
    document = fixture.store.read()
    normalized, _snapshots = _normalize_queue(
        fixture.store, fixture.repo, document, _runtime_config(fixture.store, None), load_registry()
    )
    assert normalized["tasks"]["T-001"]["route"]["name"] == "a"
    assert "adaptive" not in fixture.store.read()["tasks"][0]
    assert "taskClass" not in normalized["tasks"]["T-001"]


def test_a_run_uses_the_applied_member_and_copies_the_record_onto_the_group_result(
    fixture: QueueFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    def reverse(**kwargs: Any) -> dict[str, Any]:
        return _record(configured=list(kwargs["members"]))

    monkeypatch.setattr(adaptive, "decide_order", reverse)
    _configure(fixture, adaptive_table=True)
    fixture.store.add(
        [queue_task(title="grouped", mode="read", route={"group": "g"}, taskClass="code-repair")]
    )
    seen: list[dict[str, Any]] = []

    class Scripted:
        def __call__(
            self,
            task_id: str,
            task_value: Any,
            prompt: bytes,
            attempt: int,
            dispatch_id: str,
            workflow_id: str,
            workflow_dir: Path,
            run_env: dict[str, str],
            repo_root: Path,
        ) -> AttemptOutcome:
            seen.append({"route": dict(task_value["route"]), "env": dict(run_env)})
            return AttemptOutcome(dispatch_id, "succeeded", 0)

    result = run_queue(fixture.env, fixture.repo, runner=Scripted(), max_concurrency=1)
    task = result["tasks"]["T-001"]
    assert task["state"] == "succeeded", task
    assert [item["route"]["name"] for item in seen] == ["b"]
    assert seen[0]["env"]["PITWALL_AGENTS_TASK_CLASS"] == "code-repair"
    assert task["adaptive"]["appliedOrder"] == ["b", "a"]
    assert len(task["attempts"]) == 1
    document = json.loads(Path(task["groupResultPath"]).read_text(encoding="utf-8"))
    assert document["adaptive"]["appliedOrder"] == ["b", "a"]
    assert document["adaptive"]["reason"] == "applied"


def test_a_redaction_failure_stores_consistent_placeholders(
    fixture: QueueFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A redaction exception stores member-N names, the same N in both orders."""

    members = ["route-alpha", "route-beta"]

    def reverse(**kwargs: Any) -> dict[str, Any]:
        configured = [str(member) for member in kwargs["members"]]
        return _record(configured=configured, applied_order=list(reversed(configured)))

    def explode(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("redaction context failed")

    monkeypatch.setattr(adaptive, "decide_order", reverse)
    monkeypatch.setattr(route_explain, "_collect_redaction_context", explode)
    write_profiles(
        Path(fixture.env["PITWALL_AGENTS_PROFILES"]),
        {
            "models": {
                name: {"model": f"example/{name}", "harness": "opencode"} for name in members
            },
            "groups": {"g": {"members": members, "adaptive": dict(TABLE)}},
        },
    )
    fixture.store.add([queue_task(title="grouped", mode="read", route={"group": "g"})])
    document = fixture.store.read()
    _normalize_queue(
        fixture.store,
        fixture.repo,
        document,
        _runtime_config(fixture.store, None),
        load_registry(),
    )

    saved = fixture.store.read()["tasks"][0]["adaptive"]
    dumped = json.dumps(saved)
    assert saved["configuredOrder"] == ["member-1", "member-2"]
    assert saved["appliedOrder"] == ["member-2", "member-1"]
    for name in members:
        assert name not in dumped
