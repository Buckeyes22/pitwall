"""Read-only report of the Git worktrees Pitwall created or could have created.

Two sources are merged without duplicates: the dispatch directories under the
state root's ``worktrees/`` directory and the current repository's registration
of branches named ``pitwall-agents/*`` or ``pitwall-queue/*``. Nothing here
fetches, prunes, creates, or locks; a listing never changes state.

The module imports only the standard library and other ``pitwall.agents``
modules, and the CLI imports it lazily inside the command.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .queue_store import QueueStore
from .run_store import state_root
from .workspace import (
    NotAGitRepositoryError,
    WorkspaceError,
    _load_workspace_metadata,
    _repository_common_dir,
    _run_git,
    worktree_root,
)

AGENT_BRANCH_PREFIX = "pitwall-agents/"
QUEUE_BRANCH_PREFIX = "pitwall-queue/"
_REF_PREFIX = "refs/heads/"
_SHA = re.compile(r"^[0-9a-f]{7,64}$")


class WorktreeReportError(RuntimeError):
    """The repository cannot be inspected, so no trustworthy report exists."""


@dataclass(frozen=True, slots=True)
class WorktreeRow:
    id: str
    kind: str
    state: str | None
    task: str | None
    branch: str
    path: str
    changed: int | None
    present: bool
    owned: bool
    merged: bool

    def to_dict(self) -> dict[str, object]:
        return {
            "id": self.id,
            "kind": self.kind,
            "state": self.state,
            "task": self.task,
            "branch": self.branch,
            "path": self.path,
            "changed": self.changed,
            "present": self.present,
            "owned": self.owned,
            "merged": self.merged,
        }


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except OSError, ValueError:
        return None
    return value if isinstance(value, dict) else None


def _safe_id(value: str) -> bool:
    """A dispatch id must be a single path component before it is joined."""
    return bool(value) and value not in {".", ".."} and Path(value).name == value


def _run_dir(env: Mapping[str, str], dispatch_id: str) -> Path | None:
    if not _safe_id(dispatch_id):
        return None
    return state_root(env) / "runs" / dispatch_id


def _run_state(env: Mapping[str, str], dispatch_id: str) -> str | None:
    run_dir = _run_dir(env, dispatch_id)
    if run_dir is None:
        return None
    document = _read_json(run_dir / "run.json")
    state = document.get("state") if document is not None else None
    return state if isinstance(state, str) else None


def _recorded_delivery_sha(env: Mapping[str, str], dispatch_id: str) -> str | None:
    """The run's recorded final/delivery commit, when it wrote one."""
    run_dir = _run_dir(env, dispatch_id)
    if run_dir is None:
        return None
    changeset = _read_json(run_dir / "changeset.json")
    final = changeset.get("finalSha") if changeset is not None else None
    if isinstance(final, str) and _SHA.fullmatch(final) is not None:
        return final
    result = _read_json(run_dir / "result.json")
    workspace = result.get("workspace") if result is not None else None
    final = workspace.get("finalSha") if isinstance(workspace, dict) else None
    if isinstance(final, str) and _SHA.fullmatch(final) is not None:
        return final
    return None


def _queue_tasks(env: Mapping[str, str], repo_root: Path) -> dict[str, dict[str, Any]]:
    """Map every dispatch id a queue task's attempts reference to that task."""
    try:
        document = QueueStore(env, repo_root).read()
    except OSError, ValueError, WorkspaceError:
        return {}
    tasks: dict[str, dict[str, Any]] = {}
    records = document.get("tasks")
    if not isinstance(records, list):
        return tasks
    for record in records:
        if not isinstance(record, dict):
            continue
        attempts = record.get("attempts")
        if not isinstance(attempts, list):
            continue
        for attempt in attempts:
            if not isinstance(attempt, dict):
                continue
            dispatch_id = attempt.get("dispatchId")
            if isinstance(dispatch_id, str) and dispatch_id:
                tasks.setdefault(dispatch_id, record)
    return tasks


def _worktree_entries(common_dir: Path) -> list[dict[str, str]]:
    result = _run_git(["worktree", "list", "--porcelain"], cwd=common_dir)
    text = result.stdout.decode("utf-8", errors="replace")
    entries: list[dict[str, str]] = []
    for chunk in text.split("\n\n"):
        if not chunk.strip():
            continue
        entry: dict[str, str] = {}
        for line in chunk.splitlines():
            key, _, value = line.partition(" ")
            entry[key] = value
        entries.append(entry)
    return entries


def _head_sha(work_tree: Path) -> str | None:
    result = _run_git(["rev-parse", "--verify", "HEAD^{commit}"], cwd=work_tree, check=False)
    if result.returncode != 0:
        return None
    sha = result.stdout.decode("utf-8", errors="replace").strip()
    return sha if _SHA.fullmatch(sha) is not None else None


def _is_ancestor(work_tree: Path, sha: str, head: str) -> bool:
    result = _run_git(["merge-base", "--is-ancestor", sha, head], cwd=work_tree, check=False)
    return result.returncode == 0


def _changed_count(path: Path) -> int | None:
    try:
        result = _run_git(
            ["status", "--porcelain", "--untracked-files=normal"], cwd=path, check=False
        )
    except WorkspaceError:
        return None
    if result.returncode != 0:
        return None
    return len(result.stdout.splitlines())


def _workspace_for(env: Mapping[str, str], dispatch_id: str) -> dict[str, Any] | None:
    run_dir = _run_dir(env, dispatch_id)
    if run_dir is None:
        return None
    record = run_dir / "workspace.json"
    if not record.is_file():
        return None
    try:
        metadata = _load_workspace_metadata(record)
    except OSError, WorkspaceError:
        return None
    return metadata.to_dict()


def collect(env: Mapping[str, str], repo_root: Path) -> list[WorktreeRow]:
    """Build one row per Pitwall worktree, merged from state and Git."""
    root = worktree_root(env)
    try:
        common_dir, work_tree = _repository_common_dir(Path(repo_root))
    except NotAGitRepositoryError as exc:
        raise WorktreeReportError(str(exc)) from exc
    head = _head_sha(work_tree)
    tasks = _queue_tasks(env, work_tree)

    slots: dict[str, dict[str, Any]] = {}

    def slot(path: Path) -> dict[str, Any]:
        resolved = path.resolve()
        key = str(resolved)
        if key not in slots:
            slots[key] = {"path": resolved, "branch": None, "name": None}
        return slots[key]

    if root.is_dir():
        try:
            directories = sorted(root.iterdir(), key=lambda item: item.name)
        except OSError as exc:
            raise WorktreeReportError(f"cannot read worktree root {root}: {exc}") from exc
        for directory in directories:
            if directory.is_dir():
                entry = slot(directory)
                entry["name"] = entry["name"] or directory.name

    try:
        entries = _worktree_entries(common_dir)
    except WorkspaceError as exc:
        raise WorktreeReportError(f"cannot inspect the repository's worktrees: {exc}") from exc

    for entry in entries:
        raw_branch = entry.get("branch", "")
        if not raw_branch.startswith(_REF_PREFIX):
            continue
        ref_branch = raw_branch[len(_REF_PREFIX) :]
        if not (
            ref_branch.startswith(AGENT_BRANCH_PREFIX) or ref_branch.startswith(QUEUE_BRANCH_PREFIX)
        ):
            continue
        registered = entry.get("worktree")
        if not registered:
            continue
        item = slot(Path(registered))
        item["branch"] = ref_branch

    rows: list[WorktreeRow] = []
    for path, item in slots.items():
        raw_branch = item["branch"]
        branch: str | None = raw_branch if isinstance(raw_branch, str) else None
        raw_name = item["name"]
        name = raw_name if isinstance(raw_name, str) else None
        if branch is not None and branch.startswith(AGENT_BRANCH_PREFIX):
            dispatch_id = branch[len(AGENT_BRANCH_PREFIX) :] or name or branch
        elif branch is not None:
            dispatch_id = branch
        else:
            dispatch_id = name or Path(path).name

        metadata = _workspace_for(env, dispatch_id)
        if branch is None and metadata is not None:
            recorded_branch = metadata.get("branch")
            branch = recorded_branch if isinstance(recorded_branch, str) else None
        if branch is None:
            branch = f"{AGENT_BRANCH_PREFIX}{dispatch_id}"

        owned = False
        if metadata is not None:
            owned = (
                metadata.get("ownerDispatchId") == dispatch_id
                and metadata.get("branch") == branch
                and metadata.get("branch") == f"{AGENT_BRANCH_PREFIX}{metadata.get('dispatchId')}"
                and Path(str(metadata.get("path"))).resolve() == Path(path)
            )

        if branch.startswith(QUEUE_BRANCH_PREFIX):
            kind = "integration"
        elif branch.startswith(AGENT_BRANCH_PREFIX):
            kind = "dispatch" if owned else "foreign"
        else:
            kind = "foreign"

        present = Path(path).is_dir()
        changed = _changed_count(Path(path)) if present else None
        task_record = tasks.get(dispatch_id)
        task_id = task_record.get("id") if task_record is not None else None
        merged_sha: list[str] = []
        run_sha = _recorded_delivery_sha(env, dispatch_id)
        if run_sha is not None:
            merged_sha.append(run_sha)
        queue_sha = task_record.get("deliverySha") if task_record is not None else None
        if isinstance(queue_sha, str) and _SHA.fullmatch(queue_sha) is not None:
            merged_sha.append(queue_sha)
        merged = bool(
            head is not None and any(_is_ancestor(work_tree, sha, head) for sha in merged_sha)
        )

        rows.append(
            WorktreeRow(
                id=dispatch_id,
                kind=kind,
                state=_run_state(env, dispatch_id),
                task=task_id if isinstance(task_id, str) else None,
                branch=branch,
                path=path,
                changed=changed,
                present=present,
                owned=owned,
                merged=merged,
            )
        )

    rows.sort(key=lambda row: (row.id, row.path))
    return rows


def render(rows: list[WorktreeRow]) -> str:
    """Render the fixed-order text table, or ``no worktrees`` when empty."""
    if not rows:
        return "no worktrees"
    headers = ("ID", "STATE", "TASK", "CHANGED", "MERGED")
    body: list[tuple[str, ...]] = []
    for row in rows:
        suffix = " (foreign)" if row.kind == "foreign" else ""
        if row.changed:
            suffix += f" [{row.changed}]"
        body.append(
            (
                f"{row.id}{suffix}",
                row.state or "-",
                row.task or "-",
                "-" if row.changed is None else str(row.changed),
                "yes" if row.merged else "no",
                row.path if row.present else "(missing)",
            )
        )
    widths = [
        max(len(headers[index]), *(len(cells[index]) for cells in body))
        for index in range(len(headers))
    ]
    lines = [
        "  ".join(headers[index].ljust(widths[index]) for index in range(len(headers))) + "  PATH"
    ]
    for cells in body:
        lines.append(
            "  ".join(cells[index].ljust(widths[index]) for index in range(len(headers)))
            + f"  {cells[-1]}"
        )
    return "\n".join(lines)


__all__ = ["WorktreeReportError", "WorktreeRow", "collect", "render"]
