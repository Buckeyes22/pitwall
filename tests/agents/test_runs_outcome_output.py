"""``runs merge`` / ``runs land`` outcome detail and the pinned base (C01, C03, C08).

Driven through the real CLI in a temp repository, the way
``test_runs_delivery_cli.py`` does, so the stdout/stderr split, the exit codes and
the refs the commands leave behind are the contract.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from pitwall.agents.merge import ensure_integration, integration_branch_name
from pitwall.agents.queue_store import QueueStore, queue_directory
from pitwall.agents.workspace import prepare_isolated_worktree
from tests.agents.shim_test_support import PITWALL

DISPATCH_ID = "11111111-1111-4111-8111-111111111111"
QUEUE_ID = "queue-1"
GREEN = "raise SystemExit(0)"


def git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, check=False)


def rev(repo: Path, ref: str) -> str:
    return git(repo, "rev-parse", ref).stdout.strip()


class RunsOutcomeOutputTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory()
        self.root = Path(self._temp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main", str(self.repo)], check=True)
        subprocess.run(
            ["git", "-C", str(self.repo), "config", "user.email", "test@example.com"], check=True
        )
        subprocess.run(["git", "-C", str(self.repo), "config", "user.name", "Test"], check=True)
        (self.repo / "seed.txt").write_text("seed\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.repo), "add", "seed.txt"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "commit", "-qm", "seed"], check=True)
        self.env = {
            "HOME": str(self.root / "home"),
            "PITWALL_AGENTS_STATE_HOME": str(self.root / "state" / "agents"),
            "PYTHONPYCACHEPREFIX": str(self.root / "pycache"),
            "PATH": os.environ.get("PATH", ""),
        }
        QueueStore(self.env, self.repo).set_config(
            "gates", {"quick": [[sys.executable, "-c", GREEN]]}
        )
        self.base_sha = rev(self.repo, "main")

    def tearDown(self) -> None:
        self._temp.cleanup()

    def _cli(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(PITWALL), "agents", *args],
            cwd=self.repo,
            capture_output=True,
            text=True,
            env=self.env,
            check=False,
            timeout=120,
        )

    def _queue_dir(self) -> Path:
        return queue_directory(self.env, self.repo)

    def _write_run(self, document: object) -> Path:
        path = self._queue_dir() / "run.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            document if isinstance(document, str) else json.dumps(document), encoding="utf-8"
        )
        return path

    def _deliver_and_ensure(self) -> str:
        """Deliver one task through the CLI and create the integration branch."""

        worktree = Path(prepare_isolated_worktree(self.env, DISPATCH_ID, self.repo).path)
        (worktree / "change.txt").write_text("change\n", encoding="utf-8")
        delivered = self._cli("runs", "deliver", DISPATCH_ID)
        self.assertEqual(0, delivered.returncode, delivered.stdout + delivered.stderr)
        ensure_integration(self.env, self.repo, queue_id=QUEUE_ID, base_sha=self.base_sha)
        return self.base_sha

    def _prepare_integration(self) -> str:
        """Deliver one task and merge it, returning the integration tip."""

        self._deliver_and_ensure()
        merged = self._cli("runs", "merge", DISPATCH_ID, "--queue-id", QUEUE_ID)
        self.assertEqual(0, merged.returncode, merged.stdout + merged.stderr)
        return rev(self.repo, integration_branch_name(QUEUE_ID))

    def test_land_refuses_off_the_pinned_branch_and_moves_nothing(self) -> None:
        tip = self._prepare_integration()
        git(self.repo, "branch", "develop", self.base_sha)
        self._write_run({"queueId": QUEUE_ID, "baseSha": self.base_sha, "baseBranch": "develop"})
        before = {ref: rev(self.repo, ref) for ref in ("main", "develop", "pitwall-queue/queue-1")}

        result = self._cli("runs", "land", "--queue-id", QUEUE_ID)

        self.assertEqual(1, result.returncode, result.stdout + result.stderr)
        first = result.stdout.splitlines()[0]
        self.assertTrue(first.startswith("status=refused"), result.stdout)
        self.assertIn("not on develop", result.stderr)
        after = {ref: rev(self.repo, ref) for ref in before}
        self.assertEqual(before, after)
        self.assertEqual(tip, after["pitwall-queue/queue-1"])

    def test_land_on_the_pinned_branch_lands_and_prints_the_detail(self) -> None:
        tip = self._prepare_integration()
        git(self.repo, "branch", "develop", self.base_sha)
        git(self.repo, "checkout", "-q", "develop")
        self._write_run({"queueId": QUEUE_ID, "baseSha": self.base_sha, "baseBranch": "develop"})

        result = self._cli("runs", "land", "--queue-id", QUEUE_ID)

        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        lines = result.stdout.splitlines()
        self.assertTrue(lines[0].startswith("status=landed"), result.stdout)
        self.assertGreater(len(lines), 1, result.stdout)
        self.assertTrue(any(tip in line for line in lines), result.stdout)
        self.assertEqual(tip, rev(self.repo, "develop"))
        self.assertEqual(self.base_sha, rev(self.repo, "main"))

    def test_land_without_a_pin_lands_on_the_checkout(self) -> None:
        tip = self._prepare_integration()
        self._write_run({"queueId": QUEUE_ID, "baseSha": self.base_sha})

        result = self._cli("runs", "land", "--queue-id", QUEUE_ID)

        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        self.assertTrue(result.stdout.splitlines()[0].startswith("status=landed"), result.stdout)
        self.assertEqual(tip, rev(self.repo, "main"))

    def test_land_with_a_corrupt_run_record_reports_the_path_and_moves_nothing(self) -> None:
        self._prepare_integration()
        path = self._write_run("{not json")
        before = {ref: rev(self.repo, ref) for ref in ("main", "pitwall-queue/queue-1")}

        result = self._cli("runs", "land", "--queue-id", QUEUE_ID)

        self.assertEqual(1, result.returncode, result.stdout + result.stderr)
        self.assertIn(str(path), result.stderr)
        after = {ref: rev(self.repo, ref) for ref in before}
        self.assertEqual(before, after)

    def test_json_prints_one_object_for_land_and_merge(self) -> None:
        self._deliver_and_ensure()
        merged = self._cli("runs", "merge", DISPATCH_ID, "--queue-id", QUEUE_ID, "--json")
        self.assertEqual(0, merged.returncode, merged.stdout + merged.stderr)
        lines = merged.stdout.strip().splitlines()
        self.assertEqual(1, len(lines), merged.stdout)
        document = json.loads(lines[0])
        self.assertEqual({"status", "tipSha", "detail"}, set(document))
        self.assertNotIn("hint", document)
        self.assertEqual("merged", document["status"])
        self.assertIsInstance(document["detail"], str)
        tip = rev(self.repo, integration_branch_name(QUEUE_ID))
        self.assertEqual(tip, document["tipSha"])

        git(self.repo, "branch", "develop", self.base_sha)
        self._write_run({"queueId": QUEUE_ID, "baseSha": self.base_sha, "baseBranch": "develop"})
        refused = self._cli("runs", "land", "--queue-id", QUEUE_ID, "--json")
        self.assertEqual(1, refused.returncode, refused.stdout + refused.stderr)
        lines = refused.stdout.strip().splitlines()
        self.assertEqual(1, len(lines), refused.stdout)
        document = json.loads(lines[0])
        self.assertEqual({"status", "baseSha", "detail", "hint"}, set(document))
        self.assertEqual("refused", document["status"])
        self.assertIn("not on develop", document["detail"])
        self.assertEqual(self.base_sha, document["baseSha"])
        hint = document["hint"]
        self.assertIsInstance(hint, str)
        self.assertTrue(hint, "the off-branch refusal names the checkout command")
        self.assertIn("git -C", hint)
        self.assertIn("develop", hint)

    def test_json_refused_merge_carries_the_hint_its_refusal_site_sets(self) -> None:
        # JSON carries "hint" only when the outcome has one. The busy-integration
        # precheck refusal does set one, so the exact key set includes it.
        self._deliver_and_ensure()
        integration = ensure_integration(
            self.env, self.repo, queue_id=QUEUE_ID, base_sha=self.base_sha
        )
        git(integration.path, "bisect", "start")
        try:
            refused = self._cli("runs", "merge", DISPATCH_ID, "--queue-id", QUEUE_ID, "--json")
        finally:
            git(integration.path, "bisect", "reset")
        self.assertEqual(1, refused.returncode, refused.stdout + refused.stderr)
        lines = refused.stdout.strip().splitlines()
        self.assertEqual(1, len(lines), refused.stdout)
        document = json.loads(lines[0])
        self.assertEqual({"status", "tipSha", "detail", "hint"}, set(document))
        self.assertEqual("refused", document["status"])
        self.assertIn("bisect", document["detail"])
        self.assertEqual(f"git -C {integration.path} bisect reset", document["hint"])

    def test_cleanup_help_describes_the_worktree_rule(self) -> None:
        result = self._cli("runs", "cleanup", "--help")

        self.assertEqual(0, result.returncode, result.stderr)
        self.assertIn("kept", result.stdout)
        self.assertIn("runs discard", result.stdout)


if __name__ == "__main__":
    unittest.main()
