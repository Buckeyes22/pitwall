"""Serial merge of delivered task branches into a runtime-owned integration branch.

Only the runtime merges, one task at a time per queue, while holding a merge
lock. A merge decision reads the evidence store: the delivery commit must carry
a green ``quick`` entry bound to the current ``setup_hash``, and the task is
marked merged only when the integration tip contains that delivery commit.

Every step (``lock``, ``precheck``, ``merge``, ``gates``, ``verify``) is written
to ``merge-state-<task_id>.json`` before and after it runs, so a crash can be
resumed without creating a second merge commit or merging different work.
"""

from __future__ import annotations

import fcntl
import json
import os
import posixpath
import re
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from .delivery import DELIVERY_AUTHOR_EMAIL, DELIVERY_AUTHOR_NAME
from .evidence import EvidenceStore, GateRunLog
from .gate_config import GateConfig
from .gates import NoGatesConfigured, run_gates
from .landing import BaseHealth, BaseHealthError
from .queue_store import queue_directory
from .run_store import atomic_write_json, ensure_private_directory, state_root, utc_now
from .workspace import RepositoryLock, _run_git

__all__ = [
    "AbortOutcome",
    "IntegrationWorktree",
    "MergeOutcome",
    "MergeStateError",
    "abort_merge",
    "ensure_integration",
    "integration_branch_name",
    "merge_lock",
    "merge_task",
]

_STATE_SCHEMA_VERSION = 1
_STEPS = ("lock", "precheck", "merge", "gates", "verify")
_TERMINAL_STATUSES = frozenset({"merged", "conflict", "red", "base_red", "refused"})
_OUTCOME_STATUSES = frozenset({"merged", "conflict", "red", "base_red", "refused"})
_ABORT_STATUSES = frozenset({"removed", "none", "refused"})
_SAFE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_COMMIT_SHA = re.compile(r"[0-9a-f]{7,64}")
_FILE_MODE = 0o600
_DETAIL_CHARS = 1000
_STDERR_CHARS = 200
_IN_PROGRESS_MARKERS = ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "REBASE_HEAD")
# Files in the worktree's own git directory that mark a busy checkout. The
# sequencer covers a multi-commit cherry-pick or revert; BISECT_LOG covers a
# bisect. ``git rev-parse --git-path`` resolves the right directory for a
# linked worktree, which keeps its state in a separate git dir.
_GIT_DIRECTORY_MARKERS = ("rebase-merge", "rebase-apply", "sequencer", "BISECT_LOG")
_OPERATION_DESCRIPTIONS = {
    "MERGE_HEAD": "a git merge is in progress",
    "CHERRY_PICK_HEAD": "a git cherry-pick is in progress",
    "REVERT_HEAD": "a git revert is in progress",
    "REBASE_HEAD": "a git rebase is in progress",
    "rebase-merge": "a git rebase is in progress",
    "rebase-apply": "a git rebase or am is in progress",
    "sequencer": "a multi-commit cherry-pick or revert is in progress (sequencer)",
    "BISECT_LOG": "a bisect is in progress",
}
# The command that abandons the operation each marker names. The sequencer is
# shared by a multi-commit cherry-pick and a multi-commit revert; either abort
# command resets it, and cherry-pick is the conventional one.
_ABORT_COMMANDS = {
    "MERGE_HEAD": "merge --abort",
    "CHERRY_PICK_HEAD": "cherry-pick --abort",
    "REVERT_HEAD": "revert --abort",
    "REBASE_HEAD": "rebase --abort",
    "rebase-merge": "rebase --abort",
    "rebase-apply": "rebase --abort",
    "sequencer": "cherry-pick --abort",
    "BISECT_LOG": "bisect reset",
}
_DEFAULT_REGISTRY_PATH = ".pitwall/guards.json"


class MergeStateError(RuntimeError):
    """The merge state file on disk is not a document this module writes."""


@dataclass(frozen=True, slots=True)
class IntegrationWorktree:
    """The runtime-owned worktree that carries one queue's integration branch."""

    path: Path
    branch: str
    base_sha: str


@dataclass(frozen=True, slots=True)
class MergeOutcome:
    """The result of one merge attempt."""

    status: str
    merged_sha: str | None
    tip_sha: str | None
    detail: str
    hint: str | None = None

    def __post_init__(self) -> None:
        if self.status not in _OUTCOME_STATUSES:
            raise ValueError(f"unknown merge status: {self.status!r}")


@dataclass(frozen=True, slots=True)
class AbortOutcome:
    """The result of discarding a merge state file."""

    status: str
    detail: str

    def __post_init__(self) -> None:
        if self.status not in _ABORT_STATUSES:
            raise ValueError(f"unknown abort status: {self.status!r}")


def integration_branch_name(queue_id: str) -> str:
    """The integration branch for a queue or workflow run."""

    _validate_identifier(queue_id, "queue id")
    return f"pitwall-queue/{queue_id}"


def _validate_identifier(value: str, field: str) -> None:
    if not isinstance(value, str) or _SAFE_ID.fullmatch(value) is None:
        raise ValueError(f"{field} must match {_SAFE_ID.pattern}: {value!r}")


def _decode(data: bytes) -> str:
    return data.decode("utf-8", errors="replace")


def _rev(cwd: Path, ref: str) -> str | None:
    result = _run_git(["rev-parse", "--verify", "--quiet", ref], cwd=cwd, check=False)
    if result.returncode != 0:
        return None
    sha = _decode(result.stdout).strip()
    return sha or None


def _common_dir(repo: Path) -> Path:
    result = _run_git(["rev-parse", "--git-common-dir"], cwd=repo)
    value = _decode(result.stdout).strip()
    if not value:
        raise MergeStateError(f"git did not report a common directory for {repo}")
    common = Path(value)
    return (repo / common).resolve() if not common.is_absolute() else common.resolve()


def _branch_exists(common_dir: Path, branch: str) -> bool:
    result = _run_git(
        ["show-ref", "--verify", "--quiet", f"refs/heads/{branch}"],
        cwd=common_dir,
        check=False,
    )
    return result.returncode == 0


def _worktree_for_branch(common_dir: Path, branch: str) -> Path | None:
    result = _run_git(["worktree", "list", "--porcelain"], cwd=common_dir)
    expected = f"refs/heads/{branch}"
    for chunk in _decode(result.stdout).split("\n\n"):
        if not chunk.strip():
            continue
        entry: dict[str, str] = {}
        for line in chunk.splitlines():
            key, _, value = line.partition(" ")
            entry[key] = value
        if entry.get("branch") == expected and entry.get("worktree"):
            return Path(entry["worktree"]).resolve()
    return None


def _contains_commit(worktree: Path, ancestor: str, descendant: str) -> bool:
    result = _run_git(
        ["merge-base", "--is-ancestor", ancestor, descendant],
        cwd=worktree,
        check=False,
    )
    return result.returncode == 0


def _verify_contains_delivery(worktree: Path, delivery_sha: str) -> bool:
    """Whether the integration tip contains the delivery commit."""

    return _contains_commit(worktree, delivery_sha, "HEAD")


def _git_path(worktree: Path, name: str) -> Path | None:
    """Resolve a path inside the worktree's own git directory."""

    result = _run_git(["rev-parse", "--git-path", name], cwd=worktree, check=False)
    if result.returncode != 0:
        return None
    value = _decode(result.stdout).strip()
    if not value:
        return None
    location = Path(value)
    return location if location.is_absolute() else (worktree / location).resolve()


def _merge_in_progress(worktree: Path) -> str | None:
    for marker in _IN_PROGRESS_MARKERS:
        if _rev(worktree, marker) is not None:
            return marker
    for name in _GIT_DIRECTORY_MARKERS:
        resolved = _git_path(worktree, name)
        if resolved is not None and resolved.exists():
            return name
    return None


def _in_progress_detail(worktree: Path, marker: str) -> str:
    """A refusal detail that names the operation in progress."""

    description = _OPERATION_DESCRIPTIONS.get(marker, "a git operation is in progress")
    detail = f"{description} in {worktree}"
    if marker not in description:
        detail += f" ({marker})"
    return detail


def _in_progress_hint(worktree: Path, marker: str) -> str:
    """The command that abandons the operation ``_in_progress_detail`` names."""

    command = _ABORT_COMMANDS.get(marker, "merge --abort")
    return f"git -C {worktree} {command}"


def _tree_is_clean(worktree: Path) -> bool:
    result = _run_git(
        ["status", "--porcelain", "--untracked-files=no"],
        cwd=worktree,
        check=False,
    )
    return result.returncode == 0 and not _decode(result.stdout).strip()


def _commit_env(env: Mapping[str, str]) -> dict[str, str]:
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


def _read_integration_metadata(path: Path) -> dict[str, Any] | None:
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return None
    try:
        document = json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise MergeStateError(f"corrupt integration metadata {path}: {exc}") from exc
    if not isinstance(document, dict) or document.get("schemaVersion") != _STATE_SCHEMA_VERSION:
        raise MergeStateError(f"corrupt integration metadata {path}")
    return document


def ensure_integration(
    env: Mapping[str, str],
    repo: Path,
    *,
    queue_id: str,
    base_sha: str,
) -> IntegrationWorktree:
    """Create (or return) the integration branch and its runtime-owned worktree.

    The worktree lives under ``state_root/integration/<queue_id>``; the source
    checkout is never touched. A second call with the same queue id returns the
    existing worktree.
    """

    _validate_identifier(queue_id, "queue id")
    repo = Path(repo).resolve()
    common_dir = _common_dir(repo)
    base = _rev(repo, f"{base_sha}^{{commit}}")
    if base is None:
        raise MergeStateError(f"base sha {base_sha!r} is not a commit in {repo}")
    with RepositoryLock(env, common_dir):
        return _ensure_integration_locked(env, repo, common_dir, queue_id, base)


def _ensure_integration_locked(
    env: Mapping[str, str],
    repo: Path,
    common_dir: Path,
    queue_id: str,
    base_sha: str,
) -> IntegrationWorktree:
    branch = integration_branch_name(queue_id)
    path = (state_root(env) / "integration" / queue_id).resolve()
    metadata_path = queue_directory(env, repo) / f"integration-{queue_id}.json"
    metadata = _read_integration_metadata(metadata_path)

    if _branch_exists(common_dir, branch):
        recorded_base = str(metadata.get("baseSha")) if metadata else base_sha
        registered = _worktree_for_branch(common_dir, branch)
        if registered is not None:
            if registered != path:
                raise MergeStateError(
                    f"integration branch {branch!r} is checked out at {registered}, not {path}"
                )
            return IntegrationWorktree(path=path, branch=branch, base_sha=recorded_base)
        if path.exists():
            raise MergeStateError(
                f"integration path {path} exists but is not the worktree for {branch!r}"
            )
        ensure_private_directory(path.parent)
        _run_git(["worktree", "add", str(path), branch], cwd=common_dir)
    else:
        # A new branch must start from the caller's base; stale metadata from a
        # landed or discarded integration must not pin an old commit.
        recorded_base = base_sha
        if path.exists():
            raise MergeStateError(f"integration path {path} already exists")
        ensure_private_directory(path.parent)
        _run_git(["worktree", "add", "-b", branch, str(path), base_sha], cwd=common_dir)

    atomic_write_json(
        metadata_path,
        {
            "schemaVersion": _STATE_SCHEMA_VERSION,
            "queueId": queue_id,
            "branch": branch,
            "baseSha": recorded_base,
            "path": str(path),
            "createdAt": (metadata or {}).get("createdAt") or utc_now(),
        },
    )
    return IntegrationWorktree(path=path, branch=branch, base_sha=recorded_base)


@contextmanager
def merge_lock(directory: Path) -> Iterator[None]:
    ensure_private_directory(directory)
    descriptor = os.open(directory / "merge.lock", os.O_RDWR | os.O_CREAT, _FILE_MODE)
    try:
        os.fchmod(descriptor, _FILE_MODE)
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
        finally:
            os.close(descriptor)


def _new_state(
    *,
    queue_id: str,
    task_id: str,
    branch: str,
    delivery_sha: str,
    dispatch_id: str,
    setup_hash: str,
) -> dict[str, Any]:
    now = utc_now()
    return {
        "schemaVersion": _STATE_SCHEMA_VERSION,
        "queueId": queue_id,
        "taskId": task_id,
        "branch": branch,
        "deliverySha": delivery_sha,
        "dispatchId": dispatch_id,
        "setupHash": setup_hash,
        "baseSha": None,
        "steps": {},
        "status": "in_progress",
        "detail": "merge started",
        "mergeTip": None,
        "mergedSha": None,
        "preMergeTip": None,
        "tipSha": None,
        "gateGreen": None,
        "gateRound": 0,
        "createdAt": now,
        "updatedAt": now,
    }


def _read_state(path: Path) -> dict[str, Any] | None:
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return None
    try:
        document = json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise MergeStateError(f"corrupt merge state {path}: {exc}") from exc
    if not isinstance(document, dict):
        raise MergeStateError(f"corrupt merge state {path}: not an object")
    if document.get("schemaVersion") != _STATE_SCHEMA_VERSION:
        raise MergeStateError(f"corrupt merge state {path}: unknown schema version")
    steps = document.get("steps")
    if not isinstance(steps, dict) or not all(
        name in _STEPS and value in ("started", "done") for name, value in steps.items()
    ):
        raise MergeStateError(f"corrupt merge state {path}: bad steps")
    return document


def _write_state(path: Path, state: dict[str, Any]) -> None:
    state["updatedAt"] = utc_now()
    atomic_write_json(path, state)


def _step_done(state: Mapping[str, Any], step: str) -> bool:
    steps = state.get("steps")
    return isinstance(steps, dict) and steps.get(step) == "done"


def _begin_step(path: Path, state: dict[str, Any], step: str) -> None:
    steps = state.setdefault("steps", {})
    steps[step] = "started"
    _write_state(path, state)


def _finish_step(path: Path, state: dict[str, Any], step: str, **fields: Any) -> None:
    state.update(fields)
    steps = state.setdefault("steps", {})
    steps[step] = "done"
    _write_state(path, state)


def _refuse(
    path: Path,
    state: dict[str, Any],
    step: str,
    detail: str,
    *,
    tip_sha: str | None = None,
    hint: str | None = None,
) -> MergeOutcome:
    fields: dict[str, Any] = {
        "status": "refused",
        "detail": detail,
        "mergedSha": None,
        "tipSha": tip_sha if tip_sha is not None else state.get("tipSha"),
    }
    _finish_step(path, state, step, **fields)
    return MergeOutcome("refused", None, fields["tipSha"], detail, hint)


def _state_mismatch(
    state: Mapping[str, Any],
    *,
    queue_id: str,
    task_id: str,
    branch: str,
    delivery_sha: str,
    setup_hash: str,
    dispatch_id: str,
) -> str | None:
    for field, expected in (
        ("queueId", queue_id),
        ("dispatchId", dispatch_id),
        ("taskId", task_id),
        ("branch", branch),
        ("deliverySha", delivery_sha),
        ("setupHash", setup_hash),
    ):
        actual = state.get(field)
        if actual != expected:
            return f"merge state {field} is {actual!r}, not {expected!r}"
    return None


def _tail(result: Any) -> str:
    text = (_decode(result.stdout) + _decode(result.stderr)).strip()
    return text[-_DETAIL_CHARS:]


def _unmerged_paths(worktree: Path) -> list[str]:
    """The conflicted paths git left in the index, if any."""

    result = _run_git(["diff", "--name-only", "--diff-filter=U"], cwd=worktree, check=False)
    if result.returncode != 0:
        return []
    return [line for line in _decode(result.stdout).splitlines() if line]


def _commit_failure_detail(result: Any) -> str:
    """The refusal detail for a merge whose commit could not be created."""

    lines = _decode(result.stderr).strip().splitlines()
    if not lines:
        lines = _decode(result.stdout).strip().splitlines()
    first = lines[0].strip() if lines else ""
    if not first:
        return "the merge commit could not be created"
    return f"the merge commit could not be created: {first[:_STDERR_CHARS]}"


def _run_merge(
    env: Mapping[str, str],
    worktree: Path,
    *,
    task_id: str,
    delivery_sha: str,
) -> tuple[str, str | None, str]:
    """Run the ``--no-ff`` merge; return ``(outcome, tip, detail)``.

    ``outcome`` is ``merged``, ``conflict``, ``refused`` or ``error``. A merge
    that fails without conflicted paths (a maintainer's commit hook, broken
    signing) is ``refused``: the merge commit could not be created, so retrying
    may succeed once the environment is fixed. It is not a content conflict.
    """

    before = _rev(worktree, "HEAD")
    if before is None:
        return "error", None, f"cannot read HEAD in {worktree}"
    if before != delivery_sha and _contains_commit(worktree, delivery_sha, before):
        return "merged", before, "delivery already contained in the integration tip"
    if not _tree_is_clean(worktree):
        return "error", before, "integration worktree is dirty"

    common_dir = _common_dir(worktree)
    message = f"pitwall: merge {task_id} ({delivery_sha})"
    with RepositoryLock(env, common_dir):
        result = _run_git(
            ["merge", "--no-ff", "--no-verify", "--no-edit", "-m", message, "--", delivery_sha],
            cwd=worktree,
            env=_commit_env(env),
            check=False,
        )
        tip = _rev(worktree, "HEAD")
        unmerged = _unmerged_paths(worktree)

    if result.returncode == 0:
        if tip is None:
            return "error", before, "git merge reported success without a HEAD"
        return "merged", tip, _tail(result)

    if unmerged:
        detail = _tail(result)
        if _merge_in_progress(worktree) is not None:
            _run_git(["merge", "--abort"], cwd=worktree, check=False)
        after = _rev(worktree, "HEAD")
        if after != before:
            return "error", after, f"merge failed and the tip moved: {detail}"
        return "conflict", before, detail or "merge conflicted"

    detail = _commit_failure_detail(result)
    if _merge_in_progress(worktree) is not None:
        _run_git(["merge", "--abort"], cwd=worktree, check=False)
    after = _rev(worktree, "HEAD")
    if after != before:
        return "error", after, f"merge failed and the tip moved: {detail}"
    return "refused", before, detail


def merge_task(
    env: Mapping[str, str],
    repo: Path,
    *,
    queue_id: str,
    task_id: str,
    branch: str,
    delivery_sha: str,
    config: GateConfig,
    store: EvidenceStore,
    log: GateRunLog,
    dispatch_id: str,
    resume: bool = False,
) -> MergeOutcome:
    """Merge one delivered task into the queue's integration branch.

    The delivery commit must carry a green ``quick`` evidence entry bound to
    ``config.setup_hash()``. An empty gate configuration is refused. Every step
    is recorded in ``merge-state-<task_id>.json`` under the queue state.
    """

    _validate_identifier(queue_id, "queue id")
    _validate_identifier(task_id, "task id")
    if not isinstance(branch, str) or not branch:
        raise ValueError("branch must be a non-empty string")
    if not isinstance(delivery_sha, str) or _COMMIT_SHA.fullmatch(delivery_sha) is None:
        raise ValueError(f"delivery sha must be 7 to 64 lowercase hex characters: {delivery_sha!r}")
    if not isinstance(dispatch_id, str) or not dispatch_id:
        raise ValueError("dispatch id must be a non-empty string")
    if not isinstance(config, GateConfig):
        raise TypeError("config must be a GateConfig")
    if not isinstance(store, EvidenceStore):
        raise TypeError("store must be an EvidenceStore")
    if not isinstance(log, GateRunLog):
        raise TypeError("log must be a GateRunLog")

    repo = Path(repo).resolve()
    state_directory = queue_directory(env, repo)
    state_path = state_directory / f"merge-state-{task_id}.json"
    setup_hash = config.setup_hash()

    with merge_lock(state_directory):
        if not resume:
            health = BaseHealth(state_directory)
            if health.is_red():
                try:
                    record = health.read()
                except BaseHealthError:
                    record = {}
                if task_id != record.get("fixTask"):
                    red_sha = record.get("sha")
                    fix_task = record.get("fixTask")
                    detail = f"base health is red on {red_sha}"
                    if fix_task:
                        detail += f"; fix task {fix_task} must merge first"
                    else:
                        detail += "; a repairing task or the maintainer must clear it"
                    return MergeOutcome("base_red", None, None, detail)
        all_state = _read_state(state_path)
        if resume:
            if all_state is None:
                return MergeOutcome(
                    "refused", None, None, f"no merge state at {state_path} to resume"
                )
            mismatch = _state_mismatch(
                all_state,
                queue_id=queue_id,
                dispatch_id=dispatch_id,
                task_id=task_id,
                branch=branch,
                delivery_sha=delivery_sha,
                setup_hash=setup_hash,
            )
            if mismatch is not None:
                return MergeOutcome(
                    "refused",
                    None,
                    all_state.get("tipSha"),
                    f"stale merge state at {state_path}: {mismatch}",
                    f"pitwall agents runs merge {task_id} --abort to discard it, then merge again",
                )
            if all_state.get("status") in {"merged", "in_progress"}:
                proof = store.latest(delivery_sha, "quick")
                if (
                    proof is None
                    or not proof.approves(config, task_id, dispatch_id)
                    or _rev(repo, branch) != delivery_sha
                ):
                    return MergeOutcome(
                        "refused", None, None, "stale delivery proof or task branch"
                    )
            if all_state.get("status") == "merged":
                tip = all_state.get("mergedSha")
                evidence = store.latest(tip, "quick") if tip else None
                _, active = _existing_integration(env, repo, queue_id)
                if (
                    not isinstance(tip, str)
                    or not evidence
                    or not evidence.approves(config, task_id, dispatch_id)
                    or not active
                    or _rev(active.path, "HEAD") != tip
                    or not _tree_is_clean(active.path)
                    or not _contains_commit(repo, delivery_sha, tip)
                ):
                    return MergeOutcome(
                        "refused", None, tip, "stale merge-tip proof or integration worktree"
                    )
            if all_state.get("status") in _TERMINAL_STATUSES:
                return MergeOutcome(
                    str(all_state["status"]),
                    all_state.get("mergedSha"),
                    all_state.get("tipSha"),
                    str(all_state.get("detail") or "merge already finished"),
                )
            state = all_state
        else:
            if all_state is not None and all_state.get("status") == "in_progress":
                return MergeOutcome(
                    "refused",
                    None,
                    all_state.get("tipSha"),
                    f"an unfinished merge state exists at {state_path}; retry with --resume",
                    f"pitwall agents runs merge {task_id} --resume, or discard it with "
                    f"pitwall agents runs merge {task_id} --abort and merge again",
                )
            state = _new_state(
                queue_id=queue_id,
                task_id=task_id,
                branch=branch,
                delivery_sha=delivery_sha,
                dispatch_id=dispatch_id,
                setup_hash=setup_hash,
            )

        return _merge_task_locked(
            env,
            repo,
            state_path=state_path,
            state_directory=state_directory,
            state=state,
            queue_id=queue_id,
            task_id=task_id,
            branch=branch,
            delivery_sha=delivery_sha,
            config=config,
            store=store,
            log=log,
            dispatch_id=dispatch_id,
        )


def abort_merge(
    env: Mapping[str, str],
    repo_root: Path,
    *,
    queue_id: str,
    task_id: str,
) -> AbortOutcome:
    """Discard the merge state for one task without disturbing live work.

    The state is removed only while the integration worktree has no git
    operation in progress and its tip still matches the tip recorded in the
    state. A state that cannot be validated (busy worktree, moved tip, corrupt
    document) is refused and left in place, so the operator can inspect it.
    """

    _validate_identifier(queue_id, "queue id")
    _validate_identifier(task_id, "task id")
    repo = Path(repo_root).resolve()
    state_directory = queue_directory(env, repo)
    state_path = state_directory / f"merge-state-{task_id}.json"

    with merge_lock(state_directory):
        try:
            state = _read_state(state_path)
        except MergeStateError as exc:
            return AbortOutcome("refused", str(exc))
        if state is None:
            return AbortOutcome("none", f"no merge state at {state_path}")

        branch = integration_branch_name(queue_id)
        worktree = _worktree_for_branch(_common_dir(repo), branch)
        if worktree is not None:
            marker = _merge_in_progress(worktree)
            if marker is not None:
                return AbortOutcome("refused", _in_progress_detail(worktree, marker))

        recorded_tip = state.get("tipSha")
        if isinstance(recorded_tip, str):
            if worktree is None:
                return AbortOutcome(
                    "refused",
                    f"integration branch {branch!r} has no worktree; cannot match the "
                    f"recorded tip {recorded_tip}",
                )
            current_tip = _rev(worktree, "HEAD")
            if current_tip != recorded_tip:
                return AbortOutcome(
                    "refused",
                    f"the integration tip is {current_tip or 'not available'}, not the "
                    f"recorded {recorded_tip}; the state no longer describes this branch",
                )

        try:
            state_path.unlink()
        except FileNotFoundError:
            return AbortOutcome("none", f"no merge state at {state_path}")
        return AbortOutcome("removed", f"removed merge state {state_path}")


def _existing_integration(
    env: Mapping[str, str],
    repo: Path,
    queue_id: str,
) -> tuple[str, IntegrationWorktree | None]:
    """Return the already-created integration for a queue, never creating one.

    The run pins its base commit at start and creates the integration branch
    with :func:`ensure_integration`; the merge must not invent a base from
    whatever the maintainer's checkout happens to point at.
    """

    branch = integration_branch_name(queue_id)
    common_dir = _common_dir(repo)
    if not _branch_exists(common_dir, branch):
        return (
            f"integration branch {branch!r} does not exist; create it with "
            "ensure_integration and the pinned base commit before merging",
            None,
        )
    registered = _worktree_for_branch(common_dir, branch)
    if registered is None:
        return (
            f"integration branch {branch!r} has no worktree; create it with "
            "ensure_integration and the pinned base commit before merging",
            None,
        )
    path = (state_root(env) / "integration" / queue_id).resolve()
    if registered != path:
        return (
            f"integration branch {branch!r} is checked out at {registered}, not {path}",
            None,
        )
    metadata_path = queue_directory(env, repo) / f"integration-{queue_id}.json"
    metadata = _read_integration_metadata(metadata_path)
    recorded_base = metadata.get("baseSha") if metadata else None
    if not isinstance(recorded_base, str) or not recorded_base:
        return (
            f"integration branch {branch!r} has no recorded base commit; create it with "
            "ensure_integration and the pinned base commit",
            None,
        )
    return "", IntegrationWorktree(path=path, branch=branch, base_sha=recorded_base)


def _registry_path(store: EvidenceStore) -> str:
    """The guard registry path from ``config.json``, or the default.

    The path is read without importing ``queue_store``: an unreadable or
    invalid ``config.json`` simply means the default registry.
    """

    try:
        document = json.loads((store.directory / "config.json").read_bytes())
    except OSError, ValueError:
        return _DEFAULT_REGISTRY_PATH
    if not isinstance(document, Mapping):
        return _DEFAULT_REGISTRY_PATH
    inspection = document.get("inspection")
    if not isinstance(inspection, Mapping):
        return _DEFAULT_REGISTRY_PATH
    value = inspection.get("registryPath")
    if not isinstance(value, str) or not value:
        return _DEFAULT_REGISTRY_PATH
    return posixpath.normpath(value)


def _delivery_changed_paths(repo: Path, base_sha: str, delivery_sha: str) -> list[str] | None:
    """The paths a delivery changes relative to the integration base, or ``None``."""

    result = _run_git(
        ["diff", "--name-only", "--no-renames", f"{base_sha}...{delivery_sha}"],
        cwd=repo,
        check=False,
    )
    if result.returncode != 0:
        return None
    return [posixpath.normpath(line) for line in _decode(result.stdout).splitlines() if line]


def _precheck(
    env: Mapping[str, str],
    repo: Path,
    *,
    state: dict[str, Any],
    queue_id: str,
    branch: str,
    delivery_sha: str,
    config: GateConfig,
    store: EvidenceStore,
) -> tuple[str, IntegrationWorktree | None, str | None]:
    """Validate the merge against the pinned integration.

    Returns ``(problem, integration, hint)``; ``integration`` is ``None`` when the
    precheck refused, and ``hint`` names the command that clears the refusal when
    one is known.
    """

    if not config.quick:
        return "no quick gate commands are configured; refusing to merge unchecked", None, None

    entry = store.latest(delivery_sha, "quick")
    if entry is None or not entry.approves(config, state["taskId"], state["dispatchId"]):
        return (
            "no green quick evidence for delivery sha "
            f"{delivery_sha} with setup hash {config.setup_hash()}",
            None,
            None,
        )

    if _rev(repo, f"{delivery_sha}^{{commit}}") is None:
        return f"delivery sha {delivery_sha} is not a commit in {repo}", None, None
    if _rev(repo, f"{branch}^{{commit}}") is None:
        return f"branch {branch!r} does not resolve to a commit in {repo}", None, None
    if not _contains_commit(repo, delivery_sha, branch):
        return f"branch {branch!r} does not contain the delivery sha {delivery_sha}", None, None

    if _rev(repo, branch) != delivery_sha:
        return f"branch {branch!r} moved after delivery", None, None
    problem, integration = _existing_integration(env, repo, queue_id)
    if integration is None:
        return problem, None, None

    for candidate in (integration.path, repo):
        marker = _merge_in_progress(candidate)
        if marker is not None:
            return (
                _in_progress_detail(candidate, marker),
                None,
                _in_progress_hint(candidate, marker),
            )

    registry = _registry_path(store)
    changed = _delivery_changed_paths(repo, integration.base_sha, delivery_sha)
    if changed is None:
        return f"cannot list the paths changed by delivery {delivery_sha}", None, None
    if registry in changed:
        return (
            f"the task changes the guard registry {registry}; "
            "only the runtime writes it (queue guards retire)",
            None,
            None,
        )

    state["baseSha"] = integration.base_sha
    return "", integration, None


def _merge_task_locked(
    env: Mapping[str, str],
    repo: Path,
    *,
    state_path: Path,
    state_directory: Path,
    state: dict[str, Any],
    queue_id: str,
    task_id: str,
    branch: str,
    delivery_sha: str,
    config: GateConfig,
    store: EvidenceStore,
    log: GateRunLog,
    dispatch_id: str,
) -> MergeOutcome:
    _begin_step(state_path, state, "lock")
    _finish_step(state_path, state, "lock")

    integration: IntegrationWorktree
    if _step_done(state, "precheck"):
        recorded_base = state.get("baseSha")
        if not isinstance(recorded_base, str) or not recorded_base:
            return _refuse(
                state_path,
                state,
                "precheck",
                "merge state has no recorded base sha to resume from",
            )
        common_dir = _common_dir(repo)
        with RepositoryLock(env, common_dir):
            integration = _ensure_integration_locked(env, repo, common_dir, queue_id, recorded_base)
    else:
        _begin_step(state_path, state, "precheck")
        problem, created, hint = _precheck(
            env,
            repo,
            state=state,
            queue_id=queue_id,
            branch=branch,
            delivery_sha=delivery_sha,
            config=config,
            store=store,
        )
        if created is None:
            return _refuse(state_path, state, "precheck", problem, hint=hint)
        integration = created
        _finish_step(state_path, state, "precheck")

    worktree = integration.path

    if _step_done(state, "merge"):
        merge_tip = state.get("mergeTip")
        if not isinstance(merge_tip, str) or not merge_tip:
            return _refuse(
                state_path,
                state,
                "verify",
                "merge state says the merge finished without a recorded tip",
            )
        tip_sha: str | None = merge_tip
    else:
        _begin_step(state_path, state, "merge")
        head = _rev(worktree, "HEAD")
        if head is None:
            return _refuse(
                state_path,
                state,
                "merge",
                f"cannot read HEAD in the integration worktree {worktree}",
            )
        if not state.get("preMergeTip"):
            state["preMergeTip"] = head
            _write_state(state_path, state)

        outcome, tip_sha, detail = _run_merge(
            env,
            worktree,
            task_id=task_id,
            delivery_sha=delivery_sha,
        )
        if outcome == "conflict":
            _finish_step(
                state_path,
                state,
                "merge",
                status="conflict",
                detail=detail or "merge conflicted",
                mergedSha=None,
                tipSha=tip_sha,
                mergeTip=None,
            )
            return MergeOutcome("conflict", None, tip_sha, detail or "merge conflicted")
        if outcome != "merged" or tip_sha is None:
            return _refuse(
                state_path,
                state,
                "merge",
                detail or "git merge failed",
                tip_sha=tip_sha,
            )
        _finish_step(state_path, state, "merge", mergeTip=tip_sha, tipSha=tip_sha)

    if not _step_done(state, "gates"):
        if tip_sha is None:
            return _refuse(state_path, state, "gates", "no merge tip to gate")
        _begin_step(state_path, state, "gates")
        current = _rev(worktree, "HEAD")
        if current != tip_sha:
            return _refuse(
                state_path,
                state,
                "gates",
                f"integration tip moved from {tip_sha} to {current} before the gates ran",
                tip_sha=tip_sha,
            )
        try:
            result = run_gates(
                env,
                worktree=worktree,
                config=config,
                kind="quick",
                store=store,
                log=log,
                task_id=task_id,
                dispatch_id=dispatch_id,
                round=int(state.get("gateRound") or 0),
                slot_dir=state_directory / "gate-slots",
            )
        except NoGatesConfigured:
            return _refuse(
                state_path,
                state,
                "gates",
                "no quick gate commands are configured; refusing to merge unchecked",
            )
        store.append(replace(result.entry, kind="merge-tip"))
        _finish_step(state_path, state, "gates", gateGreen=result.green, tipSha=tip_sha)

    if not _step_done(state, "verify"):
        _begin_step(state_path, state, "verify")
        current = _rev(worktree, "HEAD")
        pre_merge_tip = state.get("preMergeTip")
        merge_tip = state.get("mergeTip")
        already_reset = (
            isinstance(pre_merge_tip, str)
            and bool(pre_merge_tip)
            and current == pre_merge_tip
            and (
                state.get("resetTo") == pre_merge_tip
                or (isinstance(merge_tip, str) and bool(merge_tip) and merge_tip != pre_merge_tip)
            )
        )
        if already_reset:
            red_tip = merge_tip if isinstance(merge_tip, str) and merge_tip else current
            detail = (
                f"the quick gates are red on the merge tip {red_tip}; "
                f"the integration branch was reset to {pre_merge_tip}"
            )
            _finish_step(
                state_path,
                state,
                "verify",
                status="red",
                detail=detail,
                mergedSha=None,
                tipSha=red_tip,
                resetTo=pre_merge_tip,
            )
            return MergeOutcome("red", None, red_tip, detail)
        state["tipSha"] = current
        entry = None
        if current is not None:
            entry = store.latest(current, "quick")
        if (
            current != merge_tip
            or not _tree_is_clean(worktree)
            or _worktree_for_branch(_common_dir(repo), integration.branch) != worktree
        ):
            return _refuse(
                state_path,
                state,
                "verify",
                "integration tip or worktree changed during gates",
                tip_sha=current,
            )
        gate_green = (
            entry is not None
            and entry.approves(config, task_id, dispatch_id)
            and state.get("gateGreen") is True
        )
        contained = current is not None and _verify_contains_delivery(worktree, delivery_sha)
        if gate_green and contained and current is not None:
            detail = f"merged {delivery_sha} at {current}"
            health = BaseHealth(state_directory)
            if config.base_gate and config.full:
                full_result = run_gates(
                    env,
                    worktree=worktree,
                    config=config,
                    kind="full",
                    store=store,
                    log=log,
                    task_id=task_id,
                    dispatch_id=dispatch_id,
                    round=int(state.get("gateRound") or 0),
                    slot_dir=state_directory / "gate-slots",
                )
                if not full_result.entry.clean or _rev(worktree, "HEAD") != current:
                    return _refuse(
                        state_path,
                        state,
                        "verify",
                        "full gate changed the integration worktree",
                        tip_sha=current,
                    )
                if full_result.green:
                    health.mark(current, red=False)
                else:
                    health.mark(current, red=True, fix_task=None)
                    detail += f"; base health is now red on {current}"
            else:
                try:
                    recorded = health.read()
                except BaseHealthError:
                    recorded = {}
                if recorded.get("fixTask") is not None and task_id == recorded.get("fixTask"):
                    health.mark(current, red=False)
            _finish_step(
                state_path,
                state,
                "verify",
                status="merged",
                detail=detail,
                mergedSha=current,
                tipSha=current,
            )
            return MergeOutcome("merged", current, current, detail)
        if not contained:
            detail = (
                f"the integration tip {current} does not contain the delivery sha {delivery_sha}"
            )
            _finish_step(
                state_path,
                state,
                "verify",
                status="refused",
                detail=detail,
                mergedSha=None,
                tipSha=current,
            )
            return MergeOutcome("refused", None, current, detail)
        red_tip = current
        reset_to: str | None = None
        if (
            isinstance(pre_merge_tip, str)
            and pre_merge_tip
            and red_tip is not None
            and pre_merge_tip != red_tip
            and entry is not None
            and entry.clean
            and _contains_commit(worktree, pre_merge_tip, red_tip)
        ):
            common_dir = _common_dir(worktree)
            with RepositoryLock(env, common_dir):
                _run_git(["reset", "--hard", pre_merge_tip], cwd=worktree)
            reset_to = pre_merge_tip
        detail = f"the quick gates are red on the merge tip {red_tip}"
        if reset_to is not None:
            detail += f"; the integration branch was reset to {reset_to}"
        _finish_step(
            state_path,
            state,
            "verify",
            status="red",
            detail=detail,
            mergedSha=None,
            tipSha=red_tip,
            resetTo=reset_to,
        )
        return MergeOutcome("red", None, red_tip, detail)

    status = state.get("status")
    if status not in _TERMINAL_STATUSES:
        status = "refused"
    return MergeOutcome(
        str(status),
        state.get("mergedSha"),
        state.get("tipSha"),
        str(state.get("detail") or "merge finished"),
    )
