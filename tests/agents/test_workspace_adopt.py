"""Adopt capability for isolated worktrees owned by a previous dispatch."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
import uuid
from pathlib import Path

from pitwall.agents.dispatch import _strip_routing_args
from pitwall.agents.errors import UsageError
from pitwall.agents.run_store import RunStore
from pitwall.agents.workspace import (
    OwnershipError,
    WorkspaceRequest,
    adopt_worktree,
    apply_run,
    capture_changes,
    discard_run,
    load_worktree_metadata,
    prepare_isolated_worktree,
    resolve_workspace,
)
from tests.agents.shim_test_support import SHIMS, ShimSandbox


class TemporaryRepository:
    """A clean git repository plus an isolated agents state root."""

    def __init__(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(prefix="pitwall-agents-adopt-")
        self.root = Path(self.temporary.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.state = self.root / "state"
        self.home = self.root / "home"
        self.home.mkdir()
        self.env = dict(os.environ)
        self.env.update({"HOME": str(self.home), "PITWALL_AGENTS_STATE_HOME": str(self.state)})
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.email", "tests@example.com")
        self.git("config", "user.name", "Adopt Tests")
        (self.repo / "shared.txt").write_text("base\n", encoding="utf-8")
        self.git("add", ".")
        self.git("commit", "-q", "-m", "initial")

    def close(self) -> None:
        self.temporary.cleanup()

    def git(
        self, *args: str, cwd: Path | None = None, check: bool = True
    ) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(
            ["git", *args],
            cwd=cwd or self.repo,
            env=self.env,
            capture_output=True,
            check=check,
        )

    def dispatch_id(self) -> str:
        return str(uuid.uuid4())

    def terminal_result(self, dispatch_id: str, status: str = "succeeded") -> Path:
        store = RunStore.create(self.env, dispatch_id)
        store.write_json(
            "result.json",
            {
                "schemaVersion": 1,
                "dispatchId": dispatch_id,
                "status": status,
                "integration": {"status": "not_applied", "appliedAt": None, "target": None},
            },
        )
        return store.artifact("result.json")


class AdoptWorktreeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fixture = TemporaryRepository()

    def tearDown(self) -> None:
        self.fixture.close()

    def test_adopt_moves_owner_and_keeps_branch_and_path(self) -> None:
        old = self.fixture.dispatch_id()
        new = self.fixture.dispatch_id()
        original = prepare_isolated_worktree(self.fixture.env, old, self.fixture.repo)

        adopted = adopt_worktree(self.fixture.env, from_dispatch_id=old, to_dispatch_id=new)

        self.assertEqual(old, adopted.dispatchId)
        self.assertEqual(new, adopted.ownerDispatchId)
        self.assertEqual(original.branch, adopted.branch)
        self.assertEqual(original.path, adopted.path)
        record = json.loads(
            RunStore.create(self.fixture.env, new)
            .artifact("workspace.json")
            .read_text(encoding="utf-8")
        )
        self.assertEqual(old, record["dispatchId"])
        self.assertEqual(new, record["ownerDispatchId"])
        self.assertEqual(new, load_worktree_metadata(self.fixture.env, new).ownerDispatchId)

    def test_adopt_by_non_owner_raises_ownership_error(self) -> None:
        owner = self.fixture.dispatch_id()
        prepare_isolated_worktree(self.fixture.env, owner, self.fixture.repo)

        with self.assertRaises(OwnershipError):
            adopt_worktree(
                self.fixture.env,
                from_dispatch_id=self.fixture.dispatch_id(),
                to_dispatch_id=self.fixture.dispatch_id(),
            )

    def test_apply_and_discard_use_new_owner(self) -> None:
        old = self.fixture.dispatch_id()
        new = self.fixture.dispatch_id()
        metadata = prepare_isolated_worktree(self.fixture.env, old, self.fixture.repo)
        adopt_worktree(self.fixture.env, from_dispatch_id=old, to_dispatch_id=new)
        worktree = Path(metadata.path)
        (worktree / "shared.txt").write_text("new owner edit\n", encoding="utf-8")
        self.fixture.terminal_result(new)
        capture_changes(self.fixture.env, new)

        with self.assertRaises(OwnershipError):
            apply_run(self.fixture.env, old, self.fixture.repo)
        with self.assertRaises(OwnershipError):
            discard_run(self.fixture.env, old, yes=True)

        outcome = apply_run(self.fixture.env, new, self.fixture.repo)
        self.assertEqual("applied", outcome.status)
        self.assertEqual(
            "new owner edit\n", (self.fixture.repo / "shared.txt").read_text(encoding="utf-8")
        )

        discard_run(self.fixture.env, new, yes=True)
        self.assertFalse(worktree.exists())
        self.assertNotIn(
            metadata.branch,
            self.fixture.git("branch", "--format=%(refname:short)").stdout.decode(),
        )

    def test_adopt_unknown_dispatch_raises(self) -> None:
        with self.assertRaises(OwnershipError):
            adopt_worktree(
                self.fixture.env,
                from_dispatch_id=self.fixture.dispatch_id(),
                to_dispatch_id=self.fixture.dispatch_id(),
            )

    def test_routing_adopt_flag_parsed(self) -> None:
        adopted = self.fixture.dispatch_id()
        forwarded, options = _strip_routing_args(["/prompt.md", "--routing-adopt", adopted])
        self.assertEqual(["/prompt.md"], forwarded)
        self.assertEqual(adopted, options.adopt)
        self.assertEqual("isolated", options.workspace)

        forwarded, options = _strip_routing_args(["/prompt.md", f"--routing-adopt={adopted}"])
        self.assertEqual(["/prompt.md"], forwarded)
        self.assertEqual(adopted, options.adopt)

        with self.assertRaises(UsageError):
            _strip_routing_args(["/prompt.md", "--routing-adopt"])


class AdoptResolutionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.sandbox = ShimSandbox()
        self.repo = self.sandbox.root / "repository"
        self.repo.mkdir()
        self.state = self.sandbox.state / "pitwall" / "agents"
        self.env = self.sandbox.environment()
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.email", "tests@example.com")
        self.git("config", "user.name", "Adopt Tests")
        (self.repo / "base.txt").write_text("base\n", encoding="utf-8")
        self.git("add", "base.txt")
        self.git("commit", "-q", "-m", "initial")

    def tearDown(self) -> None:
        self.sandbox.cleanup()

    def git(self, *args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(
            ["git", *args], cwd=cwd or self.repo, env=self.env, capture_output=True, check=True
        )

    def test_resolve_workspace_with_adopt_returns_existing_path_and_does_not_create_branch(
        self,
    ) -> None:
        self.sandbox.install_harness("codex")
        prompt = self.sandbox.prompt()
        old = str(uuid.uuid4())
        original = prepare_isolated_worktree(self.env, old, self.repo)
        self.assertEqual("isolated", resolve_workspace(WorkspaceRequest("isolated", adopt=old)))

        dispatched = subprocess.run(
            [
                "/bin/bash",
                str(SHIMS["codex"]),
                str(prompt),
                "--routing-adopt",
                old,
            ],
            cwd=self.repo,
            capture_output=True,
            env=self.env,
            check=False,
        )

        self.assertEqual(0, dispatched.returncode, dispatched.stderr.decode(errors="replace"))
        runs = [path for path in self.sandbox.run_directories() if path.name != old]
        self.assertEqual(1, len(runs))
        new = runs[0].name
        result = json.loads((runs[0] / "result.json").read_text(encoding="utf-8"))
        self.assertEqual("isolated", result["workspace"]["mode"])
        self.assertEqual(original.path, result["workspace"]["path"])
        branches = self.git("branch", "--format=%(refname:short)").stdout.decode().split()
        self.assertIn(original.branch, branches)
        self.assertNotIn(f"pitwall-agents/{new}", branches)
        adopted_record = load_worktree_metadata(self.env, new)
        self.assertEqual(old, adopted_record.dispatchId)
        self.assertEqual(new, adopted_record.ownerDispatchId)


if __name__ == "__main__":
    unittest.main()
