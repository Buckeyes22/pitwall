"""A bisect or a multi-commit sequencer is an operation in progress (C15).

A checkout that is mid-bisect (or holds a ``.git/sequencer`` directory from a
multi-commit cherry-pick or revert) must not be fast-forwarded by ``land``, and
``merge_task`` must refuse to merge into an integration worktree in that state.
Both preconditions name the operation in their detail.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from pitwall.agents import landing as landing_module
from pitwall.agents import merge as merge_module
from pitwall.agents.evidence import EvidenceEntry, EvidenceStore, GateRunLog
from pitwall.agents.gate_config import GateCommand, GateConfig
from pitwall.agents.landing import land
from pitwall.agents.merge import ensure_integration, merge_task
from pitwall.agents.queue_store import queue_directory
from pitwall.agents.run_store import state_root, utc_now

QUEUE_ID = "queue-1"
TASK_ID = "T-001"
DISPATCH_ID = "dispatch-1"
BASE_BRANCH = "main"

GIT_ENV = {
    **os.environ,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_TERMINAL_PROMPT": "0",
}


def git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
        env=GIT_ENV,
    )
    return result.stdout.strip()


def make_repo(path: Path) -> Path:
    path.mkdir(parents=True)
    git(path, "init", "-q", "-b", BASE_BRANCH)
    git(path, "config", "user.email", "marker-tests@example.invalid")
    git(path, "config", "user.name", "Marker Tests")
    (path / "file.txt").write_text("base\n", encoding="utf-8")
    git(path, "add", "file.txt")
    git(path, "commit", "-q", "-m", "initial")
    return path


def add_branch(repo: Path, name: str, files: dict[str, str]) -> str:
    git(repo, "checkout", "-q", "-b", name, BASE_BRANCH)
    try:
        for filename, text in files.items():
            (repo / filename).write_text(text, encoding="utf-8")
            git(repo, "add", filename)
        git(repo, "commit", "-q", "-m", f"work on {name}")
        return git(repo, "rev-parse", "HEAD")
    finally:
        git(repo, "checkout", "-q", BASE_BRANCH)


def make_env(tmp_path: Path) -> dict[str, str]:
    return {
        "PITWALL_AGENTS_STATE_HOME": str(tmp_path / "state"),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
    }


def make_config() -> GateConfig:
    return GateConfig(
        quick=(GateCommand(argv=(sys.executable, "-c", "raise SystemExit(0)")),),
        full=(),
        setup=(),
    )


def record_evidence(store: EvidenceStore, sha: str, config: GateConfig) -> EvidenceEntry:
    entry = EvidenceEntry(
        sha=sha,
        clean=True,
        kind="quick",
        commands=tuple({"argv": list(cmd.argv), "exitCode": 0} for cmd in config.quick),
        setup_hash=config.setup_hash(),
        writer="orchestrator",
        task_id=TASK_ID,
        dispatch_id=DISPATCH_ID,
        round=0,
        at=utc_now(),
        changed_paths=(),
        green=True,
        tampered=False,
    )
    store.append(entry)
    return entry


def integration_path(env: dict[str, str]) -> Path:
    return state_root(env) / "integration" / QUEUE_ID


def land_merge(
    env: dict[str, str],
    repo: Path,
    store: EvidenceStore,
    log: GateRunLog,
    config: GateConfig,
) -> landing_module.LandOutcome:
    return land(
        env,
        repo,
        queue_id=QUEUE_ID,
        base_branch=BASE_BRANCH,
        config=config,
        store=store,
        log=log,
    )


def merge(
    env: dict[str, str],
    repo: Path,
    store: EvidenceStore,
    log: GateRunLog,
    config: GateConfig,
    *,
    delivery_sha: str,
) -> merge_module.MergeOutcome:
    return merge_task(
        env,
        repo,
        queue_id=QUEUE_ID,
        task_id=TASK_ID,
        branch="task-a",
        delivery_sha=delivery_sha,
        config=config,
        store=store,
        log=log,
        dispatch_id=DISPATCH_ID,
    )


def prepare_merged_task(
    env: dict[str, str],
    repo: Path,
    store: EvidenceStore,
    log: GateRunLog,
    config: GateConfig,
) -> str:
    """Deliver one task, merge it, and return the integration tip."""

    base_sha = git(repo, "rev-parse", BASE_BRANCH)
    delivery_sha = add_branch(repo, "task-a", {"a.txt": "a\n"})
    record_evidence(store, delivery_sha, config)
    ensure_integration(env, repo, queue_id=QUEUE_ID, base_sha=base_sha)
    outcome = merge(env, repo, store, log, config, delivery_sha=delivery_sha)
    assert outcome.status == "merged", outcome
    return git(integration_path(env), "rev-parse", "HEAD")


def test_land_refuses_while_a_bisect_is_in_progress(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)
    store = EvidenceStore(queue_directory(env, repo))
    log = GateRunLog(queue_directory(env, repo))
    config = make_config()

    git(repo, "bisect", "start")
    base_before = git(repo, "rev-parse", BASE_BRANCH)

    outcome = land_merge(env, repo, store, log, config)

    assert outcome.status == "refused", outcome
    assert "bisect" in outcome.detail
    assert git(repo, "rev-parse", BASE_BRANCH) == base_before

    git(repo, "bisect", "reset")


def test_land_refuses_with_a_sequencer_directory(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)
    store = EvidenceStore(queue_directory(env, repo))
    log = GateRunLog(queue_directory(env, repo))
    config = make_config()

    (repo / ".git" / "sequencer").mkdir()
    base_before = git(repo, "rev-parse", BASE_BRANCH)

    outcome = land_merge(env, repo, store, log, config)

    assert outcome.status == "refused", outcome
    assert "sequencer" in outcome.detail
    assert git(repo, "rev-parse", BASE_BRANCH) == base_before


def test_merge_precheck_refuses_while_a_bisect_is_in_progress(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    base_sha = git(repo, "rev-parse", BASE_BRANCH)
    delivery_sha = add_branch(repo, "task-a", {"a.txt": "a\n"})
    env = make_env(tmp_path)
    store = EvidenceStore(queue_directory(env, repo))
    log = GateRunLog(queue_directory(env, repo))
    config = make_config()
    record_evidence(store, delivery_sha, config)
    ensure_integration(env, repo, queue_id=QUEUE_ID, base_sha=base_sha)
    integration = integration_path(env)
    integration_tip = git(integration, "rev-parse", "HEAD")

    git(repo, "bisect", "start")

    outcome = merge(env, repo, store, log, config, delivery_sha=delivery_sha)

    assert outcome.status == "refused", outcome
    assert "bisect" in outcome.detail
    assert git(integration, "rev-parse", "HEAD") == integration_tip
    assert git(repo, "rev-parse", BASE_BRANCH) == base_sha

    git(repo, "bisect", "reset")


def test_clean_checkout_lands_normally(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)
    store = EvidenceStore(queue_directory(env, repo))
    log = GateRunLog(queue_directory(env, repo))
    config = make_config()

    tip = prepare_merged_task(env, repo, store, log, config)
    outcome = land_merge(env, repo, store, log, config)

    assert outcome.status == "landed", outcome
    assert git(repo, "rev-parse", BASE_BRANCH) == tip
