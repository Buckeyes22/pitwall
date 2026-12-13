"""Runtime merges must survive a maintainer's commit hooks (audit item C02).

A ``commit-msg`` or ``pre-merge-commit`` hook (commitlint, conventional commits)
rejects the runtime's ``--no-ff`` merge commit. Git leaves ``MERGE_HEAD`` in
place, so the failure used to be reported as a content conflict and parked the
task as ``merge_conflict`` forever. The runtime merge passes ``--no-verify``, and
a merge commit that still cannot be created (for example signing is broken) is
reported as ``refused``, not as a conflict.

Each test drives a real Git repository in ``tmp_path``; the runtime-owned
integration worktree lives under the isolated agents state root.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from pitwall.agents import landing as landing_module
from pitwall.agents import merge as merge_module
from pitwall.agents.evidence import EvidenceEntry, EvidenceStore, GateRunLog
from pitwall.agents.gate_config import GateCommand, GateConfig
from pitwall.agents.landing import land
from pitwall.agents.merge import _commit_failure_detail, ensure_integration, merge_task
from pitwall.agents.queue_store import queue_directory
from pitwall.agents.run_store import state_root, utc_now

QUEUE_ID = "queue-1"
TASK_ID = "T-001"
DISPATCH_ID = "dispatch-1"
BASE_BRANCH = "main"

# Hermetic git: no system or user configuration can leak into the repository.
GIT_ENV = {
    **os.environ,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_TERMINAL_PROMPT": "0",
}


@dataclass
class FakeGitResult:
    """The bytes attributes ``_commit_failure_detail`` reads from git's result."""

    stdout: bytes = b""
    stderr: bytes = b""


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


def git_ok(repo: Path, *args: str) -> bool:
    result = subprocess.run(
        ["git", *args],
        cwd=repo,
        capture_output=True,
        env=GIT_ENV,
    )
    return result.returncode == 0


def make_repo(path: Path) -> Path:
    path.mkdir(parents=True)
    git(path, "init", "-q", "-b", BASE_BRANCH)
    git(path, "config", "user.email", "hook-tests@example.invalid")
    git(path, "config", "user.name", "Hook Tests")
    (path / "file.txt").write_text("base\n", encoding="utf-8")
    git(path, "add", "file.txt")
    git(path, "commit", "-q", "-m", "initial")
    return path


def add_branch(repo: Path, name: str, files: dict[str, str]) -> str:
    """Commit ``files`` on a branch from the base branch, then return its sha."""

    git(repo, "checkout", "-q", "-b", name, BASE_BRANCH)
    try:
        for filename, text in files.items():
            (repo / filename).write_text(text, encoding="utf-8")
            git(repo, "add", filename)
        git(repo, "commit", "-q", "-m", f"work on {name}")
        return git(repo, "rev-parse", "HEAD")
    finally:
        git(repo, "checkout", "-q", BASE_BRANCH)


def commit_on_base(repo: Path, filename: str, text: str, message: str) -> str:
    (repo / filename).write_text(text, encoding="utf-8")
    git(repo, "add", filename)
    git(repo, "commit", "-q", "-m", message)
    return git(repo, "rev-parse", "HEAD")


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


def install_hook(repo: Path, name: str) -> None:
    """Install a hook that always rejects, as a maintainer's linter would."""

    hook = repo / ".git" / "hooks" / name
    hook.parent.mkdir(parents=True, exist_ok=True)
    hook.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    hook.chmod(0o755)


def break_signing(repo: Path) -> None:
    """Make commit creation fail without a content conflict."""

    git(repo, "config", "commit.gpgsign", "true")
    git(repo, "config", "gpg.program", "false")


def signing_failure_first_line(tmp_path: Path) -> str:
    """Run the same failing merge in a scratch repo; return git's first stderr line."""

    scratch = make_repo(tmp_path / "scratch")
    add_branch(scratch, "task-a", {"a.txt": "a\n"})
    break_signing(scratch)
    result = subprocess.run(
        ["git", "merge", "--no-ff", "--no-verify", "--no-edit", "-m", "repro", "task-a"],
        cwd=scratch,
        capture_output=True,
        text=True,
        env=GIT_ENV,
    )
    assert result.returncode != 0, result
    lines = result.stderr.strip().splitlines()
    assert lines, result.stderr
    return lines[0].strip()


def assert_refusal_names_git_error(detail: str, expected: str) -> None:
    prefix = "the merge commit could not be created:"
    assert detail.startswith(prefix), detail
    reason = detail[len(prefix) :].strip()
    assert reason, detail
    assert reason == expected[:200], (reason, expected)


def merge(
    env: dict[str, str],
    repo: Path,
    store: EvidenceStore,
    log: GateRunLog,
    config: GateConfig,
    *,
    delivery_sha: str,
    branch: str = "task-a",
) -> merge_module.MergeOutcome:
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


def integration_path(env: dict[str, str]) -> Path:
    return state_root(env) / "integration" / QUEUE_ID


def merge_head(worktree: Path) -> bool:
    return git_ok(worktree, "rev-parse", "-q", "--verify", "MERGE_HEAD")


def prepare_merged_task(
    env: dict[str, str],
    repo: Path,
    store: EvidenceStore,
    log: GateRunLog,
    config: GateConfig,
    *,
    files: dict[str, str] | None = None,
) -> str:
    """Deliver one task, merge it, and return the integration tip."""

    base_sha = git(repo, "rev-parse", BASE_BRANCH)
    delivery_sha = add_branch(repo, "task-a", files or {"a.txt": "a\n"})
    record_evidence(store, delivery_sha, config)
    ensure_integration(env, repo, queue_id=QUEUE_ID, base_sha=base_sha)
    outcome = merge(env, repo, store, log, config, delivery_sha=delivery_sha)
    assert outcome.status == "merged", outcome
    return git(integration_path(env), "rev-parse", "HEAD")


def test_merge_succeeds_with_a_rejecting_commit_msg_hook(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    base_sha = git(repo, "rev-parse", BASE_BRANCH)
    delivery_sha = add_branch(repo, "task-a", {"a.txt": "a\n"})
    env = make_env(tmp_path)
    store = EvidenceStore(queue_directory(env, repo))
    log = GateRunLog(queue_directory(env, repo))
    config = make_config()
    record_evidence(store, delivery_sha, config)
    ensure_integration(env, repo, queue_id=QUEUE_ID, base_sha=base_sha)

    install_hook(repo, "commit-msg")

    outcome = merge(env, repo, store, log, config, delivery_sha=delivery_sha)

    assert outcome.status == "merged", outcome
    worktree = integration_path(env)
    parents = git(worktree, "rev-list", "--parents", "-n", "1", "HEAD").split()
    assert len(parents) == 3
    assert parents[1] == base_sha
    assert parents[2] == delivery_sha
    assert not merge_head(worktree)


def test_merge_refuses_when_the_merge_commit_cannot_be_created(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    base_sha = git(repo, "rev-parse", BASE_BRANCH)
    delivery_sha = add_branch(repo, "task-a", {"a.txt": "a\n"})
    env = make_env(tmp_path)
    store = EvidenceStore(queue_directory(env, repo))
    log = GateRunLog(queue_directory(env, repo))
    config = make_config()
    record_evidence(store, delivery_sha, config)
    ensure_integration(env, repo, queue_id=QUEUE_ID, base_sha=base_sha)

    break_signing(repo)

    outcome = merge(env, repo, store, log, config, delivery_sha=delivery_sha)

    assert outcome.status == "refused", outcome
    assert "could not be created" in outcome.detail
    assert_refusal_names_git_error(outcome.detail, signing_failure_first_line(tmp_path))
    worktree = integration_path(env)
    assert git(worktree, "rev-parse", "HEAD") == base_sha
    assert not merge_head(worktree)
    assert git(worktree, "status", "--porcelain") == ""

    state = json.loads(
        (queue_directory(env, repo) / f"merge-state-{TASK_ID}.json").read_text(encoding="utf-8")
    )
    assert state["status"] == "refused"


def test_real_content_conflict_still_reports_conflict(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    base_sha = git(repo, "rev-parse", BASE_BRANCH)
    first_sha = add_branch(repo, "task-a", {"file.txt": "a\n"})
    second_sha = add_branch(repo, "task-b", {"file.txt": "b\n"})
    env = make_env(tmp_path)
    store = EvidenceStore(queue_directory(env, repo))
    log = GateRunLog(queue_directory(env, repo))
    config = make_config()
    record_evidence(store, first_sha, config)
    record_evidence(store, second_sha, config)
    ensure_integration(env, repo, queue_id=QUEUE_ID, base_sha=base_sha)
    first = merge(env, repo, store, log, config, delivery_sha=first_sha)
    assert first.status == "merged"
    worktree = integration_path(env)
    before = git(worktree, "rev-parse", "HEAD")

    conflict = merge(
        env,
        repo,
        store,
        log,
        config,
        delivery_sha=second_sha,
        branch="task-b",
    )

    assert conflict.status == "conflict", conflict
    assert conflict.merged_sha is None
    assert conflict.tip_sha == before
    assert git(worktree, "rev-parse", "HEAD") == before
    assert not merge_head(worktree)
    assert git(worktree, "status", "--porcelain") == ""


def test_land_merges_the_base_in_with_a_rejecting_commit_msg_hook(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)
    store = EvidenceStore(queue_directory(env, repo))
    log = GateRunLog(queue_directory(env, repo))
    config = make_config()
    tip = prepare_merged_task(env, repo, store, log, config)
    maintainer_sha = commit_on_base(
        repo, "maintainer.txt", "maintainer\n", "maintainer edit while the queue ran"
    )

    install_hook(repo, "commit-msg")

    outcome = land_merge(env, repo, store, log, config)

    assert outcome.status == "landed", outcome
    assert outcome.base_sha == git(repo, "rev-parse", BASE_BRANCH)
    assert (repo / "a.txt").exists()
    assert (repo / "maintainer.txt").read_text(encoding="utf-8") == "maintainer\n"
    assert git_ok(repo, "merge-base", "--is-ancestor", maintainer_sha, BASE_BRANCH)
    assert git_ok(repo, "merge-base", "--is-ancestor", tip, BASE_BRANCH)


def test_land_refuses_when_the_base_merge_commit_cannot_be_created(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)
    store = EvidenceStore(queue_directory(env, repo))
    log = GateRunLog(queue_directory(env, repo))
    config = make_config()
    tip = prepare_merged_task(env, repo, store, log, config)
    maintainer_sha = commit_on_base(
        repo, "maintainer.txt", "maintainer\n", "maintainer edit while the queue ran"
    )

    break_signing(repo)

    outcome = land_merge(env, repo, store, log, config)

    assert outcome.status == "refused", outcome
    assert "could not be created" in outcome.detail
    assert_refusal_names_git_error(outcome.detail, signing_failure_first_line(tmp_path))
    assert git(repo, "rev-parse", BASE_BRANCH) == maintainer_sha
    worktree = integration_path(env)
    assert git(worktree, "rev-parse", "HEAD") == tip
    assert not merge_head(worktree)
    assert git(worktree, "status", "--porcelain") == ""
    assert worktree.exists()


def test_commit_failure_detail_falls_back_to_stdout() -> None:
    result = FakeGitResult(stdout=b"\n  fatal: stdout reason  \nignored\n")

    assert _commit_failure_detail(result) == (
        "the merge commit could not be created: fatal: stdout reason"
    )


def test_commit_failure_detail_without_output_has_no_reason() -> None:
    assert _commit_failure_detail(FakeGitResult()) == "the merge commit could not be created"


def test_commit_failure_detail_truncates_the_reason_to_200_characters() -> None:
    reason = "x" * 500

    detail = _commit_failure_detail(FakeGitResult(stderr=f"  {reason}  \n".encode()))

    prefix = "the merge commit could not be created: "
    assert detail == prefix + reason[:200]
    assert len(detail) == len(prefix) + 200
