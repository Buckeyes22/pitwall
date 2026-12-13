"""Recovery hints on refusals (audit item C12).

A refusal states the problem; the operator had to guess the command that fixes
it. ``LandOutcome`` and ``MergeOutcome`` now carry a ``hint`` set at the known
refusal sites, and the CLI prints it as ``To resolve:`` after the detail. Hints
are advice only: nothing is run and nothing is pushed.

Each test drives the real landing/merge functions in a real Git repository; the
CLI tests drive ``pitwall agents`` the way ``test_runs_outcome_output.py`` does.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from pitwall.agents.evidence import EvidenceStore, GateRunLog
from pitwall.agents.gate_config import GateConfig
from pitwall.agents.landing import BaseHealth, land
from pitwall.agents.merge import (
    _ABORT_COMMANDS,
    _in_progress_hint,
    ensure_integration,
    merge_task,
)
from pitwall.agents.queue_store import QueueStore, queue_directory
from pitwall.agents.workspace import prepare_isolated_worktree
from tests.agents.shim_test_support import PITWALL
from tests.agents.test_land_upstream_sync import advance_remote, make_remote
from tests.agents.test_landing import (
    BASE_BRANCH,
    DISPATCH_ID,
    QUEUE_ID,
    TASK_ID,
    add_branch,
    git,
    integration_path,
    make_config,
    make_env,
    make_repo,
    prepare_integration,
    prepare_merged_task,
    record_evidence,
)

CLI_DISPATCH_ID = "11111111-1111-4111-8111-111111111111"
OTHER_BRANCH = "task-a"
SEQUENCER_BRANCH = "sequencer-source"
LAND = "pitwall agents runs land"


# --- helpers ---------------------------------------------------------------


def queue(env: dict[str, str], repo: Path) -> tuple[EvidenceStore, GateRunLog, GateConfig]:
    directory = queue_directory(env, repo)
    return EvidenceStore(directory), GateRunLog(directory), make_config()


def merge(
    env: dict[str, str],
    repo: Path,
    store: EvidenceStore,
    log: GateRunLog,
    config: GateConfig,
    *,
    delivery_sha: str,
    task_id: str = TASK_ID,
    branch: str = OTHER_BRANCH,
    resume: bool = False,
):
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


def write_state(
    env: dict[str, str],
    repo: Path,
    config: GateConfig,
    *,
    task_id: str = TASK_ID,
    delivery_sha: str,
    status: str = "in_progress",
) -> Path:
    """Write a schema-valid merge state, as an interrupted merge leaves behind."""

    path = queue_directory(env, repo) / f"merge-state-{task_id}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "schemaVersion": 1,
                "queueId": QUEUE_ID,
                "taskId": task_id,
                "branch": OTHER_BRANCH,
                "deliverySha": delivery_sha,
                "dispatchId": DISPATCH_ID,
                "setupHash": config.setup_hash(),
                "baseSha": None,
                "steps": {},
                "status": status,
                "detail": "merge started",
                "mergeTip": None,
                "mergedSha": None,
                "preMergeTip": None,
                "tipSha": None,
                "gateGreen": None,
                "gateRound": 0,
                "createdAt": "2026-01-01T00:00:00Z",
                "updatedAt": "2026-01-01T00:00:00Z",
            }
        ),
        encoding="utf-8",
    )
    return path


def cli(repo: Path, env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(PITWALL), "agents", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        env={**os.environ, **env},
        check=False,
        timeout=120,
    )


def set_gates(env: dict[str, str], repo: Path) -> None:
    QueueStore(env, repo).set_config(
        "gates", {"quick": [[sys.executable, "-c", "raise SystemExit(0)"]]}
    )


def pin(env: dict[str, str], repo: Path, branch: str) -> None:
    path = queue_directory(env, repo) / "run.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "queueId": QUEUE_ID,
                "baseSha": git(repo, "rev-parse", BASE_BRANCH),
                "baseBranch": branch,
            }
        ),
        encoding="utf-8",
    )


def assert_cli_hint(
    result: subprocess.CompletedProcess[str], *, hint: str, base_sha: str | None
) -> None:
    """The first line is unchanged; ``To resolve:`` and the hint go to stderr."""

    first = result.stdout.splitlines()[0]
    assert first.startswith(f"status=refused base={base_sha or 'none'}"), result.stdout
    assert "To resolve:" in result.stderr, result.stderr
    assert f"  {hint}" in result.stderr, result.stderr
    assert "To resolve:" not in result.stdout, result.stdout


def start_a_sequencer(repo: Path) -> None:
    """Leave a real ``.git/sequencer`` in ``repo`` with a clean tracked tree.

    A two-commit cherry-pick is started: the first patch adds a file and applies
    cleanly, the second rewrites ``file.txt`` and conflicts with the base
    branch's own change to it. ``--no-commit`` keeps git from also writing
    ``CHERRY_PICK_HEAD``, so the sequencer is the marker the checkout reports,
    and the ``reset --hard`` that restores a clean tree leaves it in place.
    """

    git(repo, "checkout", "-q", "-b", SEQUENCER_BRANCH, BASE_BRANCH)
    try:
        (repo / "added.txt").write_text("added\n", encoding="utf-8")
        git(repo, "add", "added.txt")
        git(repo, "commit", "-q", "-m", "first patch")
        (repo / "file.txt").write_text("picked\n", encoding="utf-8")
        git(repo, "commit", "-qam", "second patch")
    finally:
        git(repo, "checkout", "-q", BASE_BRANCH)
    (repo / "file.txt").write_text("base moved\n", encoding="utf-8")
    git(repo, "commit", "-qam", "base branch change")

    result = subprocess.run(
        ["git", "cherry-pick", "--no-commit", f"{SEQUENCER_BRANCH}~2..{SEQUENCER_BRANCH}"],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0, "the second cherry-picked commit was expected to conflict"
    assert (repo / git(repo, "rev-parse", "--git-path", "sequencer")).exists()
    git(repo, "reset", "--hard", "-q")


# --- land hint sites -------------------------------------------------------


def test_land_refuses_off_the_base_branch_with_the_checkout_command(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo").resolve()
    env = make_env(tmp_path)
    store, log, config = queue(env, repo)
    git(repo, "branch", "develop")

    outcome = land(
        env, repo, queue_id=QUEUE_ID, base_branch="develop", config=config, store=store, log=log
    )

    assert outcome.status == "refused"
    assert outcome.hint == f"git -C {repo} checkout develop"


def test_land_refuses_a_dirty_checkout_with_the_stash_advice(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo").resolve()
    env = make_env(tmp_path)
    store, log, config = queue(env, repo)
    prepare_merged_task(env, repo, store, log, config)
    (repo / "file.txt").write_text("dirty\n", encoding="utf-8")

    outcome = land(
        env, repo, queue_id=QUEUE_ID, base_branch=BASE_BRANCH, config=config, store=store, log=log
    )

    assert outcome.status == "refused"
    assert outcome.hint == f"commit or stash the changes in {repo}, then run: {LAND}"


def test_land_refuses_during_a_bisect_with_the_reset_command(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo").resolve()
    env = make_env(tmp_path)
    store, log, config = queue(env, repo)
    prepare_merged_task(env, repo, store, log, config)
    git(repo, "bisect", "start")

    outcome = land(
        env, repo, queue_id=QUEUE_ID, base_branch=BASE_BRANCH, config=config, store=store, log=log
    )

    assert outcome.status == "refused"
    assert "bisect" in outcome.detail
    assert outcome.hint == f"git -C {repo} bisect reset"
    git(repo, "bisect", "reset")


def test_land_refuses_an_integration_worktree_in_progress_with_its_own_path(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo").resolve()
    env = make_env(tmp_path)
    store, log, config = queue(env, repo)
    prepare_merged_task(env, repo, store, log, config)
    worktree = integration_path(env)
    git(worktree, "bisect", "start")

    outcome = land(
        env, repo, queue_id=QUEUE_ID, base_branch=BASE_BRANCH, config=config, store=store, log=log
    )

    assert outcome.status == "refused"
    assert "bisect" in outcome.detail
    assert outcome.hint == f"git -C {worktree} bisect reset"
    git(worktree, "bisect", "reset")


def test_land_refuses_a_sequencer_with_the_cherry_pick_abort(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo").resolve()
    env = make_env(tmp_path)
    store, log, config = queue(env, repo)
    prepare_merged_task(env, repo, store, log, config)
    start_a_sequencer(repo)

    outcome = land(
        env, repo, queue_id=QUEUE_ID, base_branch=BASE_BRANCH, config=config, store=store, log=log
    )

    assert outcome.status == "refused"
    assert "cherry-pick" in outcome.detail
    assert "sequencer" in outcome.detail
    assert outcome.hint == f"git -C {repo} cherry-pick --abort"
    git(repo, "cherry-pick", "--abort")


def test_land_refuses_a_base_behind_its_upstream_with_the_pull_command(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo").resolve()
    env = make_env(tmp_path)
    store, log, config = queue(env, repo)
    bare = make_remote(repo, tmp_path)
    prepare_merged_task(env, repo, store, log, config)
    advance_remote(bare, tmp_path)
    git(repo, "fetch", "-q", "origin")

    outcome = land(
        env, repo, queue_id=QUEUE_ID, base_branch=BASE_BRANCH, config=config, store=store, log=log
    )

    assert outcome.status == "refused"
    assert "behind" in outcome.detail
    assert outcome.hint == f"git -C {repo} pull, then {LAND}"


def test_land_refuses_a_diverged_base_with_the_rebase_command(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo").resolve()
    env = make_env(tmp_path)
    store, log, config = queue(env, repo)
    bare = make_remote(repo, tmp_path)
    prepare_merged_task(env, repo, store, log, config)
    (repo / "local.txt").write_text("local\n", encoding="utf-8")
    git(repo, "add", "local.txt")
    git(repo, "commit", "-q", "-m", "local commit")
    advance_remote(bare, tmp_path)
    git(repo, "fetch", "-q", "origin")

    outcome = land(
        env, repo, queue_id=QUEUE_ID, base_branch=BASE_BRANCH, config=config, store=store, log=log
    )

    assert outcome.status == "refused"
    assert "diverged" in outcome.detail
    assert outcome.hint == f"git -C {repo} pull --rebase, then {LAND}"


def test_land_base_red_carries_the_fix_the_gate_hint(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo").resolve()
    env = make_env(tmp_path)
    store, log, config = queue(env, repo)
    tip = prepare_merged_task(env, repo, store, log, config)
    BaseHealth(queue_directory(env, repo)).mark(tip, red=True)

    outcome = land(
        env, repo, queue_id=QUEUE_ID, base_branch=BASE_BRANCH, config=config, store=store, log=log
    )

    assert outcome.status == "base_red"
    assert outcome.hint == "fix the failing gate on the base, then run: pitwall agents runs land"


def test_land_without_green_evidence_says_to_run_the_queue_gates(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo").resolve()
    env = make_env(tmp_path)
    store, log, config = queue(env, repo)
    base_sha = git(repo, "rev-parse", BASE_BRANCH)
    worktree = prepare_integration(env, repo, base_sha)
    (worktree / "unverified.txt").write_text("x\n", encoding="utf-8")
    git(worktree, "add", "unverified.txt")
    git(worktree, "commit", "-q", "-m", "unverified work")

    outcome = land(
        env, repo, queue_id=QUEUE_ID, base_branch=BASE_BRANCH, config=config, store=store, log=log
    )

    assert outcome.status == "refused"
    assert "evidence" in outcome.detail
    assert (
        outcome.hint
        == "pitwall agents queue run to run the gates again, then pitwall agents runs land"
    )


# --- merge hint sites ------------------------------------------------------


def test_merge_stale_state_mismatch_says_to_abort_it(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo").resolve()
    env = make_env(tmp_path)
    store, log, config = queue(env, repo)
    delivery_sha = add_branch(repo, OTHER_BRANCH, {"a.txt": "a\n"})
    record_evidence(store, delivery_sha, config)
    write_state(env, repo, config, delivery_sha="0000000")

    outcome = merge(env, repo, store, log, config, delivery_sha=delivery_sha, resume=True)

    assert outcome.status == "refused"
    assert "stale merge state" in outcome.detail
    assert outcome.hint == (
        f"pitwall agents runs merge {TASK_ID} --abort to discard it, then merge again"
    )


def test_merge_unfinished_state_offers_resume_before_abort(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo").resolve()
    env = make_env(tmp_path)
    store, log, config = queue(env, repo)
    delivery_sha = add_branch(repo, OTHER_BRANCH, {"a.txt": "a\n"})
    record_evidence(store, delivery_sha, config)
    write_state(env, repo, config, delivery_sha=delivery_sha)

    outcome = merge(env, repo, store, log, config, delivery_sha=delivery_sha)

    assert outcome.status == "refused"
    assert "--resume" in outcome.detail
    assert outcome.hint is not None
    assert f"pitwall agents runs merge {TASK_ID} --resume" in outcome.hint
    assert f"pitwall agents runs merge {TASK_ID} --abort" in outcome.hint


def test_merge_busy_integration_worktree_names_its_abort_command(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo").resolve()
    env = make_env(tmp_path)
    store, log, config = queue(env, repo)
    base_sha = git(repo, "rev-parse", BASE_BRANCH)
    delivery_sha = add_branch(repo, OTHER_BRANCH, {"a.txt": "a\n"})
    record_evidence(store, delivery_sha, config)
    integration = ensure_integration(env, repo, queue_id=QUEUE_ID, base_sha=base_sha)
    git(integration.path, "bisect", "start")

    outcome = merge(env, repo, store, log, config, delivery_sha=delivery_sha)

    assert outcome.status == "refused"
    assert "bisect" in outcome.detail
    assert outcome.hint == f"git -C {integration.path} bisect reset"
    git(integration.path, "bisect", "reset")


# --- the abort command for every in-progress marker ------------------------

# The command each marker's abort must name. Spelled out here, not read back
# from the module, so a changed value in the module's own table fails a test.
EXPECTED_ABORT_COMMANDS = {
    "MERGE_HEAD": "merge --abort",
    "CHERRY_PICK_HEAD": "cherry-pick --abort",
    "REVERT_HEAD": "revert --abort",
    "REBASE_HEAD": "rebase --abort",
    "rebase-merge": "rebase --abort",
    "rebase-apply": "rebase --abort",
    "sequencer": "cherry-pick --abort",
    "BISECT_LOG": "bisect reset",
}


@pytest.mark.parametrize("marker", sorted(_ABORT_COMMANDS))
def test_every_in_progress_marker_has_its_abort_command(tmp_path: Path, marker: str) -> None:
    """Every marker a refusal can report names that marker's own abort command."""

    assert set(EXPECTED_ABORT_COMMANDS) == set(_ABORT_COMMANDS)
    expected = EXPECTED_ABORT_COMMANDS.get(marker, "<no expected command for this marker>")
    assert _in_progress_hint(tmp_path, marker) == f"git -C {tmp_path} {expected}"


# --- a refusal that has no known command -----------------------------------


def test_an_unlisted_refusal_has_no_hint_and_prints_no_to_resolve(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", BASE_BRANCH)
    git(repo, "config", "user.email", "hint-tests@example.invalid")
    git(repo, "config", "user.name", "Hint Tests")
    env = make_env(tmp_path)
    store, log, config = queue(env, repo)

    outcome = land(
        env,
        repo.resolve(),
        queue_id=QUEUE_ID,
        base_branch=BASE_BRANCH,
        config=config,
        store=store,
        log=log,
    )

    assert outcome.status == "refused"
    assert "no commit" in outcome.detail
    assert outcome.hint is None

    set_gates(env, repo)
    result = cli(repo, env, "runs", "land", "--queue-id", QUEUE_ID)
    assert result.returncode == 1, result.stdout + result.stderr
    assert result.stdout.splitlines()[0].startswith("status=refused")
    assert "no commit" in result.stderr
    assert "To resolve:" not in result.stdout + result.stderr


# --- CLI: text and JSON ----------------------------------------------------


def test_cli_land_refusal_prints_the_hint_and_json_carries_it(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo").resolve()
    env = make_env(tmp_path)
    store, log, config = queue(env, repo)
    set_gates(env, repo)
    git(repo, "branch", "develop")
    pin(env, repo, "develop")
    base_sha = git(repo, "rev-parse", BASE_BRANCH)
    hint = f"git -C {repo} checkout develop"

    text = cli(repo, env, "runs", "land", "--queue-id", QUEUE_ID)
    assert text.returncode == 1, text.stdout + text.stderr
    assert_cli_hint(text, hint=hint, base_sha=base_sha)

    as_json = cli(repo, env, "runs", "land", "--queue-id", QUEUE_ID, "--json")
    assert as_json.returncode == 1, as_json.stdout + as_json.stderr
    document = json.loads(as_json.stdout)
    assert document["status"] == "refused"
    assert document["hint"] == hint


def test_cli_land_success_has_no_hint_in_text_or_json(tmp_path: Path) -> None:
    landed_repo = make_repo(tmp_path / "landed").resolve()
    env = make_env(tmp_path)
    store, log, config = queue(env, landed_repo)
    set_gates(env, landed_repo)
    prepare_merged_task(env, landed_repo, store, log, config)

    text = cli(landed_repo, env, "runs", "land", "--queue-id", QUEUE_ID)
    assert text.returncode == 0, text.stdout + text.stderr
    assert text.stdout.splitlines()[0].startswith("status=landed")
    assert "To resolve:" not in text.stdout + text.stderr

    json_repo = make_repo(tmp_path / "landed-json").resolve()
    store, log, config = queue(env, json_repo)
    set_gates(env, json_repo)
    prepare_merged_task(env, json_repo, store, log, config)
    as_json = cli(json_repo, env, "runs", "land", "--queue-id", QUEUE_ID, "--json")
    assert as_json.returncode == 0, as_json.stdout + as_json.stderr
    assert json.loads(as_json.stdout)["status"] == "landed"
    assert "hint" not in json.loads(as_json.stdout)

    idempotent_repo = make_repo(tmp_path / "up-to-date").resolve()
    store, log, config = queue(env, idempotent_repo)
    set_gates(env, idempotent_repo)
    tip = prepare_merged_task(env, idempotent_repo, store, log, config)
    git(idempotent_repo, "merge", "--ff-only", tip)

    up_to_date = cli(idempotent_repo, env, "runs", "land", "--queue-id", QUEUE_ID, "--json")
    assert up_to_date.returncode == 0, up_to_date.stdout + up_to_date.stderr
    document = json.loads(up_to_date.stdout)
    assert document["status"] == "up_to_date"
    assert "hint" not in document


def test_cli_merge_unfinished_state_prints_the_hint(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo").resolve()
    env = make_env(tmp_path)
    store, log, config = queue(env, repo)
    set_gates(env, repo)
    worktree = Path(prepare_isolated_worktree(env, CLI_DISPATCH_ID, repo).path)
    delivery_sha = git(worktree, "rev-parse", "HEAD")
    write_state(env, repo, config, task_id=CLI_DISPATCH_ID, delivery_sha=delivery_sha)
    hint = (
        f"pitwall agents runs merge {CLI_DISPATCH_ID} --resume, or discard it with "
        f"pitwall agents runs merge {CLI_DISPATCH_ID} --abort and merge again"
    )

    text = cli(repo, env, "runs", "merge", CLI_DISPATCH_ID, "--queue-id", QUEUE_ID)
    assert text.returncode == 1, text.stdout + text.stderr
    assert text.stdout.splitlines()[0].startswith("status=refused tip=none")
    assert "To resolve:" in text.stderr
    assert f"  {hint}" in text.stderr

    as_json = cli(repo, env, "runs", "merge", CLI_DISPATCH_ID, "--queue-id", QUEUE_ID, "--json")
    assert as_json.returncode == 1, as_json.stdout + as_json.stderr
    document = json.loads(as_json.stdout)
    assert document["status"] == "refused"
    assert document["hint"] == hint


def test_cli_merge_success_has_no_hint_key(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo").resolve()
    env = make_env(tmp_path)
    store, log, config = queue(env, repo)
    set_gates(env, repo)
    worktree = Path(prepare_isolated_worktree(env, CLI_DISPATCH_ID, repo).path)
    (worktree / "change.txt").write_text("change\n", encoding="utf-8")
    delivered = cli(repo, env, "runs", "deliver", CLI_DISPATCH_ID)
    assert delivered.returncode == 0, delivered.stdout + delivered.stderr
    ensure_integration(env, repo, queue_id=QUEUE_ID, base_sha=git(repo, "rev-parse", BASE_BRANCH))

    merged = cli(repo, env, "runs", "merge", CLI_DISPATCH_ID, "--queue-id", QUEUE_ID, "--json")

    assert merged.returncode == 0, merged.stdout + merged.stderr
    document = json.loads(merged.stdout)
    assert document["status"] == "merged"
    assert "hint" not in document


if __name__ == "__main__":  # pragma: no cover
    pytest.main([__file__])
