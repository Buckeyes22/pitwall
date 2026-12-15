"""Emergency rollback of adaptive order (R23-B).

The switch is a file. A dispatch that has already chosen its order finishes on
that order. The next dispatch, and only that one, falls back to configured order.
Run files, the pending group result, policy reservations, outcome labels and the
ledger are not rewritten by the switch.
"""

from __future__ import annotations

import json
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from pitwall.agents import adaptive, policy, profiles_resolve
from pitwall.agents.paths import state_root
from pitwall.agents.policy import scope_key
from tests.agents.shim_test_support import FIXTURE, ShimSandbox
from tests.agents.test_adaptive_order import (
    CLASS,
    EDGE_IN_20,
    GROUP,
    INSIDE_20,
    MEMBERS,
    PROMPT,
    _dispatch,
    _group_decision,
    _group_env,
    _promote,
    _switch_on,
    _write_group,
)
from tests.agents.test_observation_mode import _marker, _ranked_store

WORKFLOW = "wf-adapt"
TASK = "task-adapt"


@pytest.fixture
def sandbox() -> Iterator[ShimSandbox]:
    value = ShimSandbox()
    try:
        yield value
    finally:
        value.cleanup()


def _policy(sandbox: ShimSandbox, document: dict[str, Any]) -> Path:
    path = sandbox.root / "policy.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


def _hold(sandbox: ShimSandbox, release: Path, ready: Path) -> Path:
    """A qwen harness that records the call, signals ready, and waits for ``release``."""

    call_log = sandbox.root / "calls.log"
    harness = sandbox.bin / "qwen"
    harness.write_text(
        "#!/bin/sh\n"
        f'printf "%s\\n" "$*" >> "{call_log}"\n'
        f'printf "%s\\n" "$$" >> "{ready}"\n'
        f'while [ ! -f "{release}" ]; do /bin/sleep 0.02; done\n'
        f'exec "{sys.executable}" "{FIXTURE}" "$@"\n',
        encoding="utf-8",
    )
    harness.chmod(0o755)
    return call_log


def _files(root: Path, ledger: Path) -> dict[str, bytes]:
    found: dict[str, bytes] = {}
    if root.is_dir():
        for path in root.rglob("*"):
            if not path.is_file() or path.is_symlink():
                continue
            relative = path.relative_to(root).as_posix()
            if relative.startswith("adaptive/"):
                continue
            found[relative] = path.read_bytes()
    found["<ledger>"] = ledger.read_bytes() if ledger.is_file() else b""
    return found


def _wait_stable(root: Path, ledger: Path, timeout: float = 5.0) -> dict[str, bytes]:
    previous: dict[str, bytes] | None = None
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        current = _files(root, ledger)
        if previous is not None and current == previous:
            return current
        previous = current
        time.sleep(0.1)
    raise AssertionError("dispatch state did not settle while the provider was held")


def _reserved(env: dict[str, str]) -> int:
    scope = policy.PolicyScope(env, scope_key(workflow_id=WORKFLOW, task_id=TASK))
    if not scope.path.is_file():
        return 0
    document = json.loads(scope.path.read_text(encoding="utf-8"))
    return sum(1 for item in document.get("reservations", []) if item.get("state") == "reserved")


def test_concurrent_adapted_dispatches_never_exceed_the_policy_limit(
    sandbox: ShimSandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.agents.test_observation_mode import _routes

    routes = _routes(sandbox.root)
    # No per-member pid file: each dispatch's own FAKE_PID_FILE is the only marker.
    for member in MEMBERS:
        routes["models"][member]["env"].pop("FAKE_PID_FILE", None)
    routes["groups"][GROUP]["adaptive"] = {"classes": [CLASS], "cohortPercent": 20}
    sandbox.write_routes(routes)
    call_log = _hold(sandbox, sandbox.root / "release", sandbox.root / "ready")
    policy_path = _policy(sandbox, {"schemaVersion": 1, "maxAttempts": 3, "maxConcurrency": 1})
    _promote(monkeypatch)
    envs: list[dict[str, str]] = []
    for group_id, marker in ((INSIDE_20, "one.pid"), (EDGE_IN_20, "two.pid")):
        envs.append(
            _group_env(
                sandbox,
                group_id,
                PITWALL_AGENTS_WORKFLOW_ID=WORKFLOW,
                PITWALL_AGENTS_TASK_ID=TASK,
                FAKE_PID_FILE=str(sandbox.root / marker),
            )
        )
    _ranked_store(envs[0], state_root(envs[0]))
    _switch_on(envs[0])
    finished: list[tuple[str, int | BaseException]] = []
    peak = 0

    def run(env: dict[str, str]) -> None:
        group_id = env["PITWALL_AGENTS_DISPATCH_ID"]
        try:
            finished.append(
                (
                    group_id,
                    profiles_resolve.dispatch_profile(
                        [GROUP, str(sandbox.prompt(PROMPT)), f"--routing-policy={policy_path}"],
                        environ=env,
                    ),
                )
            )
        except Exception as exc:  # reason: a dispatch that raises is a failed assertion, not a hang
            finished.append((group_id, exc))

    threads = [threading.Thread(target=run, args=(env,)) for env in envs]
    for thread in threads:
        thread.start()
    try:
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            peak = max(peak, _reserved(envs[0]))
            alive = sum(thread.is_alive() for thread in threads)
            ready_lines = (
                (sandbox.root / "ready").read_text(encoding="utf-8").splitlines()
                if (sandbox.root / "ready").is_file()
                else []
            )
            if alive == 1 and len(ready_lines) == 1 and peak == 1:
                break
            time.sleep(0.05)
        else:
            raise AssertionError(f"dispatches did not overlap: finished={finished} peak={peak}")
        (sandbox.root / "release").write_text("go\n", encoding="utf-8")
        for thread in threads:
            thread.join(30)
    finally:
        if not (sandbox.root / "release").exists():
            (sandbox.root / "release").write_text("go\n", encoding="utf-8")
        for thread in threads:
            thread.join(5)

    assert all(isinstance(code, int) for _group_id, code in finished)
    assert sorted(code for _group_id, code in finished if isinstance(code, int)) == [0, 78]
    assert peak == 1
    assert len(call_log.read_text(encoding="utf-8").splitlines()) == 1
    assert sum((sandbox.root / name).exists() for name in ("one.pid", "two.pid")) == 1
    winner_id = next(group_id for group_id, code in finished if code == 0)
    winner = _group_decision(envs[0], winner_id)
    assert winner["adaptive"]["reason"] == "applied"
    assert winner["chosen"]["route"] == MEMBERS[2]


def test_switching_off_during_a_dispatch_keeps_its_order_and_the_next_is_configured(
    sandbox: ShimSandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = sandbox.root / "release"
    ready = sandbox.root / "ready"
    _write_group(sandbox)
    # The logging harness would return immediately. Hold the provider open instead.
    call_log = _hold(sandbox, release, ready)
    env = _group_env(
        sandbox,
        INSIDE_20,
        PITWALL_AGENTS_WORKFLOW_ID=WORKFLOW,
        PITWALL_AGENTS_TASK_ID=TASK,
    )
    _ranked_store(env, state_root(env))
    _switch_on(env)
    _promote(monkeypatch)
    policy_path = _policy(sandbox, {"schemaVersion": 1, "maxAttempts": 3})
    root = state_root(env)
    outcome: list[int | BaseException] = []

    def run() -> None:
        try:
            outcome.append(_dispatch(sandbox, env, f"--routing-policy={policy_path}"))
        except Exception as exc:  # reason: a dispatch that raises is a failed assertion, not a hang
            outcome.append(exc)

    thread = threading.Thread(target=run)
    thread.start()
    try:
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline and not ready.is_file():
            time.sleep(0.02)
        assert ready.is_file(), "the provider never started"
        assert thread.is_alive()
        before = _wait_stable(root, sandbox.ledger)
        assert not profiles_resolve.group_decision_path(env, INSIDE_20).exists()
        running = next(
            text
            for path, text in before.items()
            if path.startswith("groups/")
            and path.endswith(".json")
            and not path.endswith(".decision.json")
        )
        assert b'"terminalReason": "running"' in running
        adaptive.set_switch(env, "off", now="2026-12-15T00:00:01Z")
        after = _files(root, sandbox.ledger)
        assert after == before
        assert adaptive.switch_state(env) == "off"
        release.write_text("go\n", encoding="utf-8")
        thread.join(30)
    finally:
        if not release.exists():
            release.write_text("go\n", encoding="utf-8")
        thread.join(30)

    assert outcome == [0]
    decision = _group_decision(env, INSIDE_20)
    assert decision["adaptive"]["reason"] == "applied"
    assert decision["adaptive"]["appliedOrder"][0] == MEMBERS[2]
    assert decision["chosen"]["route"] == MEMBERS[2]
    assert _marker(sandbox.root, MEMBERS[2]).exists() is True
    assert _marker(sandbox.root, MEMBERS[0]).exists() is False

    # The same evidence would adapt again. The switch forces configured order.
    second_id = EDGE_IN_20
    second = _group_env(
        sandbox,
        second_id,
        PITWALL_AGENTS_WORKFLOW_ID=WORKFLOW,
        PITWALL_AGENTS_TASK_ID=TASK,
    )
    assert _dispatch(sandbox, second, f"--routing-policy={policy_path}") == 0
    nxt = _group_decision(second, second_id)
    assert nxt["adaptive"]["reason"] == "switch-off"
    assert nxt["adaptive"]["applied"] is False
    assert nxt["adaptive"]["appliedOrder"] == nxt["adaptive"]["configuredOrder"] == MEMBERS
    assert nxt["chosen"]["route"] == MEMBERS[0]
    assert _marker(sandbox.root, MEMBERS[0]).exists() is True
    assert len(call_log.read_text(encoding="utf-8").splitlines()) == 2
