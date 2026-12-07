"""Landing refuses a base that is behind its upstream (audit item C04).

Each test drives real Git repositories. The remote is a local bare repository on
disk, so nothing touches the network: the tracking ref is read as of the last
``git fetch``, exactly as ``queue push-check`` reads it.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from pitwall.agents.evidence import EvidenceStore, GateRunLog
from pitwall.agents.gate_config import GateConfig
from pitwall.agents.landing import LandOutcome, _remote_name, land, upstream_position
from pitwall.agents.push_check import push_verdict
from pitwall.agents.queue_store import queue_directory
from tests.agents.test_landing import (
    BASE_BRANCH,
    QUEUE_ID,
    commit_on_base,
    git,
    integration_path,
    make_config,
    make_env,
    make_repo,
    merged_tip,
    prepare_merged_task,
)


def make_remote(repo: Path, tmp_path: Path) -> Path:
    """Create a local bare remote, add it as origin, and push the base branch."""

    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", "-q", str(bare)], check=True)
    git(repo, "remote", "add", "origin", str(bare))
    git(repo, "push", "-q", "-u", "origin", BASE_BRANCH)
    return bare


def advance_remote(
    bare: Path,
    tmp_path: Path,
    *,
    filename: str = "remote.txt",
    text: str = "remote\n",
    clone_name: str = "remote-clone",
) -> str:
    """Push one new commit to *bare* from a throwaway clone; return its sha."""

    clone = tmp_path / clone_name
    subprocess.run(["git", "clone", "-q", "-b", BASE_BRANCH, str(bare), str(clone)], check=True)
    git(clone, "config", "user.email", "remote-tests@example.invalid")
    git(clone, "config", "user.name", "Remote Tests")
    (clone / filename).write_text(text, encoding="utf-8")
    git(clone, "add", filename)
    git(clone, "commit", "-q", "-m", f"remote adds {filename}")
    git(clone, "push", "-q", "origin", BASE_BRANCH)
    return git(clone, "rev-parse", "HEAD")


def prepare_queue(repo: Path, env: dict[str, str]) -> tuple[EvidenceStore, GateRunLog, GateConfig]:
    store = EvidenceStore(queue_directory(env, repo))
    log = GateRunLog(queue_directory(env, repo))
    config = make_config()
    return store, log, config


def land_now(
    env: dict[str, str],
    repo: Path,
    store: EvidenceStore,
    log: GateRunLog,
    config: GateConfig,
) -> LandOutcome:
    return land(
        env,
        repo,
        queue_id=QUEUE_ID,
        base_branch=BASE_BRANCH,
        config=config,
        store=store,
        log=log,
    )


def test_land_refuses_when_base_is_behind_fetched_upstream(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)
    bare = make_remote(repo, tmp_path)
    store, log, config = prepare_queue(repo, env)

    tip = prepare_merged_task(env, repo, store, log, config)
    base_before = git(repo, "rev-parse", BASE_BRANCH)
    advance_remote(bare, tmp_path)
    git(repo, "fetch", "-q", "origin")
    integration_before = merged_tip(env)
    checkout_before = git(repo, "rev-parse", "--abbrev-ref", "HEAD")

    outcome = land_now(env, repo, store, log, config)

    assert outcome.status == "refused"
    assert "1 commit(s) behind" in outcome.detail
    assert "pull first" in outcome.detail
    assert "origin/main" in outcome.detail
    assert outcome.base_sha == base_before
    assert git(repo, "rev-parse", BASE_BRANCH) == base_before
    assert merged_tip(env) == integration_before == tip
    assert git(repo, "rev-parse", "--abbrev-ref", "HEAD") == checkout_before == BASE_BRANCH
    assert git(repo, "status", "--porcelain") == ""
    assert integration_path(env).exists()


def test_land_proceeds_when_base_is_only_ahead_of_tracking_ref(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)
    make_remote(repo, tmp_path)
    store, log, config = prepare_queue(repo, env)

    prepare_merged_task(env, repo, store, log, config)
    commit_on_base(repo, "local.txt", "local\n", "local commit the remote has not seen")

    outcome = land_now(env, repo, store, log, config)

    assert outcome.status == "landed", outcome
    assert not integration_path(env).exists()


def test_land_proceeds_with_no_remote_configured(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)
    store, log, config = prepare_queue(repo, env)

    prepare_merged_task(env, repo, store, log, config)

    outcome = land_now(env, repo, store, log, config)

    assert outcome.status == "landed", outcome


def test_land_refuses_when_base_has_diverged_from_upstream(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)
    bare = make_remote(repo, tmp_path)
    store, log, config = prepare_queue(repo, env)

    tip = prepare_merged_task(env, repo, store, log, config)
    commit_on_base(repo, "local.txt", "local\n", "local commit")
    base_before = git(repo, "rev-parse", BASE_BRANCH)
    advance_remote(bare, tmp_path)
    git(repo, "fetch", "-q", "origin")

    outcome = land_now(env, repo, store, log, config)

    assert outcome.status == "refused"
    assert "diverged" in outcome.detail
    assert "1 ahead" in outcome.detail
    assert "1 behind" in outcome.detail
    assert git(repo, "rev-parse", BASE_BRANCH) == base_before
    assert merged_tip(env) == tip


def test_upstream_position_none_without_a_tracking_ref(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)

    assert upstream_position(env, repo, BASE_BRANCH) is None

    # A configured remote that was never fetched has no tracking ref either.
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", "-q", str(bare)], check=True)
    git(repo, "remote", "add", "origin", str(bare))

    assert upstream_position(env, repo, BASE_BRANCH) is None


def test_upstream_position_equal_refs(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)
    make_remote(repo, tmp_path)

    assert upstream_position(env, repo, BASE_BRANCH) == ("origin/main", 0, 0)


def test_upstream_position_honours_configured_remote(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)
    make_remote(repo, tmp_path)
    other = tmp_path / "other.git"
    subprocess.run(["git", "init", "--bare", "-q", str(other)], check=True)
    git(repo, "remote", "add", "upstream", str(other))
    git(repo, "push", "-q", "-u", "upstream", BASE_BRANCH)
    git(repo, "config", "branch.main.remote", "upstream")

    assert upstream_position(env, repo, BASE_BRANCH) == ("upstream/main", 0, 0)


def test_land_ignores_upstream_when_configured_remote_is_dot(tmp_path: Path) -> None:
    """A local upstream (``.``) has no remote ref to compare with.

    The fetch leaves ``origin/main`` ahead of the base, so a fallback to
    ``origin`` would trip the behind-upstream refusal; landing must proceed.
    """

    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)
    bare = make_remote(repo, tmp_path)
    store, log, config = prepare_queue(repo, env)

    tip = prepare_merged_task(env, repo, store, log, config)
    advance_remote(bare, tmp_path)
    git(repo, "fetch", "-q", "origin")
    git(repo, "config", "branch.main.remote", ".")
    # The base is behind its origin tracking ref, so treating "." as "origin"
    # would refuse here.
    assert (
        git(repo, "rev-list", "--left-right", "--count", f"{BASE_BRANCH}...origin/main") == "0\t1"
    )

    assert upstream_position(env, repo, BASE_BRANCH) is None
    # "." means the upstream is this repository itself, so there is no remote;
    # without that branch the tracking ref would be built from ".".
    assert _remote_name(env, repo, BASE_BRANCH) is None

    outcome = land_now(env, repo, store, log, config)

    assert outcome.status == "landed", outcome
    assert git(repo, "rev-parse", BASE_BRANCH) == tip


def test_land_refuses_against_configured_remote_not_origin(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)
    make_remote(repo, tmp_path)
    upstream = tmp_path / "upstream.git"
    subprocess.run(["git", "init", "--bare", "-q", str(upstream)], check=True)
    git(repo, "remote", "add", "upstream", str(upstream))
    git(repo, "push", "-q", "-u", "upstream", BASE_BRANCH)
    store, log, config = prepare_queue(repo, env)

    prepare_merged_task(env, repo, store, log, config)
    advance_remote(upstream, tmp_path, clone_name="upstream-clone")
    git(repo, "fetch", "-q", "upstream")
    base_before = git(repo, "rev-parse", BASE_BRANCH)
    assert git(repo, "config", "--get", "branch.main.remote") == "upstream"
    # Only the configured remote moved; origin is still level with the base.
    assert git(repo, "rev-parse", "origin/main") == base_before

    assert upstream_position(env, repo, BASE_BRANCH) == ("upstream/main", 0, 1)

    outcome = land_now(env, repo, store, log, config)

    assert outcome.status == "refused"
    assert "upstream/main" in outcome.detail
    assert "1 commit(s) behind" in outcome.detail
    assert git(repo, "rev-parse", BASE_BRANCH) == base_before


def test_land_proceeds_when_only_origin_is_behind(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)
    origin = make_remote(repo, tmp_path)
    upstream = tmp_path / "upstream.git"
    subprocess.run(["git", "init", "--bare", "-q", str(upstream)], check=True)
    git(repo, "remote", "add", "upstream", str(upstream))
    git(repo, "push", "-q", "-u", "upstream", BASE_BRANCH)
    store, log, config = prepare_queue(repo, env)

    tip = prepare_merged_task(env, repo, store, log, config)
    # The unconfigured remote moves on: a hardcoded origin would refuse here.
    advance_remote(origin, tmp_path)
    git(repo, "fetch", "-q", "origin")
    base_before = git(repo, "rev-parse", BASE_BRANCH)
    assert git(repo, "rev-parse", "upstream/main") == base_before

    assert upstream_position(env, repo, BASE_BRANCH) == ("upstream/main", 0, 0)

    outcome = land_now(env, repo, store, log, config)

    assert outcome.status == "landed", outcome
    assert git(repo, "rev-parse", BASE_BRANCH) == tip


def test_push_check_blocked_and_land_refuses_when_base_is_behind(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)
    bare = make_remote(repo, tmp_path)
    store, log, config = prepare_queue(repo, env)

    prepare_merged_task(env, repo, store, log, config)
    # One local commit the remote lacks and one remote commit the base lacks:
    # push-check sees unpushed work against a remote that moved on.
    commit_on_base(repo, "local.txt", "local\n", "local commit")
    advance_remote(bare, tmp_path)
    git(repo, "fetch", "-q", "origin")

    verdict = push_verdict(env, repo, base_branch=BASE_BRANCH)
    outcome = land_now(env, repo, store, log, config)

    assert verdict["verdict"] == "BLOCKED", verdict
    assert outcome.status == "refused"
    assert "behind" in outcome.detail
