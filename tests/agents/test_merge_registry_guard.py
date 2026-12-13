"""The merge path refuses a delivery that changes the guard registry (spec 9.3).

The guard task never writes the registry: the runtime adds the entry after the
task merges. An executor that forges the registry file in its worktree must not
have that file merged onto the integration branch.

Each test drives a real Git repository in ``tmp_path``; the integration
worktree lives under the isolated agents state root.
"""

from __future__ import annotations

import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path

import pytest

from pitwall.agents import merge as merge_module
from pitwall.agents.evidence import EvidenceEntry, EvidenceStore, GateRunLog
from pitwall.agents.gate_config import GateCommand, GateConfig
from pitwall.agents.merge import (
    MergeOutcome,
    ensure_integration,
    merge_task,
)
from pitwall.agents.queue_store import queue_directory
from pitwall.agents.run_store import state_root, utc_now

QUEUE_ID = "queue-1"
TASK_ID = "T-001"
DISPATCH_ID = "dispatch-1"
DEFAULT_REGISTRY = ".pitwall/guards.json"
REGISTRY_DOCUMENT = '{"schemaVersion": 1, "guards": []}\n'


def git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def make_repo(path: Path) -> Path:
    path.mkdir(parents=True)
    git(path, "init", "-q", "-b", "main")
    git(path, "config", "user.email", "merge-tests@example.invalid")
    git(path, "config", "user.name", "Merge Tests")
    (path / "file.txt").write_text("base\n", encoding="utf-8")
    git(path, "add", "file.txt")
    git(path, "commit", "-q", "-m", "initial")
    return path


def add_branch(repo: Path, name: str, files: dict[str, str]) -> str:
    """Commit ``files`` on a branch from main, then return that commit sha."""

    git(repo, "checkout", "-q", "-b", name, "main")
    try:
        for filename, text in files.items():
            target = repo / filename
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
            git(repo, "add", filename)
        git(repo, "commit", "-q", "-m", f"work on {name}")
        return git(repo, "rev-parse", "HEAD")
    finally:
        git(repo, "checkout", "-q", "main")


def commit_on_main(repo: Path, files: dict[str, str]) -> None:
    """Commit ``files`` directly on ``main`` so they are present on the base."""

    for filename, text in files.items():
        target = repo / filename
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        git(repo, "add", filename)
    git(repo, "commit", "-q", "-m", "base setup")


def add_branch_operations(
    repo: Path,
    name: str,
    *,
    writes: dict[str, str] | None = None,
    renames: tuple[tuple[str, str], ...] = (),
    deletes: tuple[str, ...] = (),
) -> str:
    """Commit writes, renames and deletions on a branch from main; return its sha."""

    git(repo, "checkout", "-q", "-b", name, "main")
    try:
        for old, new in renames:
            (repo / new).parent.mkdir(parents=True, exist_ok=True)
            git(repo, "mv", old, new)
        for filename in deletes:
            git(repo, "rm", "-q", filename)
        for filename, text in (writes or {}).items():
            target = repo / filename
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
            git(repo, "add", filename)
        git(repo, "commit", "-q", "-m", f"work on {name}")
        return git(repo, "rev-parse", "HEAD")
    finally:
        git(repo, "checkout", "-q", "main")


def make_env(tmp_path: Path) -> dict[str, str]:
    return {"PITWALL_AGENTS_STATE_HOME": str(tmp_path / "state")}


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


def merge(
    env: dict[str, str],
    repo: Path,
    store: EvidenceStore,
    log: GateRunLog,
    config: GateConfig,
    *,
    branch: str = "task-a",
    delivery_sha: str,
) -> MergeOutcome:
    return merge_task(
        env,
        repo,
        queue_id=QUEUE_ID,
        task_id=TASK_ID,
        branch=branch,
        delivery_sha=delivery_sha,
        config=config,
        store=store,
        log=log,
        dispatch_id=DISPATCH_ID,
    )


def integration_path(env: dict[str, str]) -> Path:
    return state_root(env) / "integration" / QUEUE_ID


def write_config(env: dict[str, str], repo: Path, document: str) -> None:
    directory = queue_directory(env, repo)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "config.json").write_text(document, encoding="utf-8")


def test_a_delivery_that_changes_the_default_registry_is_refused(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    main_sha = git(repo, "rev-parse", "main")
    delivery_sha = add_branch(
        repo,
        "task-a",
        {
            DEFAULT_REGISTRY: '{"schemaVersion": 1, "guards": [{"taskId": "T-999"}]}\n',
        },
    )
    env = make_env(tmp_path)
    store = EvidenceStore(queue_directory(env, repo))
    log = GateRunLog(queue_directory(env, repo))
    config = make_config()
    record_evidence(store, delivery_sha, config)
    ensure_integration(env, repo, queue_id=QUEUE_ID, base_sha=main_sha)
    worktree = integration_path(env)
    before = git(worktree, "rev-parse", "HEAD")

    outcome = merge(env, repo, store, log, config, delivery_sha=delivery_sha)

    assert outcome.status == "refused"
    assert DEFAULT_REGISTRY in outcome.detail
    assert git(worktree, "rev-parse", "HEAD") == before
    assert not (worktree / DEFAULT_REGISTRY).exists()


def test_a_delivery_that_changes_a_configured_registry_path_is_refused(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    main_sha = git(repo, "rev-parse", "main")
    delivery_sha = add_branch(
        repo,
        "task-a",
        {"ops/guards.json": '{"schemaVersion": 1, "guards": []}\n'},
    )
    env = make_env(tmp_path)
    write_config(
        env,
        repo,
        '{"inspection": {"registryPath": "ops/guards.json"}}\n',
    )
    store = EvidenceStore(queue_directory(env, repo))
    log = GateRunLog(queue_directory(env, repo))
    config = make_config()
    record_evidence(store, delivery_sha, config)
    ensure_integration(env, repo, queue_id=QUEUE_ID, base_sha=main_sha)
    worktree = integration_path(env)
    before = git(worktree, "rev-parse", "HEAD")

    outcome = merge(env, repo, store, log, config, delivery_sha=delivery_sha)

    assert outcome.status == "refused"
    assert "ops/guards.json" in outcome.detail
    assert git(worktree, "rev-parse", "HEAD") == before
    assert not (worktree / "ops" / "guards.json").exists()


def test_a_delivery_touching_other_files_still_merges(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    main_sha = git(repo, "rev-parse", "main")
    delivery_sha = add_branch(repo, "task-a", {"notes.txt": "notes\n"})
    env = make_env(tmp_path)
    store = EvidenceStore(queue_directory(env, repo))
    log = GateRunLog(queue_directory(env, repo))
    config = make_config()
    record_evidence(store, delivery_sha, config)
    ensure_integration(env, repo, queue_id=QUEUE_ID, base_sha=main_sha)

    outcome = merge(env, repo, store, log, config, delivery_sha=delivery_sha)

    assert outcome.status == "merged"
    assert (integration_path(env) / "notes.txt").read_text(encoding="utf-8") == "notes\n"


def test_invalid_config_json_falls_back_to_the_default_path(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    main_sha = git(repo, "rev-parse", "main")
    delivery_sha = add_branch(
        repo,
        "task-a",
        {DEFAULT_REGISTRY: '{"schemaVersion": 1, "guards": []}\n'},
    )
    env = make_env(tmp_path)
    write_config(env, repo, "{not valid json")
    store = EvidenceStore(queue_directory(env, repo))
    log = GateRunLog(queue_directory(env, repo))
    config = make_config()
    record_evidence(store, delivery_sha, config)
    ensure_integration(env, repo, queue_id=QUEUE_ID, base_sha=main_sha)
    worktree = integration_path(env)
    before = git(worktree, "rev-parse", "HEAD")

    outcome = merge(env, repo, store, log, config, delivery_sha=delivery_sha)

    assert outcome.status == "refused"
    assert DEFAULT_REGISTRY in outcome.detail
    assert git(worktree, "rev-parse", "HEAD") == before


def test_registry_refusal_is_not_applied_to_a_nested_file_with_the_same_name(
    tmp_path: Path,
) -> None:
    repo = make_repo(tmp_path / "repo")
    main_sha = git(repo, "rev-parse", "main")
    delivery_sha = add_branch(
        repo,
        "task-a",
        {"docs/.pitwall/guards.json": '{"documentation": true}\n'},
    )
    env = make_env(tmp_path)
    store = EvidenceStore(queue_directory(env, repo))
    log = GateRunLog(queue_directory(env, repo))
    config = make_config()
    record_evidence(store, delivery_sha, config)
    ensure_integration(env, repo, queue_id=QUEUE_ID, base_sha=main_sha)

    outcome = merge(env, repo, store, log, config, delivery_sha=delivery_sha)

    assert outcome.status == "merged"
    nested = integration_path(env) / "docs" / ".pitwall" / "guards.json"
    assert nested.read_text(encoding="utf-8") == '{"documentation": true}\n'


def test_a_delivery_that_renames_the_registry_away_is_refused(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    commit_on_main(repo, {DEFAULT_REGISTRY: REGISTRY_DOCUMENT})
    main_sha = git(repo, "rev-parse", "main")
    delivery_sha = add_branch_operations(
        repo,
        "task-a",
        renames=((DEFAULT_REGISTRY, "docs/archived-guards.json"),),
    )
    env = make_env(tmp_path)
    store = EvidenceStore(queue_directory(env, repo))
    log = GateRunLog(queue_directory(env, repo))
    config = make_config()
    record_evidence(store, delivery_sha, config)
    ensure_integration(env, repo, queue_id=QUEUE_ID, base_sha=main_sha)
    worktree = integration_path(env)
    before = git(worktree, "rev-parse", "HEAD")

    outcome = merge(env, repo, store, log, config, delivery_sha=delivery_sha)

    assert outcome.status == "refused"
    assert DEFAULT_REGISTRY in outcome.detail
    assert git(worktree, "rev-parse", "HEAD") == before
    assert (worktree / DEFAULT_REGISTRY).read_text(encoding="utf-8") == REGISTRY_DOCUMENT
    assert not (worktree / "docs" / "archived-guards.json").exists()


def test_a_delivery_that_deletes_the_registry_is_refused(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    commit_on_main(repo, {DEFAULT_REGISTRY: REGISTRY_DOCUMENT})
    main_sha = git(repo, "rev-parse", "main")
    delivery_sha = add_branch_operations(repo, "task-a", deletes=(DEFAULT_REGISTRY,))
    env = make_env(tmp_path)
    store = EvidenceStore(queue_directory(env, repo))
    log = GateRunLog(queue_directory(env, repo))
    config = make_config()
    record_evidence(store, delivery_sha, config)
    ensure_integration(env, repo, queue_id=QUEUE_ID, base_sha=main_sha)
    worktree = integration_path(env)
    before = git(worktree, "rev-parse", "HEAD")

    outcome = merge(env, repo, store, log, config, delivery_sha=delivery_sha)

    assert outcome.status == "refused"
    assert DEFAULT_REGISTRY in outcome.detail
    assert git(worktree, "rev-parse", "HEAD") == before
    assert (worktree / DEFAULT_REGISTRY).read_text(encoding="utf-8") == REGISTRY_DOCUMENT


def test_a_delivery_that_renames_another_file_onto_the_registry_path_is_refused(
    tmp_path: Path,
) -> None:
    repo = make_repo(tmp_path / "repo")
    commit_on_main(repo, {"notes.txt": "notes\n"})
    main_sha = git(repo, "rev-parse", "main")
    delivery_sha = add_branch_operations(
        repo,
        "task-a",
        renames=(("notes.txt", DEFAULT_REGISTRY),),
    )
    env = make_env(tmp_path)
    store = EvidenceStore(queue_directory(env, repo))
    log = GateRunLog(queue_directory(env, repo))
    config = make_config()
    record_evidence(store, delivery_sha, config)
    ensure_integration(env, repo, queue_id=QUEUE_ID, base_sha=main_sha)
    worktree = integration_path(env)
    before = git(worktree, "rev-parse", "HEAD")

    outcome = merge(env, repo, store, log, config, delivery_sha=delivery_sha)

    assert outcome.status == "refused"
    assert DEFAULT_REGISTRY in outcome.detail
    assert git(worktree, "rev-parse", "HEAD") == before
    assert not (worktree / DEFAULT_REGISTRY).exists()
    assert (worktree / "notes.txt").read_text(encoding="utf-8") == "notes\n"


def test_an_unlistable_delivery_is_refused_with_a_clear_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = make_repo(tmp_path / "repo")
    main_sha = git(repo, "rev-parse", "main")
    delivery_sha = add_branch(repo, "task-a", {"notes.txt": "notes\n"})
    env = make_env(tmp_path)
    store = EvidenceStore(queue_directory(env, repo))
    log = GateRunLog(queue_directory(env, repo))
    config = make_config()
    record_evidence(store, delivery_sha, config)
    ensure_integration(env, repo, queue_id=QUEUE_ID, base_sha=main_sha)
    worktree = integration_path(env)
    before = git(worktree, "rev-parse", "HEAD")

    real_run_git = merge_module._run_git

    def failing_run_git(
        argv: list[str],
        *,
        cwd: Path,
        env: Mapping[str, str] | None = None,
        input_bytes: bytes | None = None,
        check: bool = True,
        capture: bool = True,
    ) -> subprocess.CompletedProcess[bytes]:
        if argv[:2] == ["diff", "--name-only"]:
            return subprocess.CompletedProcess(argv, 128, b"", b"fatal: bad revision\n")
        return real_run_git(
            argv,
            cwd=cwd,
            env=env,
            input_bytes=input_bytes,
            check=check,
            capture=capture,
        )

    monkeypatch.setattr(merge_module, "_run_git", failing_run_git)

    outcome = merge(env, repo, store, log, config, delivery_sha=delivery_sha)

    assert outcome.status == "refused"
    assert "cannot list the paths changed" in outcome.detail
    assert git(worktree, "rev-parse", "HEAD") == before
    assert not (worktree / "notes.txt").exists()
