"""Serial merge with resumable state (plan Task 8).

Each test drives a real Git repository in ``tmp_path``. The runtime-owned
integration worktree lives under the isolated agents state root, never in the
source checkout.
"""

from __future__ import annotations

import json
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

import pytest

from pitwall.agents import merge as merge_module
from pitwall.agents.evidence import EvidenceEntry, EvidenceStore, GateRunLog
from pitwall.agents.gate_config import GateCommand, GateConfig
from pitwall.agents.landing import BaseHealth
from pitwall.agents.merge import (
    ensure_integration,
    integration_branch_name,
    merge_task,
)
from pitwall.agents.queue_store import queue_directory
from pitwall.agents.run_store import state_root, utc_now

QUEUE_ID = "queue-1"
TASK_ID = "T-001"
OTHER_TASK_ID = "T-002"
DISPATCH_ID = "dispatch-1"
OTHER_SHA = "0" * 40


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
            (repo / filename).write_text(text, encoding="utf-8")
            git(repo, "add", filename)
        git(repo, "commit", "-q", "-m", f"work on {name}")
        return git(repo, "rev-parse", "HEAD")
    finally:
        git(repo, "checkout", "-q", "main")


def make_env(tmp_path: Path) -> dict[str, str]:
    return {"PITWALL_AGENTS_STATE_HOME": str(tmp_path / "state")}


def make_config(code: str = "raise SystemExit(0)") -> GateConfig:
    return GateConfig(
        quick=(GateCommand(argv=(sys.executable, "-c", code)),),
        full=(),
        setup=(),
    )


def empty_config() -> GateConfig:
    return GateConfig(quick=(), full=(), setup=())


def record_evidence(
    store: EvidenceStore,
    sha: str,
    config: GateConfig,
    *,
    task_id: str = TASK_ID,
    green: bool = True,
    setup_hash: str | None = None,
    kind: str = "quick",
) -> EvidenceEntry:
    entry = EvidenceEntry(
        sha=sha,
        clean=True,
        kind=kind,
        commands=tuple({"argv": list(cmd.argv), "exitCode": 0} for cmd in config.quick),
        setup_hash=config.setup_hash() if setup_hash is None else setup_hash,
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


def prepare_integration(env: dict[str, str], repo: Path, base_sha: str) -> None:
    """Create the queue's integration branch from the pinned base commit."""

    ensure_integration(env, repo, queue_id=QUEUE_ID, base_sha=base_sha)


def state_file(env: dict[str, str], repo: Path, task_id: str = TASK_ID) -> Path:
    return queue_directory(env, repo) / f"merge-state-{task_id}.json"


def integration_path(env: dict[str, str]) -> Path:
    return state_root(env) / "integration" / QUEUE_ID


def merge_commit_count(path: Path) -> int:
    return int(git(path, "rev-list", "--count", "--merges", "HEAD"))


def test_integration_branch_name() -> None:
    assert integration_branch_name(QUEUE_ID) == f"pitwall-queue/{QUEUE_ID}"


def test_ensure_integration_is_idempotent_and_creates_worktree(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    main_sha = git(repo, "rev-parse", "HEAD")
    env = make_env(tmp_path)

    first = ensure_integration(env, repo, queue_id=QUEUE_ID, base_sha=main_sha)
    second = ensure_integration(env, repo, queue_id=QUEUE_ID, base_sha=main_sha)

    assert first == second
    assert first.branch == integration_branch_name(QUEUE_ID)
    assert first.path == integration_path(env)
    assert first.base_sha == main_sha
    assert git(first.path, "rev-parse", "HEAD") == main_sha
    assert git(repo, "rev-parse", "--abbrev-ref", "HEAD") == "main"


def test_merges_with_no_ff_and_records_merge_tip_evidence(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    main_sha = git(repo, "rev-parse", "HEAD")
    delivery_sha = add_branch(repo, "task-a", {"a.txt": "a\n"})
    env = make_env(tmp_path)
    store = EvidenceStore(queue_directory(env, repo))
    log = GateRunLog(queue_directory(env, repo))
    config = make_config()
    record_evidence(store, delivery_sha, config)

    prepare_integration(env, repo, main_sha)
    outcome = merge(env, repo, store, log, config, delivery_sha=delivery_sha)

    assert outcome.status == "merged"
    assert outcome.merged_sha == outcome.tip_sha
    parents = git(repo, "rev-list", "--parents", "-n", "1", outcome.tip_sha).split()
    assert len(parents) == 3
    assert parents[1] == main_sha
    assert parents[2] == delivery_sha

    worktree = integration_path(env)
    assert git(worktree, "rev-parse", "HEAD") == outcome.tip_sha
    tip_entry = store.latest(outcome.tip_sha, "merge-tip", setup_hash=config.setup_hash())
    assert tip_entry is not None
    assert tip_entry.sha == outcome.tip_sha
    assert tip_entry.green is True
    assert store.latest(outcome.tip_sha, "quick", setup_hash=config.setup_hash()) is not None

    # The user's checkout is untouched.
    assert git(repo, "rev-parse", "--abbrev-ref", "HEAD") == "main"
    assert git(repo, "rev-parse", "HEAD") == main_sha


def test_two_tasks_merge_one_at_a_time_under_lock(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    main_sha = git(repo, "rev-parse", "main")
    first_sha = add_branch(repo, "task-a", {"a.txt": "a\n"})
    second_sha = add_branch(repo, "task-b", {"b.txt": "b\n"})
    env = make_env(tmp_path)
    store = EvidenceStore(queue_directory(env, repo))
    log = GateRunLog(queue_directory(env, repo))

    record = tmp_path / "gate-order.log"
    script = (
        "import sys, time\n"
        "path = sys.argv[1]\n"
        "open(path, 'a', encoding='utf-8').write('start\\n')\n"
        "time.sleep(0.2)\n"
        "open(path, 'a', encoding='utf-8').write('end\\n')\n"
    )
    config = GateConfig(
        quick=(GateCommand(argv=(sys.executable, "-c", script, str(record))),),
        full=(),
        setup=(),
    )
    record_evidence(store, first_sha, config, task_id=TASK_ID)
    record_evidence(store, second_sha, config, task_id=OTHER_TASK_ID)

    prepare_integration(env, repo, main_sha)
    outcomes: dict[str, merge_module.MergeOutcome] = {}
    errors: list[BaseException] = []
    barrier = threading.Barrier(2)

    def work(task_id: str, branch: str, sha: str) -> None:
        barrier.wait()
        try:
            outcomes[task_id] = merge(
                env,
                repo,
                store,
                log,
                config,
                task_id=task_id,
                branch=branch,
                delivery_sha=sha,
            )
        except BaseException as exc:
            errors.append(exc)

    threads = [
        threading.Thread(target=work, args=(TASK_ID, "task-a", first_sha)),
        threading.Thread(target=work, args=(OTHER_TASK_ID, "task-b", second_sha)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)

    assert errors == []
    assert outcomes[TASK_ID].status == "merged"
    assert outcomes[OTHER_TASK_ID].status == "merged"
    assert record.read_text(encoding="utf-8").split() == ["start", "end", "start", "end"]


def test_refuses_while_git_merge_in_progress(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    main_sha = git(repo, "rev-parse", "HEAD")
    delivery_sha = add_branch(repo, "task-a", {"a.txt": "a\n"})
    other_sha = add_branch(repo, "task-b", {"b.txt": "b\n"})
    env = make_env(tmp_path)
    store = EvidenceStore(queue_directory(env, repo))
    log = GateRunLog(queue_directory(env, repo))
    config = make_config()
    record_evidence(store, delivery_sha, config)

    worktree = ensure_integration(env, repo, queue_id=QUEUE_ID, base_sha=main_sha)
    subprocess.run(
        ["git", "merge", "--no-ff", "--no-commit", other_sha],
        cwd=worktree.path,
        check=True,
        capture_output=True,
    )
    marker = subprocess.run(
        ["git", "rev-parse", "-q", "--verify", "MERGE_HEAD"],
        cwd=worktree.path,
        capture_output=True,
    )
    assert marker.returncode == 0

    outcome = merge(env, repo, store, log, config, delivery_sha=delivery_sha)

    assert outcome.status == "refused"
    assert "progress" in outcome.detail.lower() or "merge" in outcome.detail.lower()
    subprocess.run(["git", "merge", "--abort"], cwd=worktree.path, check=True, capture_output=True)


def test_requires_delivery_green_evidence(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    main_sha = git(repo, "rev-parse", "main")
    delivery_sha = add_branch(repo, "task-a", {"a.txt": "a\n"})
    env = make_env(tmp_path)
    store = EvidenceStore(queue_directory(env, repo))
    log = GateRunLog(queue_directory(env, repo))
    config = make_config()

    no_evidence = merge(env, repo, store, log, config, delivery_sha=delivery_sha)
    assert no_evidence.status == "refused"
    assert "evidence" in no_evidence.detail.lower()

    record_evidence(store, OTHER_SHA, config)
    wrong_sha = merge(env, repo, store, log, config, delivery_sha=delivery_sha)
    assert wrong_sha.status == "refused"

    record_evidence(store, delivery_sha, config, setup_hash="f" * 64)
    wrong_setup = merge(env, repo, store, log, config, delivery_sha=delivery_sha)
    assert wrong_setup.status == "refused"

    record_evidence(store, delivery_sha, config, green=False)
    red_delivery = merge(env, repo, store, log, config, delivery_sha=delivery_sha)
    assert red_delivery.status == "refused"

    # Nothing was merged before the delivery evidence was green.
    branch = integration_branch_name(QUEUE_ID)
    exists = subprocess.run(
        ["git", "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"],
        cwd=repo,
        capture_output=True,
    )
    assert exists.returncode != 0

    record_evidence(store, delivery_sha, config)
    prepare_integration(env, repo, main_sha)
    merged = merge(env, repo, store, log, config, delivery_sha=delivery_sha)
    assert merged.status == "merged"


def test_empty_gate_config_refused(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    delivery_sha = add_branch(repo, "task-a", {"a.txt": "a\n"})
    env = make_env(tmp_path)
    store = EvidenceStore(queue_directory(env, repo))
    log = GateRunLog(queue_directory(env, repo))
    config = empty_config()
    record_evidence(store, delivery_sha, config)

    outcome = merge(env, repo, store, log, config, delivery_sha=delivery_sha)

    assert outcome.status == "refused"
    assert "gate" in outcome.detail.lower()
    branch = integration_branch_name(QUEUE_ID)
    exists = subprocess.run(
        ["git", "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"],
        cwd=repo,
        capture_output=True,
    )
    assert exists.returncode != 0


def test_conflict_aborts_cleanly_and_reports_conflict(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    main_sha = git(repo, "rev-parse", "main")
    first_sha = add_branch(repo, "task-a", {"file.txt": "a\n"})
    second_sha = add_branch(repo, "task-b", {"file.txt": "b\n"})
    env = make_env(tmp_path)
    store = EvidenceStore(queue_directory(env, repo))
    log = GateRunLog(queue_directory(env, repo))
    config = make_config()
    record_evidence(store, first_sha, config, task_id=TASK_ID)
    record_evidence(store, second_sha, config, task_id=OTHER_TASK_ID)

    prepare_integration(env, repo, main_sha)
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
        task_id=OTHER_TASK_ID,
        branch="task-b",
        delivery_sha=second_sha,
    )

    assert conflict.status == "conflict"
    assert conflict.merged_sha is None
    assert conflict.tip_sha == before
    assert git(worktree, "rev-parse", "HEAD") == before
    assert git(worktree, "status", "--porcelain") == ""
    marker = subprocess.run(
        ["git", "rev-parse", "-q", "--verify", "MERGE_HEAD"],
        cwd=worktree,
        capture_output=True,
    )
    assert marker.returncode != 0


def test_red_merge_tip_reports_red_and_marks_nothing_merged(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    main_sha = git(repo, "rev-parse", "main")
    delivery_sha = add_branch(repo, "task-a", {"a.txt": "a\n"})
    env = make_env(tmp_path)
    store = EvidenceStore(queue_directory(env, repo))
    log = GateRunLog(queue_directory(env, repo))
    config = make_config("raise SystemExit(1)")
    # The delivery gate is green in the store; the same commands fail on the tip.
    record_evidence(store, delivery_sha, config)

    prepare_integration(env, repo, main_sha)
    outcome = merge(env, repo, store, log, config, delivery_sha=delivery_sha)

    assert outcome.status == "red"
    assert outcome.merged_sha is None
    assert outcome.tip_sha is not None
    assert git(integration_path(env), "rev-parse", "HEAD") == main_sha
    assert outcome.tip_sha != main_sha
    quick = store.latest(outcome.tip_sha, "quick", setup_hash=config.setup_hash())
    assert quick is not None
    assert quick.green is False
    tip_entry = store.latest(outcome.tip_sha, "merge-tip", setup_hash=config.setup_hash())
    assert tip_entry is not None
    assert tip_entry.green is False

    state = json.loads(state_file(env, repo).read_text(encoding="utf-8"))
    assert state["status"] == "red"
    assert state.get("mergedSha") is None


def test_task_marked_merged_only_when_tip_contains_delivery_sha(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = make_repo(tmp_path / "repo")
    main_sha = git(repo, "rev-parse", "main")
    delivery_sha = add_branch(repo, "task-a", {"a.txt": "a\n"})
    env = make_env(tmp_path)
    store = EvidenceStore(queue_directory(env, repo))
    log = GateRunLog(queue_directory(env, repo))
    config = make_config()
    record_evidence(store, delivery_sha, config)

    prepare_integration(env, repo, main_sha)
    with monkeypatch.context() as patched:
        patched.setattr(merge_module, "_verify_contains_delivery", lambda *args, **kwargs: False)
        not_contained = merge(env, repo, store, log, config, delivery_sha=delivery_sha)

    assert not_contained.status != "merged"
    assert not_contained.merged_sha is None
    state = json.loads(state_file(env, repo).read_text(encoding="utf-8"))
    assert state["status"] != "merged"
    assert state.get("mergedSha") is None

    contained = merge(env, repo, store, log, config, delivery_sha=delivery_sha)

    assert contained.status == "merged"
    assert contained.merged_sha == contained.tip_sha
    state = json.loads(state_file(env, repo).read_text(encoding="utf-8"))
    assert state["status"] == "merged"
    assert state["mergedSha"] == contained.tip_sha


def test_resume_after_kill_between_merge_and_gates_runs_only_remaining_steps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = make_repo(tmp_path / "repo")
    main_sha = git(repo, "rev-parse", "main")
    delivery_sha = add_branch(repo, "task-a", {"a.txt": "a\n"})
    env = make_env(tmp_path)
    store = EvidenceStore(queue_directory(env, repo))
    log = GateRunLog(queue_directory(env, repo))
    config = make_config()
    record_evidence(store, delivery_sha, config)
    prepare_integration(env, repo, main_sha)
    real_run_gates = merge_module.run_gates

    def interrupted(*args: Any, **kwargs: Any) -> Any:
        raise KeyboardInterrupt

    monkeypatch.setattr(merge_module, "run_gates", interrupted)
    with pytest.raises(KeyboardInterrupt):
        merge(env, repo, store, log, config, delivery_sha=delivery_sha)
    monkeypatch.setattr(merge_module, "run_gates", real_run_gates)

    worktree = integration_path(env)
    merge_tip = git(worktree, "rev-parse", "HEAD")
    assert merge_commit_count(worktree) == 1

    state = json.loads(state_file(env, repo).read_text(encoding="utf-8"))
    assert state["steps"]["merge"] == "done"
    assert state["steps"]["gates"] == "started"
    assert state["mergeTip"] == merge_tip

    resumed = merge(env, repo, store, log, config, delivery_sha=delivery_sha, resume=True)

    assert resumed.status == "merged"
    assert resumed.tip_sha == merge_tip
    assert git(worktree, "rev-parse", "HEAD") == merge_tip
    assert merge_commit_count(worktree) == 1
    state = json.loads(state_file(env, repo).read_text(encoding="utf-8"))
    assert state["steps"]["gates"] == "done"
    assert state["steps"]["verify"] == "done"
    assert store.latest(merge_tip, "merge-tip", setup_hash=config.setup_hash()) is not None


def test_resume_with_stale_state_for_other_task_is_rejected(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    main_sha = git(repo, "rev-parse", "main")
    first_sha = add_branch(repo, "task-a", {"a.txt": "a\n"})
    second_sha = add_branch(repo, "task-b", {"b.txt": "b\n"})
    env = make_env(tmp_path)
    store = EvidenceStore(queue_directory(env, repo))
    log = GateRunLog(queue_directory(env, repo))
    config = make_config()
    record_evidence(store, first_sha, config, task_id=TASK_ID)
    record_evidence(store, second_sha, config, task_id=OTHER_TASK_ID)

    prepare_integration(env, repo, main_sha)
    merged = merge(
        env,
        repo,
        store,
        log,
        config,
        task_id=OTHER_TASK_ID,
        branch="task-b",
        delivery_sha=second_sha,
    )
    assert merged.status == "merged"
    worktree = integration_path(env)
    tip_before = git(worktree, "rev-parse", "HEAD")

    foreign = json.loads(state_file(env, repo, OTHER_TASK_ID).read_text(encoding="utf-8"))
    state_file(env, repo, TASK_ID).write_text(json.dumps(foreign), encoding="utf-8")

    other_task = merge(
        env,
        repo,
        store,
        log,
        config,
        task_id=TASK_ID,
        branch="task-a",
        delivery_sha=first_sha,
        resume=True,
    )
    assert other_task.status == "refused"
    assert "state" in other_task.detail.lower() or "task" in other_task.detail.lower()

    stale = dict(foreign)
    stale["taskId"] = TASK_ID
    stale["branch"] = "task-a"
    stale["deliverySha"] = OTHER_SHA
    state_file(env, repo, TASK_ID).write_text(json.dumps(stale), encoding="utf-8")

    other_delivery = merge(
        env,
        repo,
        store,
        log,
        config,
        task_id=TASK_ID,
        branch="task-a",
        delivery_sha=first_sha,
        resume=True,
    )
    assert other_delivery.status == "refused"
    assert git(worktree, "rev-parse", "HEAD") == tip_before


def test_merge_refused_without_integration(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    delivery_sha = add_branch(repo, "task-a", {"a.txt": "a\n"})
    env = make_env(tmp_path)
    store = EvidenceStore(queue_directory(env, repo))
    log = GateRunLog(queue_directory(env, repo))
    config = make_config()
    record_evidence(store, delivery_sha, config)

    outcome = merge(env, repo, store, log, config, delivery_sha=delivery_sha)

    branch = integration_branch_name(QUEUE_ID)
    assert outcome.status == "refused"
    assert branch in outcome.detail
    assert "ensure_integration" in outcome.detail
    assert "pinned base commit" in outcome.detail
    exists = subprocess.run(
        ["git", "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"],
        cwd=repo,
        capture_output=True,
    )
    assert exists.returncode != 0


def test_integration_uses_pinned_base_not_checkout_head(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    base_a = git(repo, "rev-parse", "main")
    delivery_sha = add_branch(repo, "task-a", {"a.txt": "a\n"})
    env = make_env(tmp_path)
    store = EvidenceStore(queue_directory(env, repo))
    log = GateRunLog(queue_directory(env, repo))
    config = make_config()
    record_evidence(store, delivery_sha, config)
    prepare_integration(env, repo, base_a)

    # The maintainer moves the checkout on while the queue runs.
    (repo / "later.txt").write_text("later\n", encoding="utf-8")
    git(repo, "add", "later.txt")
    git(repo, "commit", "-q", "-m", "maintainer edit after the pin")
    base_b = git(repo, "rev-parse", "main")
    assert base_b != base_a

    outcome = merge(env, repo, store, log, config, delivery_sha=delivery_sha)

    assert outcome.status == "merged"
    worktree = integration_path(env)
    # The integration history contains the pinned base A and never B.
    git(worktree, "merge-base", "--is-ancestor", base_a, "HEAD")
    not_b = subprocess.run(
        ["git", "merge-base", "--is-ancestor", base_b, "HEAD"],
        cwd=worktree,
        capture_output=True,
    )
    assert not_b.returncode != 0
    state = json.loads(state_file(env, repo).read_text(encoding="utf-8"))
    assert state["baseSha"] == base_a


def test_red_tip_does_not_poison_next_task(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    main_sha = git(repo, "rev-parse", "main")
    first_sha = add_branch(repo, "task-a", {"a.txt": "a\n"})
    second_sha = add_branch(repo, "task-b", {"b.txt": "b\n"})
    env = make_env(tmp_path)
    store = EvidenceStore(queue_directory(env, repo))
    log = GateRunLog(queue_directory(env, repo))
    config = make_config(
        "import pathlib, sys; sys.exit(1 if pathlib.Path('a.txt').exists() else 0)"
    )
    record_evidence(store, first_sha, config, task_id=TASK_ID)
    record_evidence(store, second_sha, config, task_id=OTHER_TASK_ID)
    prepare_integration(env, repo, main_sha)
    worktree = integration_path(env)

    red = merge(env, repo, store, log, config, delivery_sha=first_sha)
    assert red.status == "red"
    assert git(worktree, "rev-parse", "HEAD") == main_sha

    green = merge(
        env,
        repo,
        store,
        log,
        config,
        task_id=OTHER_TASK_ID,
        branch="task-b",
        delivery_sha=second_sha,
    )
    assert green.status == "merged"
    assert green.tip_sha is not None
    tip_entry = store.latest(green.tip_sha, "merge-tip", setup_hash=config.setup_hash())
    assert tip_entry is not None
    assert tip_entry.green is True


def test_red_reset_is_idempotent_on_resume(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    main_sha = git(repo, "rev-parse", "main")
    delivery_sha = add_branch(repo, "task-a", {"a.txt": "a\n"})
    env = make_env(tmp_path)
    store = EvidenceStore(queue_directory(env, repo))
    log = GateRunLog(queue_directory(env, repo))
    config = make_config("raise SystemExit(1)")
    record_evidence(store, delivery_sha, config)
    prepare_integration(env, repo, main_sha)
    worktree = integration_path(env)

    red = merge(env, repo, store, log, config, delivery_sha=delivery_sha)
    assert red.status == "red"
    assert git(worktree, "rev-parse", "HEAD") == main_sha
    commits = git(worktree, "rev-list", "--count", "HEAD")

    # Simulate a crash after the reset but before the verify step finished.
    state = json.loads(state_file(env, repo).read_text(encoding="utf-8"))
    state["status"] = "in_progress"
    state["steps"]["verify"] = "started"
    state_file(env, repo).write_text(json.dumps(state), encoding="utf-8")

    resumed = merge(env, repo, store, log, config, delivery_sha=delivery_sha, resume=True)
    assert resumed.status == "red"
    assert resumed.tip_sha == red.tip_sha
    assert git(worktree, "rev-parse", "HEAD") == main_sha
    assert git(worktree, "rev-list", "--count", "HEAD") == commits

    # Resuming the terminal state is also a no-op.
    again = merge(env, repo, store, log, config, delivery_sha=delivery_sha, resume=True)
    assert again.status == "red"
    assert git(worktree, "rev-parse", "HEAD") == main_sha
    assert git(worktree, "rev-list", "--count", "HEAD") == commits


def test_merge_refused_base_red_for_fresh_merge_but_not_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = make_repo(tmp_path / "repo")
    main_sha = git(repo, "rev-parse", "main")
    delivery_sha = add_branch(repo, "task-a", {"a.txt": "a\n"})
    other_sha = add_branch(repo, "task-b", {"b.txt": "b\n"})
    env = make_env(tmp_path)
    store = EvidenceStore(queue_directory(env, repo))
    log = GateRunLog(queue_directory(env, repo))
    config = make_config()
    record_evidence(store, delivery_sha, config, task_id=TASK_ID)
    record_evidence(store, other_sha, config, task_id=OTHER_TASK_ID)
    prepare_integration(env, repo, main_sha)
    real_run_gates = merge_module.run_gates

    def interrupted(*args: Any, **kwargs: Any) -> Any:
        raise KeyboardInterrupt

    monkeypatch.setattr(merge_module, "run_gates", interrupted)
    with pytest.raises(KeyboardInterrupt):
        merge(env, repo, store, log, config, delivery_sha=delivery_sha)
    monkeypatch.setattr(merge_module, "run_gates", real_run_gates)

    merge_tip = git(integration_path(env), "rev-parse", "HEAD")
    BaseHealth(queue_directory(env, repo)).mark(merge_tip, red=True)

    fresh = merge(
        env,
        repo,
        store,
        log,
        config,
        task_id=OTHER_TASK_ID,
        branch="task-b",
        delivery_sha=other_sha,
    )
    assert fresh.status == "base_red"
    assert fresh.merged_sha is None
    assert merge_tip in fresh.detail
    assert not state_file(env, repo, OTHER_TASK_ID).exists()

    # A resume is never refused for base health: it finishes the cut-off merge.
    resumed = merge(env, repo, store, log, config, delivery_sha=delivery_sha, resume=True)
    assert resumed.status == "merged"
    assert resumed.tip_sha == merge_tip


@pytest.mark.parametrize("mutation", ["task", "dispatch", "policy", "commands", "dirty"])
def test_unrelated_green_entry_cannot_authorize_merge(tmp_path: Path, mutation: str) -> None:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)
    store = EvidenceStore(queue_directory(env, repo))
    log = GateRunLog(queue_directory(env, repo))
    config = make_config()
    sha = add_branch(repo, "task-a", {"a.txt": "a\n"})
    entry = record_evidence(store, sha, config).to_dict()
    if mutation == "task":
        entry["taskId"] = OTHER_TASK_ID
    elif mutation == "dispatch":
        entry["dispatchId"] = "unrelated"
    elif mutation == "policy":
        entry.pop("policyVersion")
    elif mutation == "commands":
        entry["commands"][0]["argv"] = ["true"]
    else:
        entry["clean"] = False
    store.append(EvidenceEntry.from_dict(entry))
    prepare_integration(env, repo, git(repo, "rev-parse", "HEAD"))
    worktree = integration_path(env)
    outcome = merge(env, repo, store, log, config, delivery_sha=sha)
    assert outcome.status == "refused"
    assert merge_commit_count(worktree) == 0


def test_merged_resume_refuses_moved_tip(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)
    store = EvidenceStore(queue_directory(env, repo))
    log = GateRunLog(queue_directory(env, repo))
    config = make_config()
    sha = add_branch(repo, "task-a", {"a.txt": "a\n"})
    record_evidence(store, sha, config)
    prepare_integration(env, repo, git(repo, "rev-parse", "HEAD"))
    worktree = integration_path(env)
    assert merge(env, repo, store, log, config, delivery_sha=sha).status == "merged"
    git(worktree, "commit", "--allow-empty", "-m", "new operator tip")
    tip = git(worktree, "rev-parse", "HEAD")
    assert merge(env, repo, store, log, config, delivery_sha=sha, resume=True).status == "refused"
    assert git(worktree, "rev-parse", "HEAD") == tip
