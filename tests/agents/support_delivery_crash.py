"""Subprocess drivers for the Task 12 crash tests.

The tests run these with ``python -m tests.agents.support_delivery_crash ...`` so
a SIGKILL can end the real CLI or scheduler process group in the middle of a
step. Each driver changes into the repository the test passes and calls the
same functions the operator runs.
"""

from __future__ import annotations

import os
import sys
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any


def _deliver(repo: Path, dispatch_id: str) -> int:
    from pitwall.agents.cli import main
    from pitwall.agents.workspace import (
        WorkspaceError,
        load_worktree_metadata,
        prepare_isolated_worktree,
    )

    env = dict(os.environ)
    try:
        metadata = load_worktree_metadata(env, dispatch_id)
    except WorkspaceError:
        metadata = prepare_isolated_worktree(env, dispatch_id, repo)
    worktree = Path(metadata.path)
    change = worktree / "change.txt"
    if not change.exists():
        change.write_text("change\n", encoding="utf-8")
    os.chdir(repo)
    return main(["runs", "deliver", dispatch_id])


def _merge(repo: Path, dispatch_id: str, queue_id: str, *, resume: bool) -> int:
    from pitwall.agents.cli import main

    os.chdir(repo)
    argv = ["runs", "merge", dispatch_id, "--queue-id", queue_id]
    if resume:
        argv.append("--resume")
    return main(argv)


def _workflow(
    repo: Path,
    workflow_path: Path,
    marker: Path,
) -> int:
    from pitwall.agents.scheduler import run_workflow
    from tests.agents.test_scheduler_delivery import DeliveryRunner
    from tests.agents.test_workflow import make_registry

    def initial(
        runner: Any,
        task_id: str,
        task_value: Mapping[str, Any],
        dispatch_id: str,
        worktree: Path,
        workflow_id: str,
        index: int,
    ) -> None:
        (worktree / "changes.txt").write_text("initial\n", encoding="utf-8")

    def fix(
        runner: Any,
        task_id: str,
        task_value: Mapping[str, Any],
        dispatch_id: str,
        worktree: Path,
        workflow_id: str,
        index: int,
    ) -> None:
        marker.write_text("fix-round\n", encoding="utf-8")
        time.sleep(120)
        (worktree / "ok.txt").write_text("ok\n", encoding="utf-8")

    env = dict(os.environ)
    runner = DeliveryRunner(env, repo, {"a": [initial, fix]})
    run_workflow(
        workflow_path,
        host="copilot",
        repo_root=repo,
        env=env,
        registry=make_registry(),
        runner=runner,
    )
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        raise SystemExit("usage: support_delivery_crash <deliver|merge|workflow> ...")
    command, rest = args[0], args[1:]
    if command == "deliver":
        return _deliver(Path(rest[0]), rest[1])
    if command == "merge":
        return _merge(Path(rest[0]), rest[1], rest[2], resume="--resume" in rest)
    if command == "workflow":
        return _workflow(Path(rest[0]), Path(rest[1]), Path(rest[2]))
    raise SystemExit(f"unknown command {command!r}")


if __name__ == "__main__":
    raise SystemExit(main())
