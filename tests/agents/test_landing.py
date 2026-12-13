"""Base health and landing (plan Task 9).

Each test drives a real Git repository in ``tmp_path``. The runtime-owned
integration worktree lives under the isolated agents state root, and landing is
the only step that moves a ref other than ``pitwall-queue/*``: the base branch,
by fast-forward.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from pitwall.agents import landing as landing_module
from pitwall.agents import merge as merge_module
from pitwall.agents.evidence import EvidenceEntry, EvidenceStore, GateRunLog
from pitwall.agents.gate_config import GateCommand, GateConfig
from pitwall.agents.landing import BaseHealth, BaseHealthError, land
from pitwall.agents.merge import ensure_integration, integration_branch_name, merge_task
from pitwall.agents.queue_store import queue_directory
from pitwall.agents.run_store import state_root, utc_now

QUEUE_ID = "queue-1"
TASK_ID = "T-001"
OTHER_TASK_ID = "T-002"
THIRD_TASK_ID = "T-003"
DISPATCH_ID = "dispatch-1"
BASE_BRANCH = "main"


def git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def git_ok(repo: Path, *args: str) -> bool:
    result = subprocess.run(
        ["git", *args],
        cwd=repo,
        capture_output=True,
    )
    return result.returncode == 0


def make_repo(path: Path) -> Path:
    path.mkdir(parents=True)
    git(path, "init", "-q", "-b", BASE_BRANCH)
    git(path, "config", "user.email", "landing-tests@example.invalid")
    git(path, "config", "user.name", "Landing Tests")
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
    return {"PITWALL_AGENTS_STATE_HOME": str(tmp_path / "state")}


def make_config(
    *,
    quick: str = "raise SystemExit(0)",
    full: str | None = None,
    base_gate: bool = False,
) -> GateConfig:
    full_commands: tuple[GateCommand, ...] = ()
    if full is not None:
        full_commands = (GateCommand(argv=(sys.executable, "-c", full)),)
    return GateConfig(
        quick=(GateCommand(argv=(sys.executable, "-c", quick)),),
        full=full_commands,
        setup=(),
        base_gate=base_gate,
    )


def record_evidence(
    store: EvidenceStore,
    sha: str,
    config: GateConfig,
    *,
    task_id: str = TASK_ID,
    green: bool = True,
) -> EvidenceEntry:
    entry = EvidenceEntry(
        sha=sha,
        clean=True,
        kind="quick",
        commands=tuple({"argv": list(cmd.argv), "exitCode": 0} for cmd in config.quick),
        setup_hash=config.setup_hash(),
        writer="orchestrator",
        task_id=task_id,
        dispatch_id=DISPATCH_ID,
        round=0,
        at=utc_now(),
        changed_paths=(),
        green=green,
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
    task_id: str = TASK_ID,
    branch: str = "task-a",
    delivery_sha: str,
    resume: bool = False,
) -> merge_module.MergeOutcome:
    return merge_task(
        env,
        repo,
        queue_id=QUEUE_ID,
        task_id=task_id,
        branch=branch,
        delivery_sha=delivery_sha,
        config=config,
        store=store,
        log=log,
        dispatch_id=DISPATCH_ID,
        resume=resume,
    )


def land_merge(
    env: dict[str, str],
    repo: Path,
    store: EvidenceStore,
    log: GateRunLog,
    config: GateConfig,
    *,
    base_branch: str = BASE_BRANCH,
) -> landing_module.LandOutcome:
    return land(
        env,
        repo,
        queue_id=QUEUE_ID,
        base_branch=base_branch,
        config=config,
        store=store,
        log=log,
    )


def prepare_integration(env: dict[str, str], repo: Path, base_sha: str) -> Path:
    return ensure_integration(env, repo, queue_id=QUEUE_ID, base_sha=base_sha).path


def integration_path(env: dict[str, str]) -> Path:
    return state_root(env) / "integration" / QUEUE_ID


def merged_tip(env: dict[str, str]) -> str:
    return git(integration_path(env), "rev-parse", "HEAD")


def prepare_merged_task(
    env: dict[str, str],
    repo: Path,
    store: EvidenceStore,
    log: GateRunLog,
    config: GateConfig,
    *,
    task_id: str = TASK_ID,
    branch: str = "task-a",
    files: dict[str, str] | None = None,
) -> str:
    """Deliver one task, merge it, and return the integration tip."""

    base_sha = git(repo, "rev-parse", BASE_BRANCH)
    delivery_sha = add_branch(repo, branch, files or {"a.txt": "a\n"})
    record_evidence(store, delivery_sha, config, task_id=task_id)
    if not git_ok(
        repo, "show-ref", "--verify", "--quiet", f"refs/heads/{integration_branch_name(QUEUE_ID)}"
    ):
        prepare_integration(env, repo, base_sha)
    outcome = merge(
        env,
        repo,
        store,
        log,
        config,
        task_id=task_id,
        branch=branch,
        delivery_sha=delivery_sha,
    )
    assert outcome.status == "merged", outcome
    return merged_tip(env)


def test_land_fast_forwards_when_base_unmoved_and_removes_integration_branch(
    tmp_path: Path,
) -> None:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)
    store = EvidenceStore(queue_directory(env, repo))
    log = GateRunLog(queue_directory(env, repo))
    config = make_config()

    tip = prepare_merged_task(env, repo, store, log, config)
    assert git(repo, "rev-parse", BASE_BRANCH) != tip

    outcome = land_merge(env, repo, store, log, config)

    assert outcome.status == "landed"
    assert outcome.base_sha == tip
    assert git(repo, "rev-parse", BASE_BRANCH) == tip
    assert git(repo, "rev-parse", "--abbrev-ref", "HEAD") == BASE_BRANCH
    assert (repo / "a.txt").exists()
    assert not git_ok(
        repo, "show-ref", "--verify", "--quiet", f"refs/heads/{integration_branch_name(QUEUE_ID)}"
    )
    assert not integration_path(env).exists()
    metadata = queue_directory(env, repo) / f"integration-{QUEUE_ID}.json"
    assert not metadata.exists()


def test_land_when_base_moved_merges_base_in_gates_then_fast_forwards(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)
    store = EvidenceStore(queue_directory(env, repo))
    log = GateRunLog(queue_directory(env, repo))
    config = make_config()

    prepare_merged_task(env, repo, store, log, config)
    delivery_sha = git(repo, "rev-parse", "task-a")
    maintainer_sha = commit_on_base(
        repo, "maintainer.txt", "maintainer\n", "maintainer edit while the queue ran"
    )

    outcome = land_merge(env, repo, store, log, config)

    assert outcome.status == "landed"
    base_tip = git(repo, "rev-parse", BASE_BRANCH)
    assert outcome.base_sha == base_tip
    assert (repo / "a.txt").read_text(encoding="utf-8") == "a\n"
    assert (repo / "maintainer.txt").read_text(encoding="utf-8") == "maintainer\n"
    # Both sides are in the landed history.
    assert git_ok(repo, "merge-base", "--is-ancestor", maintainer_sha, BASE_BRANCH)
    assert git_ok(repo, "merge-base", "--is-ancestor", delivery_sha, BASE_BRANCH)
    assert git(repo, "rev-list", "--count", "--merges", BASE_BRANCH) != "0"
    assert not integration_path(env).exists()


def test_land_refuses_with_dirty_base_checkout(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)
    store = EvidenceStore(queue_directory(env, repo))
    log = GateRunLog(queue_directory(env, repo))
    config = make_config()

    tip = prepare_merged_task(env, repo, store, log, config)
    base_before = git(repo, "rev-parse", BASE_BRANCH)
    (repo / "file.txt").write_text("dirty\n", encoding="utf-8")

    outcome = land_merge(env, repo, store, log, config)

    assert outcome.status == "refused"
    assert "clean" in outcome.detail.lower() or "dirty" in outcome.detail.lower()
    assert git(repo, "rev-parse", BASE_BRANCH) == base_before
    assert merged_tip(env) == tip
    assert integration_path(env).exists()


def test_land_conflict_reports_conflict_and_leaves_base_untouched(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)
    store = EvidenceStore(queue_directory(env, repo))
    log = GateRunLog(queue_directory(env, repo))
    config = make_config()

    tip = prepare_merged_task(env, repo, store, log, config, files={"file.txt": "queue\n"})
    maintainer_sha = commit_on_base(
        repo, "file.txt", "maintainer\n", "maintainer edits the same file"
    )
    base_before = git(repo, "rev-parse", BASE_BRANCH)

    outcome = land_merge(env, repo, store, log, config)

    assert outcome.status == "conflict"
    assert git(repo, "rev-parse", BASE_BRANCH) == base_before == maintainer_sha
    assert (repo / "file.txt").read_text(encoding="utf-8") == "maintainer\n"
    worktree = integration_path(env)
    assert git(worktree, "rev-parse", "HEAD") == tip
    assert git(worktree, "status", "--porcelain") == ""
    marker = subprocess.run(
        ["git", "rev-parse", "-q", "--verify", "MERGE_HEAD"],
        cwd=worktree,
        capture_output=True,
    )
    assert marker.returncode != 0


def test_base_red_blocks_further_merges_until_cleared(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)
    store = EvidenceStore(queue_directory(env, repo))
    log = GateRunLog(queue_directory(env, repo))
    config_red = make_config(full="raise SystemExit(1)", base_gate=True)

    tip = prepare_merged_task(env, repo, store, log, config_red)
    health = BaseHealth(queue_directory(env, repo))
    record = health.read()
    assert record["red"] is True
    assert record["sha"] == tip

    second_sha = add_branch(repo, "task-b", {"b.txt": "b\n"})
    record_evidence(store, second_sha, config_red, task_id=OTHER_TASK_ID)
    blocked = merge(
        env,
        repo,
        store,
        log,
        config_red,
        task_id=OTHER_TASK_ID,
        branch="task-b",
        delivery_sha=second_sha,
    )
    assert blocked.status == "base_red"
    assert tip in blocked.detail
    assert not (queue_directory(env, repo) / f"merge-state-{OTHER_TASK_ID}.json").exists()

    # Assign the failing task as the fix task; clearing needs no base gate.
    health.mark(tip, red=True, fix_task=OTHER_TASK_ID)
    config_clear = make_config()
    record_evidence(store, second_sha, config_clear, task_id=OTHER_TASK_ID)
    repaired = merge(
        env,
        repo,
        store,
        log,
        config_clear,
        task_id=OTHER_TASK_ID,
        branch="task-b",
        delivery_sha=second_sha,
    )
    assert repaired.status == "merged"
    assert health.read()["red"] is False
    assert health.read()["fixTask"] is None

    third_sha = add_branch(repo, "task-c", {"c.txt": "c\n"})
    record_evidence(store, third_sha, config_clear, task_id=THIRD_TASK_ID)
    after = merge(
        env,
        repo,
        store,
        log,
        config_clear,
        task_id=THIRD_TASK_ID,
        branch="task-c",
        delivery_sha=third_sha,
    )
    assert after.status == "merged"


def test_full_gates_run_on_tip_when_base_gate_enabled(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)
    store = EvidenceStore(queue_directory(env, repo))
    log = GateRunLog(queue_directory(env, repo))
    marker = tmp_path / "full-ran.txt"
    full_code = "import sys\nopen(sys.argv[1], 'a', encoding='utf-8').write('full\\n')\n"
    config = GateConfig(
        quick=(GateCommand(argv=(sys.executable, "-c", "raise SystemExit(0)")),),
        full=(GateCommand(argv=(sys.executable, "-c", full_code, str(marker))),),
        setup=(),
        base_gate=True,
    )

    tip = prepare_merged_task(env, repo, store, log, config)

    assert marker.read_text(encoding="utf-8") == "full\n"
    entry = store.latest(tip, "full", setup_hash=config.setup_hash())
    assert entry is not None
    assert entry.green is True
    record = BaseHealth(queue_directory(env, repo)).read()
    assert record["red"] is False
    assert record["sha"] == tip


def test_next_merge_after_land_creates_new_integration_branch_from_new_base(
    tmp_path: Path,
) -> None:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)
    store = EvidenceStore(queue_directory(env, repo))
    log = GateRunLog(queue_directory(env, repo))
    config = make_config()

    prepare_merged_task(env, repo, store, log, config)
    first_delivery = git(repo, "rev-parse", "task-a")
    old_base = git(repo, "rev-parse", BASE_BRANCH)
    landed = land_merge(env, repo, store, log, config)
    assert landed.status == "landed"
    new_base = git(repo, "rev-parse", BASE_BRANCH)
    assert new_base != old_base

    # A stale metadata file from the removed branch must not pin the old base.
    metadata_path = queue_directory(env, repo) / f"integration-{QUEUE_ID}.json"
    metadata_path.write_text(
        json.dumps(
            {
                "schemaVersion": 1,
                "queueId": QUEUE_ID,
                "branch": integration_branch_name(QUEUE_ID),
                "baseSha": old_base,
                "path": str(integration_path(env)),
                "createdAt": utc_now(),
            }
        ),
        encoding="utf-8",
    )

    second_sha = add_branch(repo, "task-b", {"b.txt": "b\n"})
    record_evidence(store, second_sha, config, task_id=OTHER_TASK_ID)
    integration = ensure_integration(env, repo, queue_id=QUEUE_ID, base_sha=new_base)
    assert integration.base_sha == new_base
    assert git(integration.path, "rev-parse", "HEAD") == new_base
    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    assert metadata["baseSha"] == new_base

    outcome = merge(
        env,
        repo,
        store,
        log,
        config,
        task_id=OTHER_TASK_ID,
        branch="task-b",
        delivery_sha=second_sha,
    )
    assert outcome.status == "merged"
    assert outcome.tip_sha is not None
    assert git_ok(integration.path, "merge-base", "--is-ancestor", first_delivery, "HEAD")


def test_land_idempotent_after_crash_between_fast_forward_and_cleanup(
    tmp_path: Path,
) -> None:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)
    store = EvidenceStore(queue_directory(env, repo))
    log = GateRunLog(queue_directory(env, repo))
    config = make_config()

    tip = prepare_merged_task(env, repo, store, log, config)
    # Simulate a crash after the fast-forward but before the cleanup.
    git(repo, "merge", "--ff-only", tip)
    assert git(repo, "rev-parse", BASE_BRANCH) == tip

    outcome = land_merge(env, repo, store, log, config)

    assert outcome.status == "up_to_date"
    assert outcome.base_sha == tip
    assert not integration_path(env).exists()
    assert not git_ok(
        repo, "show-ref", "--verify", "--quiet", f"refs/heads/{integration_branch_name(QUEUE_ID)}"
    )


def test_land_cleans_up_already_landed_integration_even_when_base_red(
    tmp_path: Path,
) -> None:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)
    store = EvidenceStore(queue_directory(env, repo))
    log = GateRunLog(queue_directory(env, repo))
    config = make_config()

    tip = prepare_merged_task(env, repo, store, log, config)
    # Simulate a crash after the fast-forward but before the cleanup, then a
    # base failure that leaves the base red.
    git(repo, "merge", "--ff-only", tip)
    assert git(repo, "rev-parse", BASE_BRANCH) == tip
    BaseHealth(queue_directory(env, repo)).mark(tip, red=True)

    outcome = land_merge(env, repo, store, log, config)

    assert outcome.status == "up_to_date"
    assert outcome.base_sha == tip
    assert not integration_path(env).exists()
    assert not git_ok(
        repo, "show-ref", "--verify", "--quiet", f"refs/heads/{integration_branch_name(QUEUE_ID)}"
    )


def test_land_refused_without_green_evidence_on_tip(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)
    store = EvidenceStore(queue_directory(env, repo))
    log = GateRunLog(queue_directory(env, repo))
    config = make_config()
    base_sha = git(repo, "rev-parse", BASE_BRANCH)
    worktree = prepare_integration(env, repo, base_sha)

    (worktree / "unverified.txt").write_text("x\n", encoding="utf-8")
    git(worktree, "add", "unverified.txt")
    git(worktree, "commit", "-q", "-m", "unverified work")
    tip = git(worktree, "rev-parse", "HEAD")

    outcome = land_merge(env, repo, store, log, config)

    assert outcome.status == "refused"
    assert "evidence" in outcome.detail.lower()
    assert git(worktree, "rev-parse", "HEAD") == tip
    assert git(repo, "rev-parse", BASE_BRANCH) == base_sha


def test_land_red_after_base_merge_resets_integration(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)
    store = EvidenceStore(queue_directory(env, repo))
    log = GateRunLog(queue_directory(env, repo))
    quick = "import pathlib, sys; sys.exit(1 if pathlib.Path('maintainer.txt').exists() else 0)"
    config = make_config(quick=quick)

    tip = prepare_merged_task(env, repo, store, log, config)
    maintainer_sha = commit_on_base(
        repo, "maintainer.txt", "maintainer\n", "maintainer edit breaks the gates"
    )
    worktree = integration_path(env)

    outcome = land_merge(env, repo, store, log, config)

    assert outcome.status == "red"
    assert outcome.base_sha == maintainer_sha
    assert git(worktree, "rev-parse", "HEAD") == tip
    assert git(worktree, "status", "--porcelain") == ""
    assert git(repo, "rev-parse", BASE_BRANCH) == maintainer_sha
    assert not (repo / "a.txt").exists()
    marker = subprocess.run(
        ["git", "rev-parse", "-q", "--verify", "MERGE_HEAD"],
        cwd=worktree,
        capture_output=True,
    )
    assert marker.returncode != 0


def test_fix_task_may_merge_while_base_red_and_clears_health(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)
    store = EvidenceStore(queue_directory(env, repo))
    log = GateRunLog(queue_directory(env, repo))
    config = make_config()
    base_sha = git(repo, "rev-parse", BASE_BRANCH)
    health = BaseHealth(queue_directory(env, repo))
    health.mark(base_sha, red=True, fix_task=TASK_ID)

    delivery_sha = add_branch(repo, "task-a", {"a.txt": "a\n"})
    record_evidence(store, delivery_sha, config)
    prepare_integration(env, repo, base_sha)

    outcome = merge(env, repo, store, log, config, delivery_sha=delivery_sha)

    assert outcome.status == "merged"
    record = health.read()
    assert record["red"] is False
    assert record["fixTask"] is None
    assert record["sha"] == outcome.tip_sha


def test_corrupt_base_health_file_is_red(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)
    directory = queue_directory(env, repo)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "base-health.json"
    health = BaseHealth(directory)

    missing = health.read()
    assert missing["red"] is False
    assert missing["sha"] is None
    assert health.is_red() is False

    path.write_text("{not json", encoding="utf-8")
    assert health.is_red() is True
    with pytest.raises(BaseHealthError):
        health.read()

    path.write_text(json.dumps({"schemaVersion": 99, "red": False}), encoding="utf-8")
    assert health.is_red() is True
    with pytest.raises(BaseHealthError):
        health.read()


@pytest.mark.parametrize("already_landed", [False, True])
def test_land_keeps_dirty_integration_checkout(tmp_path: Path, already_landed: bool) -> None:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)
    store = EvidenceStore(queue_directory(env, repo))
    log = GateRunLog(queue_directory(env, repo))
    config = make_config()
    tip = prepare_merged_task(env, repo, store, log, config)
    if already_landed:
        git(repo, "merge", "--ff-only", tip)
    base = git(repo, "rev-parse", BASE_BRANCH)
    draft = integration_path(env) / "file.txt"
    draft.write_text("unfinished\n", encoding="utf-8")

    outcome = land_merge(env, repo, store, log, config)

    assert outcome.status == "refused"
    assert git(repo, "rev-parse", BASE_BRANCH) == base
    assert draft.read_text(encoding="utf-8") == "unfinished\n"
    assert merged_tip(env) == tip


def test_recovery_keeps_foreign_worktree_at_old_integration_path(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)
    store = EvidenceStore(queue_directory(env, repo))
    log = GateRunLog(queue_directory(env, repo))
    config = make_config()
    tip = prepare_merged_task(env, repo, store, log, config)
    git(repo, "merge", "--ff-only", tip)
    path = integration_path(env)
    git(repo, "worktree", "remove", str(path))
    git(repo, "worktree", "add", "-b", "unrelated", str(path), tip)

    outcome = land_merge(env, repo, store, log, config)

    assert outcome.status == "refused"
    assert git(path, "branch", "--show-current") == "unrelated"
    assert git(repo, "rev-parse", integration_branch_name(QUEUE_ID)) == tip


def test_land_never_forces_removal_of_untracked_integration_files(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)
    store = EvidenceStore(queue_directory(env, repo))
    log = GateRunLog(queue_directory(env, repo))
    config = make_config()
    tip = prepare_merged_task(env, repo, store, log, config)
    draft = integration_path(env) / "notes.txt"
    draft.write_text("keep\n", encoding="utf-8")

    outcome = land_merge(env, repo, store, log, config)

    assert outcome.status == "landed"
    assert "cleanup incomplete" in outcome.detail
    assert draft.read_text(encoding="utf-8") == "keep\n"
    assert (queue_directory(env, repo) / f"integration-{QUEUE_ID}.json").exists()
    draft.unlink()
    assert land_merge(env, repo, store, log, config).status == "up_to_date"
    assert git(repo, "rev-parse", BASE_BRANCH) == tip
    assert not integration_path(env).exists()


def test_recovery_finishes_after_only_the_integration_worktree_was_removed(
    tmp_path: Path,
) -> None:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)
    store = EvidenceStore(queue_directory(env, repo))
    log = GateRunLog(queue_directory(env, repo))
    config = make_config()
    tip = prepare_merged_task(env, repo, store, log, config)
    git(repo, "merge", "--ff-only", tip)
    git(repo, "worktree", "remove", str(integration_path(env)))

    outcome = land_merge(env, repo, store, log, config)

    assert outcome.status == "up_to_date"
    assert "cleanup incomplete" not in outcome.detail
    assert not git_ok(repo, "rev-parse", "--verify", integration_branch_name(QUEUE_ID))
    assert not (queue_directory(env, repo) / f"integration-{QUEUE_ID}.json").exists()


def test_recovery_after_base_merge_rechecks_without_another_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)
    store = EvidenceStore(queue_directory(env, repo))
    log = GateRunLog(queue_directory(env, repo))
    config = make_config()
    prepare_merged_task(env, repo, store, log, config)
    base = commit_on_base(repo, "maintainer.txt", "important\n", "maintainer")

    def interrupted(*args, **kwargs):
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(landing_module, "_gate", interrupted)
        with pytest.raises(KeyboardInterrupt):
            land_merge(env, repo, store, log, config)
    tip = merged_tip(env)
    assert git(repo, "rev-parse", "HEAD") == base
    assert land_merge(env, repo, store, log, config).status == "landed"
    assert git(repo, "rev-parse", "HEAD") == tip
    proof = store.latest(tip, "quick")
    assert proof and proof.approves(config, "land", QUEUE_ID)


def test_failed_landing_gate_keeps_edits(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)
    store = EvidenceStore(queue_directory(env, repo))
    log = GateRunLog(queue_directory(env, repo))
    config = make_config(
        quick="from pathlib import Path; p=Path('maintainer.txt'); p.exists() and p.write_text('retained')"
    )
    prepare_merged_task(env, repo, store, log, config)
    base = commit_on_base(repo, "maintainer.txt", "important\n", "maintainer")
    assert land_merge(env, repo, store, log, config).status == "refused"
    assert git(repo, "rev-parse", "HEAD") == base
    assert (integration_path(env) / "maintainer.txt").read_text() == "retained"
