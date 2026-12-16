"""Landing cleanup and ``pitwall agents worktrees prune`` (audit items C05 and C07).

Every case drives real Git repositories and the real CLI in an isolated state
root. A worktree is removed only when it is owned, its run is terminal, no Git
operation is in progress, it is clean (or ``--force`` was passed), and its
branch holds no commit beyond its base or its delivery is already an ancestor
of the base tip. Foreign worktrees are never touched.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from pitwall.agents import worktree_cleanup
from pitwall.agents.evidence import EvidenceEntry, EvidenceStore, GateRunLog
from pitwall.agents.gate_config import GateCommand, GateConfig
from pitwall.agents.landing import land
from pitwall.agents.merge import ensure_integration, merge_task
from pitwall.agents.queue_store import QueueStore, queue_directory
from pitwall.agents.run_store import utc_now
from pitwall.agents.workspace import WorkspaceError, prepare_isolated_worktree
from pitwall.agents.worktree_cleanup import plan_cleanup
from tests.agents.shim_test_support import PITWALL
from tests.agents.test_land_upstream_sync import advance_remote, make_remote

BASE_BRANCH = "main"
QUEUE_ID = "queue-1"
CLEAN_ID = "11111111-1111-4111-8111-111111111111"
DIRTY_ID = "22222222-2222-4222-8222-222222222222"
UNMERGED_ID = "33333333-3333-4333-8333-333333333333"
RUNNING_ID = "44444444-4444-4444-8444-444444444444"
FOREIGN_ID = "55555555-5555-4555-8555-555555555555"
BUSY_ID = "66666666-6666-4666-8666-666666666666"
FAIL_ID = "77777777-7777-4777-8777-777777777777"
PLAIN_ID = "88888888-8888-4888-8888-888888888888"


def git(repo: Path, *args: str) -> str:
    result = subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True)
    return result.stdout.strip()


def git_ok(repo: Path, *args: str) -> bool:
    return subprocess.run(["git", *args], cwd=repo, capture_output=True).returncode == 0


def make_repo(path: Path) -> Path:
    path.mkdir(parents=True)
    git(path, "init", "-q", "-b", BASE_BRANCH)
    git(path, "config", "user.email", "cleanup-tests@example.invalid")
    git(path, "config", "user.name", "Cleanup Tests")
    (path / "file.txt").write_text("base\n", encoding="utf-8")
    git(path, "add", "file.txt")
    git(path, "commit", "-q", "-m", "initial")
    return path


def make_env(tmp_path: Path) -> dict[str, str]:
    return {
        "HOME": str(tmp_path / "home"),
        "PITWALL_AGENTS_STATE_HOME": str(tmp_path / "state" / "agents"),
        "PYTHONPYCACHEPREFIX": str(tmp_path / "pycache"),
        "PATH": os.environ.get("PATH", ""),
        "GIT_CONFIG_NOSYSTEM": "1",
    }


def run_cli(cwd: Path, env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(PITWALL), "agents", "worktrees", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        env=env,
        check=False,
        timeout=120,
    )


def add_run_state(env: dict[str, str], dispatch_id: str, state: str = "succeeded") -> Path:
    run_dir = Path(env["PITWALL_AGENTS_STATE_HOME"]) / "runs" / dispatch_id
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "run.json").write_text(
        json.dumps({"schemaVersion": 1, "dispatchId": dispatch_id, "state": state}),
        encoding="utf-8",
    )
    return run_dir


def make_worktree(
    repo: Path, env: dict[str, str], dispatch_id: str, *, state: str = "succeeded"
) -> Path:
    metadata = prepare_isolated_worktree(env, dispatch_id, repo)
    add_run_state(env, dispatch_id, state)
    return Path(metadata.path)


def commit_in(worktree: Path, name: str, text: str, message: str) -> str:
    (worktree / name).write_text(text, encoding="utf-8")
    git(worktree, "add", name)
    git(worktree, "commit", "-q", "-m", message)
    return git(worktree, "rev-parse", "HEAD")


def commit_on_base(repo: Path, name: str, text: str, message: str) -> str:
    (repo / name).write_text(text, encoding="utf-8")
    git(repo, "add", name)
    git(repo, "commit", "-q", "-m", message)
    return git(repo, "rev-parse", "HEAD")


def add_task(store: QueueStore, dispatch_id: str, delivery_sha: str, *, title: str) -> str:
    (task_id,) = store.add([{"title": title}])
    store.set(
        task_id,
        attempts=[{"attempt": 1, "dispatchId": dispatch_id, "status": "succeeded"}],
        deliverySha=delivery_sha,
    )
    return task_id


def task_record(store: QueueStore, task_id: str) -> dict[str, object]:
    document = store.read()
    return next(task for task in document["tasks"] if task["id"] == task_id)


def record_changeset(env: dict[str, str], dispatch_id: str, sha: str) -> None:
    run_dir = Path(env["PITWALL_AGENTS_STATE_HOME"]) / "runs" / dispatch_id
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "changeset.json").write_text(
        json.dumps({"schemaVersion": 1, "dispatchId": dispatch_id, "finalSha": sha}),
        encoding="utf-8",
    )


def write_run_pin(env: dict[str, str], repo: Path, branch: str) -> None:
    directory = queue_directory(env, repo)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "run.json").write_text(json.dumps({"baseBranch": branch}), encoding="utf-8")


def make_config() -> GateConfig:
    return GateConfig(
        quick=(GateCommand(argv=(sys.executable, "-c", "raise SystemExit(0)")),),
        full=(),
        setup=(),
        base_gate=False,
    )


def record_evidence(
    store: EvidenceStore,
    sha: str,
    config: GateConfig,
    *,
    task_id: str,
    dispatch_id: str,
) -> None:
    store.append(
        EvidenceEntry(
            sha=sha,
            clean=True,
            kind="quick",
            commands=tuple({"argv": list(cmd.argv), "exitCode": 0} for cmd in config.quick),
            setup_hash=config.setup_hash(),
            writer="orchestrator",
            task_id=task_id,
            dispatch_id=dispatch_id,
            round=0,
            at=utc_now(),
            changed_paths=(),
            green=True,
            tampered=False,
        )
    )


def deliver_and_merge(
    env: dict[str, str],
    repo: Path,
    store: EvidenceStore,
    log: GateRunLog,
    config: GateConfig,
    *,
    task_id: str,
    dispatch_id: str,
    worktree: Path,
    filename: str,
    text: str,
) -> str:
    """Commit in an owned worktree, record evidence, and merge it into integration."""

    base_sha = git(repo, "rev-parse", BASE_BRANCH)
    if not git_ok(repo, "show-ref", "--verify", "--quiet", f"refs/heads/pitwall-queue/{QUEUE_ID}"):
        ensure_integration(env, repo, queue_id=QUEUE_ID, base_sha=base_sha)
    delivery_sha = commit_in(worktree, filename, text, f"work for {task_id}")
    record_evidence(store, delivery_sha, config, task_id=task_id, dispatch_id=dispatch_id)
    outcome = merge_task(
        env,
        repo,
        queue_id=QUEUE_ID,
        task_id=task_id,
        branch=f"pitwall-agents/{dispatch_id}",
        delivery_sha=delivery_sha,
        config=config,
        store=store,
        log=log,
        dispatch_id=dispatch_id,
    )
    assert outcome.status == "merged", outcome
    return delivery_sha


def snapshot_tree(root: Path) -> list[tuple[str, str, int]]:
    entries: list[tuple[str, str, int]] = []
    if not root.exists():
        return entries
    for current, directories, files in os.walk(root):
        base = Path(current)
        for name in directories:
            path = base / name
            entries.append((str(path.relative_to(root)), "dir", path.stat().st_mtime_ns))
        for name in files:
            path = base / name
            entries.append((str(path.relative_to(root)), "file", path.stat().st_size))
    return sorted(entries)


def test_land_removes_the_clean_queue_task_worktree_and_keeps_the_dirty_one(
    tmp_path: Path,
) -> None:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)
    store = QueueStore(env, repo)
    evidence = EvidenceStore(queue_directory(env, repo))
    log = GateRunLog(queue_directory(env, repo))
    config = make_config()

    clean_tree = make_worktree(repo, env, CLEAN_ID)
    dirty_tree = make_worktree(repo, env, DIRTY_ID)
    clean_task = add_task(store, CLEAN_ID, "0" * 40, title="clean")
    dirty_task = add_task(store, DIRTY_ID, "0" * 40, title="dirty")

    clean_sha = deliver_and_merge(
        env,
        repo,
        evidence,
        log,
        config,
        task_id=clean_task,
        dispatch_id=CLEAN_ID,
        worktree=clean_tree,
        filename="clean.txt",
        text="clean\n",
    )
    dirty_sha = deliver_and_merge(
        env,
        repo,
        evidence,
        log,
        config,
        task_id=dirty_task,
        dispatch_id=DIRTY_ID,
        worktree=dirty_tree,
        filename="dirty.txt",
        text="dirty\n",
    )
    store.set(clean_task, deliverySha=clean_sha)
    store.set(dirty_task, deliverySha=dirty_sha)
    (dirty_tree / "dirty.txt").write_text("uncommitted\n", encoding="utf-8")

    outcome = land(
        env,
        repo,
        queue_id=QUEUE_ID,
        base_branch=BASE_BRANCH,
        config=config,
        store=evidence,
        log=log,
    )

    assert outcome.status == "landed", outcome
    assert not clean_tree.exists()
    assert not git_ok(repo, "show-ref", "--verify", f"refs/heads/pitwall-agents/{CLEAN_ID}")
    assert dirty_tree.is_dir()
    assert git_ok(repo, "show-ref", "--verify", f"refs/heads/pitwall-agents/{DIRTY_ID}")
    assert f"removed worktree {clean_tree}" in outcome.detail
    assert f"kept worktree {dirty_tree}" in outcome.detail
    assert task_record(store, clean_task).get("worktreeRemovedAt")
    assert task_record(store, dirty_task).get("worktreeRemovedAt") is None


def test_foreign_worktree_is_never_removed_even_with_force(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)
    foreign = tmp_path / "foreign"
    git(repo, "worktree", "add", "-q", "-b", f"pitwall-agents/{FOREIGN_ID}", str(foreign))
    (foreign / "file.txt").write_text("foreign work\n", encoding="utf-8")
    git(foreign, "commit", "-q", "-am", "foreign")
    foreign_sha = git(foreign, "rev-parse", "HEAD")
    git(repo, "merge", "-q", "--ff-only", foreign_sha)
    run_dir = add_run_state(env, FOREIGN_ID)
    (run_dir / "changeset.json").write_text(
        json.dumps({"schemaVersion": 1, "dispatchId": FOREIGN_ID, "finalSha": foreign_sha}),
        encoding="utf-8",
    )

    items = plan_cleanup(env, repo, base_ref="HEAD", force=True)
    item = next(candidate for candidate in items if candidate.dispatch_id == FOREIGN_ID)
    assert item.action == "keep"
    assert "not owned" in item.reason

    result = run_cli(repo, env, "prune", "--force")

    assert result.returncode == 0, result.stderr
    assert foreign.is_dir()
    assert git_ok(repo, "show-ref", "--verify", f"refs/heads/pitwall-agents/{FOREIGN_ID}")
    assert f"kept {foreign}:" in result.stdout


def test_unmerged_delivery_is_kept_and_the_reason_names_it(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)
    store = QueueStore(env, repo)
    tree = make_worktree(repo, env, UNMERGED_ID)
    sha = commit_in(tree, "open.txt", "open\n", "open work")
    add_task(store, UNMERGED_ID, sha, title="open")

    (item,) = plan_cleanup(env, repo, base_ref="HEAD", force=True)

    assert item.action == "keep"
    assert sha in item.reason
    assert "not merged" in item.reason
    assert tree.is_dir()


def test_merge_in_progress_is_kept_even_with_force(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)
    store = QueueStore(env, repo)
    tree = make_worktree(repo, env, BUSY_ID)
    sha = commit_in(tree, "file.txt", "worktree\n", "delivery")
    git(repo, "merge", "-q", "--ff-only", sha)
    commit_on_base(repo, "file.txt", "main\n", "conflicting base change")
    commit_in(tree, "file.txt", "worktree second\n", "diverge from the base")
    conflicted = subprocess.run(
        ["git", "merge", BASE_BRANCH], cwd=tree, capture_output=True, text=True
    )
    assert conflicted.returncode != 0
    add_task(store, BUSY_ID, sha, title="busy")

    (item,) = plan_cleanup(env, repo, base_ref="HEAD", force=True)

    assert item.action == "keep"
    assert "merge is in progress" in item.reason
    assert tree.is_dir()


def test_prune_dry_run_changes_nothing_then_removes_only_safe_worktrees(
    tmp_path: Path,
) -> None:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)
    store = QueueStore(env, repo)

    clean_tree = make_worktree(repo, env, CLEAN_ID)
    clean_sha = commit_in(clean_tree, "clean.txt", "clean\n", "clean work")
    git(repo, "merge", "-q", "--ff-only", clean_sha)

    dirty_tree = make_worktree(repo, env, DIRTY_ID)
    dirty_sha = commit_in(dirty_tree, "dirty.txt", "dirty\n", "dirty work")
    git(repo, "merge", "-q", "--ff-only", dirty_sha)
    (dirty_tree / "dirty.txt").write_text("uncommitted\n", encoding="utf-8")

    unmerged_tree = make_worktree(repo, env, UNMERGED_ID)
    unmerged_sha = commit_in(unmerged_tree, "open.txt", "open\n", "open work")

    foreign = tmp_path / "foreign"
    git(repo, "worktree", "add", "-q", "-b", f"pitwall-agents/{FOREIGN_ID}", str(foreign))

    add_task(store, CLEAN_ID, clean_sha, title="clean")
    add_task(store, DIRTY_ID, dirty_sha, title="dirty")
    add_task(store, UNMERGED_ID, unmerged_sha, title="open")

    before_registration = git(repo, "worktree", "list", "--porcelain")
    before_tree = snapshot_tree(Path(env["PITWALL_AGENTS_STATE_HOME"]))

    dry = run_cli(repo, env, "prune", "--dry-run")

    assert dry.returncode == 0, dry.stderr
    assert f"would remove {clean_tree}" in dry.stdout
    assert clean_tree.is_dir() and dirty_tree.is_dir() and unmerged_tree.is_dir()
    assert foreign.is_dir()
    assert git(repo, "worktree", "list", "--porcelain") == before_registration
    assert snapshot_tree(Path(env["PITWALL_AGENTS_STATE_HOME"])) == before_tree

    real = run_cli(repo, env, "prune")

    assert real.returncode == 0, real.stderr
    assert not clean_tree.exists()
    assert not git_ok(repo, "show-ref", "--verify", f"refs/heads/pitwall-agents/{CLEAN_ID}")
    assert dirty_tree.is_dir()
    assert unmerged_tree.is_dir()
    assert foreign.is_dir()
    assert f"kept {dirty_tree}:" in real.stdout
    assert f"kept {unmerged_tree}:" in real.stdout

    forced = run_cli(repo, env, "prune", "--force")

    assert forced.returncode == 0, forced.stderr
    assert not dirty_tree.exists()
    assert not git_ok(repo, "show-ref", "--verify", f"refs/heads/pitwall-agents/{DIRTY_ID}")
    assert unmerged_tree.is_dir()
    assert foreign.is_dir()


def test_prune_from_inside_a_removed_worktree_names_the_repository_root(
    tmp_path: Path,
) -> None:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)
    store = QueueStore(env, repo)
    tree = make_worktree(repo, env, CLEAN_ID)
    sha = commit_in(tree, "clean.txt", "clean\n", "clean work")
    git(repo, "merge", "-q", "--ff-only", sha)
    add_task(store, CLEAN_ID, sha, title="clean")

    result = run_cli(tree, env, "prune")

    assert result.returncode == 0, result.stderr
    assert not tree.exists()
    assert result.stdout.splitlines()[-1] == f"now in a removed worktree; cd {repo}"


def test_a_failing_removal_leaves_land_landed_and_reports_the_kept_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)
    store = QueueStore(env, repo)
    evidence = EvidenceStore(queue_directory(env, repo))
    log = GateRunLog(queue_directory(env, repo))
    config = make_config()
    tree = make_worktree(repo, env, FAIL_ID)
    task = add_task(store, FAIL_ID, "0" * 40, title="failing")
    sha = deliver_and_merge(
        env,
        repo,
        evidence,
        log,
        config,
        task_id=task,
        dispatch_id=FAIL_ID,
        worktree=tree,
        filename="fail.txt",
        text="fail\n",
    )
    store.set(task, deliverySha=sha)

    def boom(*args: object, **kwargs: object) -> None:
        raise WorkspaceError("simulated discard failure")

    monkeypatch.setattr(worktree_cleanup, "discard_run", boom)

    outcome = land(
        env,
        repo,
        queue_id=QUEUE_ID,
        base_branch=BASE_BRANCH,
        config=config,
        store=evidence,
        log=log,
    )

    assert outcome.status == "landed", outcome
    assert f"kept worktree {tree}: simulated discard failure" in outcome.detail
    assert tree.is_dir()


def test_running_run_is_kept(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)
    store = QueueStore(env, repo)
    tree = make_worktree(repo, env, RUNNING_ID, state="running")
    sha = commit_in(tree, "running.txt", "running\n", "running work")
    git(repo, "merge", "-q", "--ff-only", sha)
    add_task(store, RUNNING_ID, sha, title="running")

    (item,) = plan_cleanup(env, repo, base_ref="HEAD", force=True)

    assert item.action == "keep"
    assert "running" in item.reason
    assert tree.is_dir()


def test_land_leaves_a_merged_worktree_that_belongs_to_no_queue_task(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)
    store = QueueStore(env, repo)
    evidence = EvidenceStore(queue_directory(env, repo))
    log = GateRunLog(queue_directory(env, repo))
    config = make_config()

    plain_tree = make_worktree(repo, env, PLAIN_ID)
    plain_sha = commit_in(plain_tree, "plain.txt", "plain\n", "plain workflow work")
    record_changeset(env, PLAIN_ID, plain_sha)
    git(repo, "merge", "-q", "--ff-only", plain_sha)

    tree = make_worktree(repo, env, CLEAN_ID)
    task = add_task(store, CLEAN_ID, "0" * 40, title="clean")
    sha = deliver_and_merge(
        env,
        repo,
        evidence,
        log,
        config,
        task_id=task,
        dispatch_id=CLEAN_ID,
        worktree=tree,
        filename="clean.txt",
        text="clean\n",
    )
    store.set(task, deliverySha=sha)

    outcome = land(
        env,
        repo,
        queue_id=QUEUE_ID,
        base_branch=BASE_BRANCH,
        config=config,
        store=evidence,
        log=log,
    )

    assert outcome.status == "landed", outcome
    assert not tree.exists()
    assert f"removed worktree {tree}" in outcome.detail
    assert plain_tree.is_dir()
    assert git_ok(repo, "show-ref", "--verify", f"refs/heads/pitwall-agents/{PLAIN_ID}")
    assert str(plain_tree) not in outcome.detail

    result = run_cli(repo, env, "prune")

    assert result.returncode == 0, result.stderr
    assert not plain_tree.exists()
    assert f"remove {plain_tree}" in result.stdout
    assert not git_ok(repo, "show-ref", "--verify", f"refs/heads/pitwall-agents/{PLAIN_ID}")


def test_refused_land_runs_no_worktree_cleanup(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)
    store = QueueStore(env, repo)
    evidence = EvidenceStore(queue_directory(env, repo))
    log = GateRunLog(queue_directory(env, repo))
    config = make_config()

    tree = make_worktree(repo, env, CLEAN_ID)
    task = add_task(store, CLEAN_ID, "0" * 40, title="clean")
    sha = deliver_and_merge(
        env,
        repo,
        evidence,
        log,
        config,
        task_id=task,
        dispatch_id=CLEAN_ID,
        worktree=tree,
        filename="clean.txt",
        text="clean\n",
    )
    store.set(task, deliverySha=sha)
    git(repo, "merge", "-q", "--ff-only", sha)

    bare = make_remote(repo, tmp_path)
    advance_remote(bare, tmp_path)
    git(repo, "fetch", "-q", "origin")

    outcome = land(
        env,
        repo,
        queue_id=QUEUE_ID,
        base_branch=BASE_BRANCH,
        config=config,
        store=evidence,
        log=log,
    )

    assert outcome.status == "refused", outcome
    assert "behind" in outcome.detail
    assert tree.is_dir()
    assert git_ok(repo, "show-ref", "--verify", f"refs/heads/pitwall-agents/{CLEAN_ID}")
    assert "removed worktree" not in outcome.detail
    assert "kept worktree" not in outcome.detail


def test_prune_measures_merges_against_the_pinned_base_branch(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)
    store = QueueStore(env, repo)
    tree = make_worktree(repo, env, CLEAN_ID)
    sha = commit_in(tree, "clean.txt", "clean\n", "clean work")
    git(repo, "merge", "-q", "--ff-only", sha)
    add_task(store, CLEAN_ID, sha, title="clean")
    git(repo, "checkout", "-q", "-b", "side", f"{BASE_BRANCH}~1")
    assert not git_ok(repo, "merge-base", "--is-ancestor", sha, "side")
    write_run_pin(env, repo, BASE_BRANCH)

    result = run_cli(repo, env, "prune")

    assert result.returncode == 0, result.stderr
    assert not tree.exists()
    assert f"remove {tree}" in result.stdout
    assert not git_ok(repo, "show-ref", "--verify", f"refs/heads/pitwall-agents/{CLEAN_ID}")


def test_prune_keeps_when_the_pinned_base_branch_lacks_the_delivery(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)
    store = QueueStore(env, repo)
    tree = make_worktree(repo, env, CLEAN_ID)
    sha = commit_in(tree, "clean.txt", "clean\n", "clean work")
    git(repo, "merge", "-q", "--ff-only", sha)
    add_task(store, CLEAN_ID, sha, title="clean")
    git(repo, "branch", "side", f"{BASE_BRANCH}~1")
    write_run_pin(env, repo, "side")

    result = run_cli(repo, env, "prune")

    assert result.returncode == 0, result.stderr
    assert tree.is_dir()
    assert f"kept {tree}:" in result.stdout
    assert "not merged into side" in result.stdout
    assert git_ok(repo, "show-ref", "--verify", f"refs/heads/pitwall-agents/{CLEAN_ID}")


def test_prune_dry_run_leaves_a_stale_registration_in_place(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)
    stale = Path(env["PITWALL_AGENTS_STATE_HOME"]) / "worktrees" / "stale-branch"
    stale.parent.mkdir(parents=True)
    git(repo, "worktree", "add", "-q", "-b", "stale-branch", str(stale))
    shutil.rmtree(stale)
    assert "branch refs/heads/stale-branch" in git(repo, "worktree", "list", "--porcelain")

    dry = run_cli(repo, env, "prune", "--dry-run")

    assert dry.returncode == 0, dry.stderr
    assert "branch refs/heads/stale-branch" in git(repo, "worktree", "list", "--porcelain")
    assert str(stale) not in dry.stdout
    assert "would remove" not in dry.stdout


def test_prune_drops_a_stale_registration(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)
    stale = Path(env["PITWALL_AGENTS_STATE_HOME"]) / "worktrees" / "stale-branch"
    stale.parent.mkdir(parents=True)
    git(repo, "worktree", "add", "-q", "-b", "stale-branch", str(stale))
    shutil.rmtree(stale)
    assert "branch refs/heads/stale-branch" in git(repo, "worktree", "list", "--porcelain")

    real = run_cli(repo, env, "prune")

    assert real.returncode == 0, real.stderr
    assert "branch refs/heads/stale-branch" not in git(repo, "worktree", "list", "--porcelain")


def test_prune_removes_a_clean_worktree_whose_run_made_no_commits(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)
    git(repo, "switch", "-q", "-c", "feature")
    commit_on_base(repo, "feature.txt", "feature\n", "feature base")
    tree = make_worktree(repo, env, PLAIN_ID)
    git(repo, "switch", "-q", BASE_BRANCH)
    git(repo, "branch", "-q", "-D", "feature")

    (item,) = plan_cleanup(env, repo, base_ref="HEAD", force=False)
    assert (item.action, item.reason) == ("remove", "no commits and free")

    result = run_cli(repo, env, "prune")

    assert result.returncode == 0, result.stderr
    assert f"remove {tree}" in result.stdout
    assert not tree.exists()
    assert not git_ok(repo, "show-ref", "--verify", f"refs/heads/pitwall-agents/{PLAIN_ID}")


def test_prune_keeps_a_dirty_worktree_without_commits_until_forced(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)
    tree = make_worktree(repo, env, DIRTY_ID)
    (tree / "file.txt").write_text("uncommitted executor edit\n", encoding="utf-8")

    kept = run_cli(repo, env, "prune")

    assert kept.returncode == 0, kept.stderr
    assert f"kept {tree}: worktree is dirty (1 changed entries)" in kept.stdout
    assert tree.is_dir()

    forced = run_cli(repo, env, "prune", "--force")

    assert forced.returncode == 0, forced.stderr
    assert f"remove {tree}" in forced.stdout
    assert not tree.exists()


def test_prune_handles_worktrees_of_another_repository(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    other = make_repo(tmp_path / "other")
    env = make_env(tmp_path)
    empty_tree = make_worktree(other, env, CLEAN_ID)
    busy_tree = make_worktree(other, env, UNMERGED_ID)
    sha = commit_in(busy_tree, "work.txt", "work\n", "committed work")
    git(other, "merge", "-q", "--ff-only", sha)
    record_changeset(env, UNMERGED_ID, sha)

    planned = plan_cleanup(env, repo, base_ref="HEAD", force=True)
    items = {item.dispatch_id: item for item in planned}

    assert items[CLEAN_ID].action == "remove"
    assert items[UNMERGED_ID].action == "keep"
    assert items[UNMERGED_ID].reason == (
        f"belongs to {other.resolve()}; prune from that repository"
    )

    result = run_cli(repo, env, "prune")

    assert result.returncode == 0, result.stderr
    assert not empty_tree.exists()
    assert not git_ok(other, "show-ref", "--verify", f"refs/heads/pitwall-agents/{CLEAN_ID}")
    assert busy_tree.is_dir()

    there = run_cli(other, env, "prune")

    assert there.returncode == 0, there.stderr
    assert not busy_tree.exists()
