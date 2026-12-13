"""Base health and landing an integration branch onto the base branch (spec 5.4, 5.5).

Landing is the controller's step: it fast-forwards the base branch when the base
has not moved, or first merges the base into the integration branch and gates the
result. A red integration tip never reaches the base. After a successful land the
integration branch and its worktree are removed; the next merge creates a fresh
one from the new base.

Base health is a small fail-closed file beside the queue state: a corrupt or
unknown document counts as red, so a damaged file blocks merges instead of
letting them through unchecked.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .evidence import EvidenceStore, GateRunLog
from .gate_config import GateConfig
from .gates import NoGatesConfigured, _is_clean, run_gates
from .queue_store import queue_directory
from .run_store import atomic_write_json, state_root, utc_now
from .workspace import RepositoryLock, _run_git

__all__ = ["BaseHealth", "BaseHealthError", "LandOutcome", "land", "upstream_position"]

_SCHEMA_VERSION = 1
_HEALTH_FILE = "base-health.json"
_DETAIL_CHARS = 1000
_OUTCOME_STATUSES = frozenset({"landed", "up_to_date", "base_red", "conflict", "refused", "red"})


class BaseHealthError(RuntimeError):
    """The base health document on disk is not one this module writes."""


@dataclass(frozen=True, slots=True)
class BaseHealth:
    """The per-repository ``base-health.json`` record for one queue directory."""

    directory: Path

    def __post_init__(self) -> None:
        object.__setattr__(self, "directory", Path(self.directory))

    @property
    def path(self) -> Path:
        return self.directory / _HEALTH_FILE

    def read(self) -> dict[str, Any]:
        """Return the record; a missing file is healthy, a corrupt one raises."""

        try:
            raw = self.path.read_bytes()
        except FileNotFoundError:
            return {
                "schemaVersion": _SCHEMA_VERSION,
                "red": False,
                "sha": None,
                "fixTask": None,
                "updatedAt": None,
            }
        try:
            document = json.loads(raw)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise BaseHealthError(f"corrupt base health {self.path}: {exc}") from exc
        if (
            not isinstance(document, dict)
            or document.get("schemaVersion") != _SCHEMA_VERSION
            or not isinstance(document.get("red"), bool)
            or not (document.get("sha") is None or isinstance(document.get("sha"), str))
            or not (document.get("fixTask") is None or isinstance(document.get("fixTask"), str))
            or not (document.get("updatedAt") is None or isinstance(document.get("updatedAt"), str))
        ):
            raise BaseHealthError(f"corrupt base health {self.path}")
        return document

    def is_red(self) -> bool:
        """Whether the base is red; a corrupt record is red (fail-closed)."""

        try:
            return bool(self.read()["red"])
        except BaseHealthError:
            return True

    def mark(self, sha: str, *, red: bool, fix_task: str | None = None) -> None:
        """Record the base health for ``sha``; a green record clears the fix task."""

        if not isinstance(sha, str) or not sha:
            raise ValueError("sha must be a non-empty string")
        if not isinstance(red, bool):
            raise ValueError("red must be a boolean")
        if fix_task is not None and (not isinstance(fix_task, str) or not fix_task):
            raise ValueError("fix_task must be a non-empty string or None")
        atomic_write_json(
            self.path,
            {
                "schemaVersion": _SCHEMA_VERSION,
                "red": red,
                "sha": sha,
                "fixTask": fix_task if red else None,
                "updatedAt": utc_now(),
            },
        )


@dataclass(frozen=True, slots=True)
class LandOutcome:
    """The result of one landing attempt."""

    status: str
    base_sha: str | None
    detail: str
    hint: str | None = None

    def __post_init__(self) -> None:
        if self.status not in _OUTCOME_STATUSES:
            raise ValueError(f"unknown land status: {self.status!r}")


def _decode(data: bytes) -> str:
    return data.decode("utf-8", errors="replace")


def _remote_name(env: Mapping[str, str], repo: Path, base_branch: str) -> str | None:
    """The base branch's configured upstream remote; ``None`` means no upstream."""

    result = _run_git(
        ["config", "--get", f"branch.{base_branch}.remote"], cwd=repo, env=env, check=False
    )
    remote = _decode(result.stdout).strip() if result.returncode == 0 else ""
    if remote == ".":
        return None
    return remote or "origin"


def upstream_position(
    env: Mapping[str, str], repo: Path, base_branch: str
) -> tuple[str, int, int] | None:
    """How the base stands against its upstream, as of the last fetch.

    Returns ``(tracking_ref_short_name, ahead, behind)`` or ``None`` when there
    is no upstream to compare with: no configured remote (``.``), a remote that
    was never fetched, or a base branch with no tracking ref. Nothing is fetched
    and nothing touches the network.
    """

    remote = _remote_name(env, repo, base_branch)
    if remote is None:
        return None
    tracking_ref = f"refs/remotes/{remote}/{base_branch}"
    exists = _run_git(["rev-parse", "--verify", "--quiet", tracking_ref], cwd=repo, check=False)
    if exists.returncode != 0:
        return None
    result = _run_git(
        ["rev-list", "--left-right", "--count", f"{base_branch}...{tracking_ref}"],
        cwd=repo,
        env=env,
        check=False,
    )
    if result.returncode != 0:
        return None
    parts = _decode(result.stdout).split()
    try:
        ahead, behind = int(parts[0]), int(parts[1])
    except IndexError, ValueError:
        return None
    return (f"{remote}/{base_branch}", ahead, behind)


def _tail(result: Any) -> str:
    text = (_decode(result.stdout) + _decode(result.stderr)).strip()
    return text[-_DETAIL_CHARS:]


def _reset_hard(env: Mapping[str, str], worktree: Path, sha: str) -> None:
    from .merge import _common_dir

    with RepositoryLock(env, _common_dir(worktree)):
        _run_git(["reset", "--hard", sha], cwd=worktree)


def _remove_integration(
    env: Mapping[str, str],
    repo: Path,
    queue_id: str,
    *,
    path: Path,
    branch: str,
    tip: str,
) -> list[str]:
    """Remove the integration worktree, branch and metadata; return problems."""

    from .merge import _common_dir, _rev, _worktree_for_branch

    problems: list[str] = []
    common = _common_dir(repo)
    with RepositoryLock(env, common):
        if _rev(repo, f"refs/heads/{branch}") != tip:
            return [f"integration branch {branch!r} moved during landing"]
        registered = _worktree_for_branch(common, branch)
        if path.exists():
            if registered != path:
                return [f"worktree {path} no longer belongs to {branch!r}"]
            result = _run_git(["worktree", "remove", str(path)], cwd=repo, check=False)
            if result.returncode != 0:
                return [f"worktree remove failed: {_tail(result) or 'unknown error'}"]
        elif registered is not None:
            return [f"integration branch {branch!r} still has a registered worktree"]
        result = _run_git(["branch", "-d", branch], cwd=repo, check=False)
        if result.returncode != 0:
            return [f"branch delete failed: {_tail(result) or 'unknown error'}"]
    metadata_path = queue_directory(env, repo) / f"integration-{queue_id}.json"
    try:
        metadata_path.unlink()
    except FileNotFoundError:
        pass
    except OSError as exc:
        problems.append(f"metadata delete failed: {exc}")
    return problems


def _green_tip_evidence(
    store: EvidenceStore,
    sha: str,
    config: GateConfig,
    queue_id: str,
    repo: Path,
) -> bool:
    """Only the operation which actually merged this tip can supply its proof."""
    from .merge import MergeStateError, _read_state, _validate_identifier

    entry = store.latest(sha, "quick")
    if entry is None:
        return False
    try:
        _validate_identifier(entry.task_id, "task_id")
        if entry.dispatch_id == f"guard:{entry.task_id}":
            from .guards import approved_guard_tip

            return approved_guard_tip(store, queue_id, config, entry, repo)
        state = _read_state(store.directory / f"merge-state-{entry.task_id}.json")
    except ValueError, MergeStateError:
        return False
    if not state or not state.get("deliverySha"):
        return False
    delivery = store.latest(state["deliverySha"], "quick")
    return bool(
        delivery
        and delivery.approves(config, entry.task_id, entry.dispatch_id)
        and state.get("queueId") == queue_id
        and state.get("status") == "merged"
        and state.get("mergedSha") == sha
        and state.get("setupHash") == config.setup_hash()
        and state.get("taskId") == entry.task_id
        and state.get("dispatchId") == entry.dispatch_id
        and entry.approves(config, entry.task_id, entry.dispatch_id)
    )


def _gate(
    env: Mapping[str, str],
    *,
    worktree: Path,
    config: GateConfig,
    kind: str,
    store: EvidenceStore,
    log: GateRunLog,
    queue_id: str,
    slot_dir: Path,
) -> bool:
    """Run one gate kind on the integration tip; return whether it is green."""

    result = run_gates(
        env,
        worktree=worktree,
        config=config,
        kind=kind,
        store=store,
        log=log,
        task_id="land",
        dispatch_id=queue_id,
        round=0,
        slot_dir=slot_dir,
    )
    return result.green


def land(
    env: Mapping[str, str],
    repo: Path,
    *,
    queue_id: str,
    base_branch: str,
    config: GateConfig,
    store: EvidenceStore,
    log: GateRunLog,
) -> LandOutcome:
    """Fast-forward the base branch to a gated integration tip.

    The caller's checkout must be the base branch, clean, and free of an
    in-progress merge. The integration branch must exist. A moved base is merged
    into the integration branch and gated before the fast-forward. Nothing is
    pushed and no ref outside ``pitwall-queue/*`` and ``base_branch`` moves.
    """

    from .merge import _validate_identifier, merge_lock

    _validate_identifier(queue_id, "queue id")
    if not isinstance(base_branch, str) or not base_branch:
        raise ValueError("base branch must be a non-empty string")
    if not isinstance(config, GateConfig):
        raise TypeError("config must be a GateConfig")
    if not isinstance(store, EvidenceStore):
        raise TypeError("store must be an EvidenceStore")
    if not isinstance(log, GateRunLog):
        raise TypeError("log must be a GateRunLog")

    repo = Path(repo).resolve()
    state_directory = queue_directory(env, repo)
    with merge_lock(state_directory):
        outcome = _land_locked(
            env,
            repo,
            state_directory=state_directory,
            queue_id=queue_id,
            base_branch=base_branch,
            config=config,
            store=store,
            log=log,
        )
    if outcome.status in {"landed", "up_to_date"}:
        return _cleanup_after_land(env, repo, base_branch=base_branch, outcome=outcome)
    return outcome


def _cleanup_after_land(
    env: Mapping[str, str],
    repo: Path,
    *,
    base_branch: str,
    outcome: LandOutcome,
) -> LandOutcome:
    """Remove free queue task worktrees after a successful land; never fail the land."""

    from dataclasses import replace

    from .worktree_cleanup import apply_cleanup, plan_cleanup

    base_ref = outcome.base_sha or f"refs/heads/{base_branch}"
    try:
        planned = plan_cleanup(env, repo, base_ref=base_ref, force=False)
    except Exception as exc:
        # reason: cleanup must never change the land outcome or status
        return replace(
            outcome, detail=f"{outcome.detail}\nkept worktree {repo}: cleanup failed: {exc}"
        )
    items = [item for item in planned if item.task is not None]
    try:
        results = apply_cleanup(env, repo, items)
    except Exception as exc:
        # reason: cleanup must never change the land outcome or status
        return replace(
            outcome, detail=f"{outcome.detail}\nkept worktree {repo}: cleanup failed: {exc}"
        )
    reasons = {item.dispatch_id: item.reason for item in items}
    by_id = {result.dispatch_id: result for result in results}
    lines: list[str] = []
    for item in items:
        result = by_id.get(item.dispatch_id)
        if item.action == "keep":
            lines.append(f"kept worktree {item.path}: {item.reason}")
        elif result is not None and result.removed:
            lines.append(f"removed worktree {result.path}")
        elif result is not None:
            lines.append(
                f"kept worktree {result.path}: "
                f"{result.error or reasons.get(item.dispatch_id, 'cleanup failed')}"
            )
        else:
            lines.append(f"kept worktree {item.path}: not attempted")
    if not lines:
        return outcome
    return replace(outcome, detail=outcome.detail + "\n" + "\n".join(lines))


def _land_locked(
    env: Mapping[str, str],
    repo: Path,
    *,
    state_directory: Path,
    queue_id: str,
    base_branch: str,
    config: GateConfig,
    store: EvidenceStore,
    log: GateRunLog,
) -> LandOutcome:
    from .merge import (
        _commit_env,
        _commit_failure_detail,
        _common_dir,
        _contains_commit,
        _existing_integration,
        _in_progress_detail,
        _in_progress_hint,
        _merge_in_progress,
        _read_integration_metadata,
        _rev,
        _tree_is_clean,
        _unmerged_paths,
        _worktree_for_branch,
        integration_branch_name,
    )

    base_ref = f"refs/heads/{base_branch}"
    head = _run_git(["symbolic-ref", "-q", "HEAD"], cwd=repo, check=False)
    head_ref = _decode(head.stdout).strip() if head.returncode == 0 else ""
    base_tip = _rev(repo, base_ref)
    if head_ref != base_ref:
        return LandOutcome(
            "refused",
            base_tip,
            f"the checkout at {repo} is not on {base_branch}; "
            "land only fast-forwards the checked-out base branch",
            f"git -C {repo} checkout {base_branch}",
        )
    if not _tree_is_clean(repo):
        return LandOutcome(
            "refused",
            base_tip,
            f"the base checkout {repo} has uncommitted tracked changes",
            f"commit or stash the changes in {repo}, then run: pitwall agents runs land",
        )
    marker = _merge_in_progress(repo)
    if marker is not None:
        return LandOutcome(
            "refused",
            base_tip,
            _in_progress_detail(repo, marker),
            _in_progress_hint(repo, marker),
        )
    position = upstream_position(env, repo, base_branch)
    if position is not None:
        upstream, ahead, behind = position
        if behind > 0:
            if ahead == 0:
                detail = (
                    f"base '{base_branch}' is {behind} commit(s) behind '{upstream}' "
                    "as of your last fetch; pull first, then land"
                )
                hint = f"git -C {repo} pull, then pitwall agents runs land"
            else:
                detail = (
                    f"base '{base_branch}' has diverged from '{upstream}' "
                    f"({ahead} ahead, {behind} behind) as of your last fetch; "
                    "pull or rebase first, then land"
                )
                hint = f"git -C {repo} pull --rebase, then pitwall agents runs land"
            return LandOutcome("refused", base_tip, detail, hint)
    if base_tip is None:
        return LandOutcome("refused", None, f"base branch {base_branch!r} has no commit")

    problem, integration = _existing_integration(env, repo, queue_id)
    branch = integration_branch_name(queue_id)
    if integration is None:
        # A crash during cleanup can leave the branch without its worktree.
        branch_tip = _rev(repo, f"refs/heads/{branch}")
        path = (state_root(env) / "integration" / queue_id).resolve()
        metadata = _read_integration_metadata(state_directory / f"integration-{queue_id}.json")
        if (
            branch_tip is not None
            and _contains_commit(repo, branch_tip, base_tip)
            and not path.exists()
            and _worktree_for_branch(_common_dir(repo), branch) is None
            and metadata is not None
            and metadata.get("queueId") == queue_id
            and metadata.get("branch") == branch
            and metadata.get("path") == str(path)
        ):
            problems = _remove_integration(
                env,
                repo,
                queue_id,
                path=path,
                branch=branch,
                tip=branch_tip,
            )
            detail = f"integration branch {branch!r} is already contained in {base_branch}"
            if problems:
                detail += "; cleanup incomplete: " + "; ".join(problems)
            return LandOutcome("up_to_date", base_tip, detail)
        return LandOutcome("refused", base_tip, problem)

    marker = _merge_in_progress(integration.path)
    if marker is not None:
        return LandOutcome(
            "refused",
            base_tip,
            _in_progress_detail(integration.path, marker),
            _in_progress_hint(integration.path, marker),
        )

    if not _tree_is_clean(integration.path):
        return LandOutcome(
            "refused",
            base_tip,
            f"the integration worktree {integration.path} has uncommitted tracked changes",
        )

    tip = _rev(integration.path, "HEAD")
    if tip is None:
        return LandOutcome("refused", base_tip, f"cannot read HEAD in {integration.path}")

    if _contains_commit(repo, tip, base_tip):
        problems = _remove_integration(
            env, repo, queue_id, path=integration.path, branch=integration.branch, tip=tip
        )
        detail = f"integration tip {tip} is already contained in {base_branch}"
        if problems:
            detail += "; cleanup incomplete: " + "; ".join(problems)
        return LandOutcome("up_to_date", base_tip, detail)

    health = BaseHealth(state_directory)
    if health.is_red():
        try:
            record = health.read()
        except BaseHealthError:
            record = {}
        red_sha = record.get("sha") or base_tip
        fix_task = record.get("fixTask")
        detail = f"base health is red on {red_sha}"
        if fix_task:
            detail += f"; fix task {fix_task} must merge first"
        else:
            detail += "; a repairing task or the maintainer must clear it"
        return LandOutcome(
            "base_red",
            base_tip,
            detail,
            "fix the failing gate on the base, then run: pitwall agents runs land",
        )

    # A crash after merging the base but before verification must rerun
    # the gates, not skip them or manufacture a second merge commit.
    checkpoint = state_directory / f"land-{queue_id}.json"
    pre_land_tip = tip
    recovering = False
    if checkpoint.is_file():
        try:
            saved = json.loads(checkpoint.read_bytes())
        except OSError, ValueError:
            return LandOutcome("refused", base_tip, "unreadable landing checkpoint")
        if (
            isinstance(saved, dict)
            and saved.get("base") == base_tip
            and saved.get("setupHash") == config.setup_hash()
            and _rev(repo, f"{tip}^2") == base_tip
            and _rev(repo, f"{tip}^1") == saved.get("before")
            and saved.get("before")
        ):
            pre_land_tip = saved["before"]
            recovering = True
    if not _green_tip_evidence(store, pre_land_tip, config, queue_id, repo):
        return LandOutcome(
            "refused",
            base_tip,
            f"integration tip {tip} has no green evidence with setup hash {config.setup_hash()}",
            "pitwall agents queue run to run the gates again, then pitwall agents runs land",
        )

    if not _contains_commit(integration.path, base_tip, tip):
        atomic_write_json(
            checkpoint, {"base": base_tip, "before": tip, "setupHash": config.setup_hash()}
        )
        message = f"pitwall: land {queue_id} (merge {base_branch})"
        with RepositoryLock(env, _common_dir(integration.path)):
            result = _run_git(
                ["merge", "--no-ff", "--no-verify", "--no-edit", "-m", message, base_tip],
                cwd=integration.path,
                env=_commit_env(env),
                check=False,
            )
            unmerged = _unmerged_paths(integration.path)
        if result.returncode != 0:
            aborting = _merge_in_progress(integration.path) is not None
            if aborting:
                with RepositoryLock(env, _common_dir(integration.path)):
                    _run_git(["merge", "--abort"], cwd=integration.path, check=False)
            current = _rev(integration.path, "HEAD")
            if current != pre_land_tip or not _tree_is_clean(integration.path):
                _reset_hard(env, integration.path, pre_land_tip)
            if unmerged:
                return LandOutcome(
                    "conflict",
                    base_tip,
                    _tail(result) or "merging the base into the integration branch conflicted",
                )
            return LandOutcome("refused", base_tip, _commit_failure_detail(result))
        merged = _rev(integration.path, "HEAD")
        if merged is None:
            _reset_hard(env, integration.path, pre_land_tip)
            return LandOutcome(
                "refused", base_tip, f"cannot read HEAD in {integration.path} after the merge"
            )
        tip = merged
    if recovering or tip != pre_land_tip:
        try:
            quick_green = _gate(
                env,
                worktree=integration.path,
                config=config,
                kind="quick",
                store=store,
                log=log,
                queue_id=queue_id,
                slot_dir=state_directory / "gate-slots",
            )
            full_green = True
            if quick_green and config.base_gate and config.full:
                full_green = _gate(
                    env,
                    worktree=integration.path,
                    config=config,
                    kind="full",
                    store=store,
                    log=log,
                    queue_id=queue_id,
                    slot_dir=state_directory / "gate-slots",
                )
        except NoGatesConfigured as exc:
            _reset_hard(env, integration.path, pre_land_tip)
            return LandOutcome("refused", base_tip, str(exc))
        if (
            _rev(integration.path, "HEAD") != tip
            or not _is_clean(integration.path, env)
            or _worktree_for_branch(_common_dir(repo), branch) != integration.path
        ):
            return LandOutcome(
                "refused", base_tip, "landing gate changed the integration worktree; edits retained"
            )
        if not quick_green or not full_green:
            _reset_hard(env, integration.path, pre_land_tip)
            return LandOutcome(
                "red",
                base_tip,
                f"the gates are red on the base-merged tip {tip}; "
                f"the integration branch was reset to {pre_land_tip}",
            )

    with RepositoryLock(env, _common_dir(repo)):
        if (
            _rev(repo, base_ref) != base_tip
            or _rev(integration.path, "HEAD") != tip
            or _worktree_for_branch(_common_dir(repo), branch) != integration.path
            or _worktree_for_branch(_common_dir(repo), base_branch) != repo.resolve()
            or not _tree_is_clean(repo)
            or not _tree_is_clean(integration.path)
        ):
            return LandOutcome("refused", base_tip, "branch or worktree changed during landing")
        result = _run_git(["merge", "--ff-only", tip], cwd=repo, check=False)
    new_base = _rev(repo, base_ref)
    if result.returncode != 0 or new_base != tip:
        detail = _tail(result) or f"the base branch did not move to {tip}"
        return LandOutcome("refused", new_base or base_tip, f"fast-forward failed: {detail}")

    problems = _remove_integration(
        env, repo, queue_id, path=integration.path, branch=integration.branch, tip=tip
    )
    detail = f"landed {tip} onto {base_branch} at {new_base}"
    if problems:
        detail += "; cleanup incomplete: " + "; ".join(problems)
    return LandOutcome("landed", new_base, detail)
