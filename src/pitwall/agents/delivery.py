"""Delivery commits for isolated dispatch worktrees.

The runtime, never the executor, turns what a worktree holds after a dispatch
exits into a commit. The commit keeps the executor's own commits intact and
adds one delivery commit when tracked, untracked, renamed or deleted files are
still uncommitted. ``git add -A`` is used so ``.gitignore`` keeps ignored files
out of the delivery.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from .workspace import (
    GitCommandError,
    WorkspaceError,
    _run_git,
    _worktree_path_for_branch,
    load_worktree_metadata,
)

DELIVERY_AUTHOR_NAME = "pitwall-queue"
DELIVERY_AUTHOR_EMAIL = "queue@pitwall.invalid"


@dataclass(frozen=True, slots=True)
class Delivery:
    dispatch_id: str
    sha: str | None
    branch: str
    changed_paths: tuple[str, ...]


def _delivery_env(env: Mapping[str, str]) -> dict[str, str]:
    """Return the environment for the delivery commit with a fixed identity."""
    commit_env = dict(env)
    commit_env.update(
        {
            "GIT_AUTHOR_NAME": DELIVERY_AUTHOR_NAME,
            "GIT_AUTHOR_EMAIL": DELIVERY_AUTHOR_EMAIL,
            "GIT_COMMITTER_NAME": DELIVERY_AUTHOR_NAME,
            "GIT_COMMITTER_EMAIL": DELIVERY_AUTHOR_EMAIL,
        }
    )
    return commit_env


def _changed_paths(worktree: Path, base_sha: str, head_sha: str) -> tuple[str, ...]:
    raw = _run_git(
        ["diff", "--name-only", "--no-renames", "-z", base_sha, head_sha], cwd=worktree
    ).stdout
    return tuple(
        path.decode("utf-8", errors="surrogateescape") for path in raw.split(b"\0") if path
    )


def deliver(env: Mapping[str, str], dispatch_id: str) -> Delivery:
    """Commit the worktree's remaining changes on the dispatch's owned branch.

    Returns ``sha=None`` when the worktree holds no changes relative to its
    recorded base, so callers can record "nothing delivered" without running
    gates. A second call after a successful delivery is idempotent: the tree is
    clean, no commit is added and the same ``HEAD`` sha is returned.
    """
    metadata = load_worktree_metadata(env, dispatch_id)
    worktree = Path(metadata.path)
    if not worktree.exists():
        raise WorkspaceError(f"isolated worktree {worktree} no longer exists")

    if (
        _worktree_path_for_branch(Path(metadata.repositoryCommonDir), metadata.branch)
        != worktree.resolve()
    ):
        raise WorkspaceError("delivery worktree is no longer on the owned branch")
    _run_git(["add", "-A"], cwd=worktree)

    staged = _run_git(["diff", "--cached", "--quiet"], cwd=worktree, check=False)
    if staged.returncode not in (0, 1):
        stderr = staged.stderr.decode("utf-8", errors="replace").strip()
        raise GitCommandError(f"git diff --cached --quiet failed: {stderr}")
    if staged.returncode == 1:
        _run_git(
            ["commit", "--no-verify", "-m", f"pitwall: deliver {dispatch_id}"],
            cwd=worktree,
            env=_delivery_env(env),
        )

    head_sha = _run_git(["rev-parse", "HEAD"], cwd=worktree).stdout.decode("utf-8").strip()
    if head_sha == metadata.baseSha:
        return Delivery(
            dispatch_id=dispatch_id,
            sha=None,
            branch=metadata.branch,
            changed_paths=(),
        )
    return Delivery(
        dispatch_id=dispatch_id,
        sha=head_sha,
        branch=metadata.branch,
        changed_paths=_changed_paths(worktree, metadata.baseSha, head_sha),
    )


__all__ = ["DELIVERY_AUTHOR_EMAIL", "DELIVERY_AUTHOR_NAME", "Delivery", "deliver"]
