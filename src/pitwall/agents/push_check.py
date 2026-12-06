"""Local push verdict for a queue's merged work (spec 7.4).

``queue push-check`` is a read-only report. It fetches nothing, pushes nothing
and never touches the network: it counts first-parent ``--no-ff`` merge commits
whose subject names a task id, in ``<remote>/<base>..<base>`` as of the last
fetch, and reports how many merged tasks still sit on an unlanded integration
branch. The verdict is the first row that applies of ``NOTHING``, ``BLOCKED``,
``LARGE``, ``READY`` and ``NOT YET``.

Thresholds come from the queue's ``config.json`` ``push`` section
(``minTasks``, ``warnTasks``, optional ``maxAgeHours``). The command always
exits 0: a report, never a gate.
"""

from __future__ import annotations

import json
import re
import sys
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .base_pin import pinned_base_branch
from .landing import BaseHealth, BaseHealthError
from .merge import integration_branch_name
from .queue_store import QueueStore, queue_directory
from .workspace import _run_git

__all__ = ["push_verdict", "register_push_check", "run_push_check"]

_TASK_ID = re.compile(r"\bT-[0-9]{3,}\b")
_VERDICTS = ("NOTHING", "BLOCKED", "LARGE", "READY", "NOT YET")
_DEFAULT_MIN_TASKS = 10
_DEFAULT_WARN_TASKS = 50
_UNIT = "\x1f"
_DETAIL_CHARS = 1000


def _decode(data: bytes) -> str:
    return data.decode("utf-8", errors="replace")


def _git(env: Mapping[str, str], repo: Path, *args: str) -> str | None:
    """Run read-only git in *repo*; return stdout, or ``None`` on failure."""

    result = _run_git(list(args), cwd=repo, env=env, check=False)
    if result.returncode != 0:
        return None
    return _decode(result.stdout)


def _rev(env: Mapping[str, str], repo: Path, ref: str) -> str | None:
    text = _git(env, repo, "rev-parse", "--verify", "--quiet", ref)
    if text is None:
        return None
    sha = text.strip()
    return sha or None


def _count(env: Mapping[str, str], repo: Path, revision_range: str) -> int | None:
    text = _git(env, repo, "rev-list", "--count", revision_range)
    if text is None:
        return None
    try:
        return int(text.strip())
    except ValueError:
        return None


def _branch_name(env: Mapping[str, str], repo: Path) -> str:
    text = _git(env, repo, "rev-parse", "--abbrev-ref", "HEAD")
    name = text.strip() if text is not None else ""
    return name or "HEAD"


def _remote_name(env: Mapping[str, str], repo: Path, base_branch: str) -> str:
    """The base branch's configured upstream remote, defaulting to ``origin``."""

    text = _git(env, repo, "config", "--get", f"branch.{base_branch}.remote")
    remote = text.strip() if text is not None else ""
    if not remote or remote == ".":
        return "origin"
    return remote


def _merge_commits(env: Mapping[str, str], repo: Path, revision_range: str) -> list[dict[str, Any]]:
    """First-parent merge commits in *revision_range*, newest first."""

    text = _git(
        env,
        repo,
        "log",
        "--first-parent",
        "--merges",
        f"--format=%H{_UNIT}%s{_UNIT}%cI",
        revision_range,
    )
    if not text:
        return []
    commits: list[dict[str, Any]] = []
    for line in text.splitlines():
        if not line.strip():
            continue
        parts = line.split(_UNIT)
        if len(parts) != 3:
            continue
        sha, subject, committed = parts
        try:
            at = datetime.fromisoformat(committed)
        except ValueError:
            at = None
        if at is not None and at.tzinfo is None:
            at = at.replace(tzinfo=UTC)
        commits.append({"sha": sha, "subject": subject, "at": at})
    return commits


def _task_merges(
    env: Mapping[str, str], repo: Path, revision_range: str
) -> tuple[set[str], list[dict[str, Any]]]:
    """Distinct task ids and the merge commits naming them in *revision_range*."""

    ids: set[str] = set()
    named: list[dict[str, Any]] = []
    for commit in _merge_commits(env, repo, revision_range):
        match = _TASK_ID.search(commit["subject"])
        if match is None:
            continue
        ids.add(match.group(0))
        named.append(commit)
    return ids, named


def _parse_now(now: str | None) -> datetime:
    if now is None:
        return datetime.now(UTC)
    value = datetime.fromisoformat(now.replace("Z", "+00:00"))
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value


def _oldest_age_hours(commits: Sequence[Mapping[str, Any]], now: datetime) -> float | None:
    times: list[datetime] = []
    for commit in commits:
        at = commit.get("at")
        if isinstance(at, datetime):
            times.append(at)
    if not times:
        return None
    oldest = min(times)
    return max(0.0, (now - oldest).total_seconds() / 3600.0)


def _base_is_red(store: QueueStore) -> tuple[bool, str | None]:
    """Whether base health is red, plus the recorded sha when readable.

    A missing file is healthy; a corrupt one is red (fail-closed) with no sha.
    The record is not matched to a commit: ``merge_task`` records the
    integration branch tip, so any red record blocks until landing clears it.
    """

    health = BaseHealth(store.directory)
    if not health.is_red():
        return False, None
    try:
        record = health.read()
    except BaseHealthError:
        return True, None
    sha = record.get("sha")
    if not isinstance(sha, str) or not sha:
        return True, None
    return True, sha


def _unlanded_task_count(
    env: Mapping[str, str],
    repo: Path,
    *,
    base_branch: str,
    queue_id: str,
) -> int:
    branch = integration_branch_name(queue_id)
    if _rev(env, repo, f"refs/heads/{branch}") is None:
        return 0
    ids, _ = _task_merges(env, repo, f"refs/heads/{base_branch}..refs/heads/{branch}")
    return len(ids)


def push_verdict(
    env: Mapping[str, str],
    repo_root: Path,
    *,
    base_branch: str,
    now: str | None = None,
) -> dict[str, Any]:
    """Return the read-only push verdict for *base_branch*.

    Nothing is fetched or pushed. The tracking ref is read as it stands; when it
    is missing, the count runs from the start of the base branch history and the
    detail says so.
    """

    if not isinstance(base_branch, str) or not base_branch:
        raise ValueError("base branch must be a non-empty string")
    repo = Path(repo_root).resolve()
    store = QueueStore(env, repo)
    config = store.config()
    push = config.get("push") or {}
    min_tasks = int(push.get("minTasks", _DEFAULT_MIN_TASKS))
    warn_tasks = int(push.get("warnTasks", _DEFAULT_WARN_TASKS))
    max_age = push.get("maxAgeHours")
    if isinstance(max_age, bool) or not isinstance(max_age, int | float):
        max_age = None

    base_ref = f"refs/heads/{base_branch}"
    remote = _remote_name(env, repo, base_branch)
    tracking_ref = f"refs/remotes/{remote}/{base_branch}"
    tracking = _rev(env, repo, tracking_ref)
    now_at = _parse_now(now)

    details: list[str] = []
    nothing_unpushed = False
    remote_ahead = 0
    if tracking is None:
        counted_range = base_ref
        details.append("no tracking ref; counted since start")
    else:
        counted_range = f"{tracking_ref}..{base_ref}"
        unpushed = _count(env, repo, f"{tracking_ref}..{base_ref}")
        ahead = _count(env, repo, f"{base_ref}..{tracking_ref}")
        remote_ahead = ahead or 0
        nothing_unpushed = unpushed == 0

    merged_ids, named = _task_merges(env, repo, counted_range)
    merged_tasks = len(merged_ids)
    commits = len(named)
    oldest_age = _oldest_age_hours(named, now_at)

    red, red_sha = _base_is_red(store)
    queue_id = store.directory.name[:12]
    unlanded = _unlanded_task_count(env, repo, base_branch=base_branch, queue_id=queue_id)

    if nothing_unpushed:
        verdict = "NOTHING"
        details.insert(0, "nothing unpushed")
        if remote_ahead:
            details.append(f"remote has {remote_ahead} commit(s) the base lacks")
    elif red or remote_ahead:
        verdict = "BLOCKED"
        if red:
            if red_sha is None:
                details.append("base health file is corrupt")
            else:
                details.append(f"base health is red (recorded at {red_sha[:12]})")
        if remote_ahead:
            details.append(f"{remote}/{base_branch} has {remote_ahead} commit(s) the base lacks")
    elif merged_tasks >= warn_tasks:
        verdict = "LARGE"
    elif merged_tasks >= min_tasks or (
        max_age is not None and oldest_age is not None and oldest_age > max_age
    ):
        verdict = "READY"
    else:
        verdict = "NOT YET"

    if verdict not in _VERDICTS:
        raise AssertionError(f"unknown push verdict {verdict!r}")

    details.append(f"{merged_tasks} merged task(s) in {commits} merge commit(s)")
    details.append(f"{unlanded} unlanded merged task(s)")
    detail = "; ".join(details)[-_DETAIL_CHARS:]

    return {
        "verdict": verdict,
        "merged_tasks": merged_tasks,
        "commits": commits,
        "oldest_age_hours": oldest_age,
        "unlanded_merged_tasks": unlanded,
        "detail": detail,
    }


def register_push_check(commands: Any) -> None:
    """Add the ``push-check`` subparser to an argparse subparsers object."""

    parser = commands.add_parser(
        "push-check",
        help="Report whether merged work is worth pushing (read-only).",
    )
    parser.add_argument("--json", action="store_true", dest="json_output")


def run_push_check(args: Any, env: Mapping[str, str], repo_root: Path) -> int:
    """Run ``queue push-check``; always return 0, whatever it finds."""

    try:
        repo = Path(repo_root)
        pinned = pinned_base_branch(queue_directory(env, repo))
        base_branch = pinned if pinned is not None else _branch_name(env, repo)
        result = push_verdict(env, repo_root, base_branch=base_branch)
    except Exception as exc:  # reason: push-check is advisory and read-only; any git/queue failure is reported on stderr and still exits 0
        print(f"pitwall agents: push-check: {exc}", file=sys.stderr)
        return 0

    if getattr(args, "json_output", False):
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        print(
            f"{result['verdict']}: {result['merged_tasks']} merged task(s), "
            f"{result['commits']} merge commit(s), "
            f"{result['unlanded_merged_tasks']} unlanded merged task(s); "
            f"{result['detail']}"
        )
    return 0
