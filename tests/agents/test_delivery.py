"""Delivery-commit tests for isolated dispatch worktrees."""

from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
import uuid
from pathlib import Path

from pitwall.agents.delivery import Delivery, deliver
from pitwall.agents.workspace import WorkspaceError, prepare_isolated_worktree

DELIVERY_AUTHOR = ("pitwall-queue", "queue@pitwall.invalid")


class TemporaryRepository:
    def __init__(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(prefix="pitwall-agents-delivery-")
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
        self.git("config", "user.name", "Workspace Tests")
        (self.repo / ".gitignore").write_text("ignored.txt\nignored-dir/\n", encoding="utf-8")
        (self.repo / "shared.txt").write_text("base\n", encoding="utf-8")
        (self.repo / "committed.txt").write_text("base commit\n", encoding="utf-8")
        (self.repo / "rename-me.txt").write_text("rename me\n", encoding="utf-8")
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

    def worktree(self) -> tuple[str, Path]:
        dispatch_id = self.dispatch_id()
        metadata = prepare_isolated_worktree(self.env, dispatch_id, self.repo)
        return dispatch_id, Path(metadata.path)

    def head(self, worktree: Path) -> str:
        return self.git("rev-parse", "HEAD", cwd=worktree).stdout.decode().strip()

    def commit_paths(self, worktree: Path, sha: str) -> set[str]:
        output = self.git("diff-tree", "--no-commit-id", "--name-only", "-r", sha, cwd=worktree)
        return set(output.stdout.decode().splitlines())

    def commit_subjects(self, worktree: Path, base_sha: str) -> list[str]:
        output = self.git(
            "log", "--reverse", "--format=%s", f"{base_sha}..HEAD", cwd=worktree
        ).stdout.decode()
        return [line for line in output.splitlines() if line]


class DeliveryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fixture = TemporaryRepository()

    def tearDown(self) -> None:
        self.fixture.close()

    def test_foreign_checkout_cannot_be_staged(self) -> None:
        dispatch_id, worktree = self.fixture.worktree()
        self.fixture.git("switch", "-c", "unrelated", cwd=worktree)
        draft = worktree / "draft"
        draft.write_text("keep")
        with self.assertRaises(WorkspaceError):
            deliver(self.fixture.env, dispatch_id)
        self.assertEqual("keep", draft.read_text())
        self.assertFalse(self.fixture.git("diff", "--cached", "--name-only", cwd=worktree).stdout)

    def test_new_modified_deleted_renamed_files_are_in_the_commit(self) -> None:
        dispatch_id, worktree = self.fixture.worktree()
        (worktree / "new.txt").write_text("new file\n", encoding="utf-8")
        (worktree / "shared.txt").write_text("modified\n", encoding="utf-8")
        (worktree / "committed.txt").unlink()
        os.rename(worktree / "rename-me.txt", worktree / "renamed.txt")

        delivery = deliver(self.fixture.env, dispatch_id)

        self.assertIsInstance(delivery, Delivery)
        self.assertIsNotNone(delivery.sha)
        assert delivery.sha is not None
        self.assertEqual(dispatch_id, delivery.dispatch_id)
        self.assertEqual(f"pitwall-agents/{dispatch_id}", delivery.branch)
        self.assertEqual(self.fixture.head(worktree), delivery.sha)

        tree = self.fixture.git("ls-tree", "-r", "--name-only", delivery.sha, cwd=worktree)
        names = set(tree.stdout.decode().splitlines())
        self.assertIn("new.txt", names)
        self.assertIn("shared.txt", names)
        self.assertIn("renamed.txt", names)
        self.assertNotIn("committed.txt", names)
        self.assertNotIn("rename-me.txt", names)

        self.assertEqual(
            {
                "new.txt",
                "shared.txt",
                "committed.txt",
                "rename-me.txt",
                "renamed.txt",
            },
            set(delivery.changed_paths),
        )

    def test_binary_file_is_in_the_commit(self) -> None:
        dispatch_id, worktree = self.fixture.worktree()
        payload = b"\x00\x01\x02binary\xff\n"
        (worktree / "binary.bin").write_bytes(payload)

        delivery = deliver(self.fixture.env, dispatch_id)

        self.assertIsNotNone(delivery.sha)
        assert delivery.sha is not None
        self.assertIn("binary.bin", delivery.changed_paths)
        stored = self.fixture.git("cat-file", "blob", f"{delivery.sha}:binary.bin", cwd=worktree)
        self.assertEqual(payload, stored.stdout)

    def test_gitignored_file_is_not_committed(self) -> None:
        dispatch_id, worktree = self.fixture.worktree()
        (worktree / "ignored.txt").write_text("ignored\n", encoding="utf-8")
        (worktree / "ignored-dir").mkdir()
        (worktree / "ignored-dir" / "nested.txt").write_text("nested\n", encoding="utf-8")
        (worktree / "shared.txt").write_text("tracked change\n", encoding="utf-8")

        delivery = deliver(self.fixture.env, dispatch_id)

        self.assertIsNotNone(delivery.sha)
        assert delivery.sha is not None
        self.assertNotIn("ignored.txt", delivery.changed_paths)
        self.assertNotIn("ignored-dir/nested.txt", delivery.changed_paths)
        ignored = self.fixture.git(
            "cat-file", "-e", f"{delivery.sha}:ignored.txt", cwd=worktree, check=False
        )
        self.assertNotEqual(0, ignored.returncode)
        nested = self.fixture.git(
            "cat-file", "-e", f"{delivery.sha}:ignored-dir/nested.txt", cwd=worktree, check=False
        )
        self.assertNotEqual(0, nested.returncode)

    def test_no_changes_returns_sha_none(self) -> None:
        dispatch_id, worktree = self.fixture.worktree()
        before = self.fixture.head(worktree)

        delivery = deliver(self.fixture.env, dispatch_id)

        self.assertIsNone(delivery.sha)
        self.assertEqual((), delivery.changed_paths)
        self.assertEqual(f"pitwall-agents/{dispatch_id}", delivery.branch)
        self.assertEqual(before, self.fixture.head(worktree))

    def test_deliver_twice_without_new_changes_is_idempotent(self) -> None:
        dispatch_id, worktree = self.fixture.worktree()
        (worktree / "new.txt").write_text("new file\n", encoding="utf-8")
        base = self.fixture.head(worktree)

        first = deliver(self.fixture.env, dispatch_id)
        self.assertIsNotNone(first.sha)
        after_first = self.fixture.head(worktree)
        self.assertEqual(
            [f"pitwall: deliver {dispatch_id}"], self.fixture.commit_subjects(worktree, base)
        )

        second = deliver(self.fixture.env, dispatch_id)

        self.assertEqual(first.sha, second.sha)
        self.assertEqual(after_first, self.fixture.head(worktree))
        self.assertEqual(
            1,
            len(self.fixture.commit_subjects(worktree, base)),
            "second delivery must not add a commit",
        )

    def test_executor_commit_is_kept_and_remaining_changes_added(self) -> None:
        dispatch_id, worktree = self.fixture.worktree()
        base = self.fixture.head(worktree)
        (worktree / "executor.txt").write_text("executor work\n", encoding="utf-8")
        self.fixture.git("add", "executor.txt", cwd=worktree)
        self.fixture.git("commit", "-q", "-m", "executor work", cwd=worktree)
        executor_sha = self.fixture.head(worktree)
        (worktree / "extra.txt").write_text("left uncommitted\n", encoding="utf-8")

        delivery = deliver(self.fixture.env, dispatch_id)

        self.assertEqual(self.fixture.head(worktree), delivery.sha)
        self.assertNotEqual(executor_sha, delivery.sha)
        self.assertEqual(
            ["executor work", f"pitwall: deliver {dispatch_id}"],
            self.fixture.commit_subjects(worktree, base),
        )
        assert delivery.sha is not None
        self.assertIn("extra.txt", self.fixture.commit_paths(worktree, delivery.sha))
        tree = self.fixture.git("ls-tree", "-r", "--name-only", delivery.sha, cwd=worktree)
        names = set(tree.stdout.decode().splitlines())
        self.assertIn("executor.txt", names)
        self.assertIn("extra.txt", names)
        self.assertIn("extra.txt", delivery.changed_paths)

    def test_executor_made_hooks_do_not_run(self) -> None:
        dispatch_id, worktree = self.fixture.worktree()
        marker = self.fixture.root / "hook-ran"
        hooks_dir = Path(self.fixture.git("rev-parse", "--git-common-dir").stdout.decode().strip())
        if not hooks_dir.is_absolute():
            hooks_dir = self.fixture.repo / hooks_dir
        hooks_dir = hooks_dir / "hooks"
        hooks_dir.mkdir(parents=True, exist_ok=True)
        hook = hooks_dir / "pre-commit"
        hook.write_text(f"#!/bin/sh\ntouch {marker}\nexit 1\n", encoding="utf-8")
        hook.chmod(0o755)
        (worktree / "new.txt").write_text("new file\n", encoding="utf-8")

        delivery = deliver(self.fixture.env, dispatch_id)

        self.assertIsNotNone(delivery.sha)
        self.assertFalse(marker.exists(), "pre-commit hook must not run for the delivery commit")
        assert delivery.sha is not None
        self.assertIn("new.txt", self.fixture.commit_paths(worktree, delivery.sha))


if __name__ == "__main__":
    unittest.main()
