"""`pitwall agents runs deliver`, `merge` and `evidence` (plan Task 12).

The commands are exercised through the real CLI in a temp repository, so the
exit codes, the printed lines and the evidence they leave behind are the
contract a controller sees.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from pitwall.agents.delivery import deliver
from pitwall.agents.evidence import EvidenceStore
from pitwall.agents.merge import ensure_integration
from pitwall.agents.queue_store import QueueStore, queue_directory
from pitwall.agents.workspace import prepare_isolated_worktree
from tests.agents.shim_test_support import PITWALL

ROOT = Path(__file__).resolve().parents[2]
DISPATCH_ID = "11111111-1111-4111-8111-111111111111"
GREEN = "raise SystemExit(0)"
READ_SECRET = (
    "import pathlib, sys\n"
    "sys.stdout.write(pathlib.Path('secret.txt').read_text(encoding='utf-8'))\n"
    "raise SystemExit(7)\n"
)
OUTPUT_SENTINEL = "GATE_OUTPUT_MUST_NOT_BE_PRINTED"


def git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, check=False)


class RunsDeliveryCliTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory()
        self.root = Path(self._temp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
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

    def _set_gates(self, quick: list[list[str]]) -> None:
        QueueStore(self.env, self.repo).set_config("gates", {"quick": quick})

    def _worktree(self) -> Path:
        metadata = prepare_isolated_worktree(self.env, DISPATCH_ID, self.repo)
        return Path(metadata.path)

    def test_deliver_prints_sha_and_green(self) -> None:
        worktree = self._worktree()
        (worktree / "change.txt").write_text("change\n", encoding="utf-8")
        self._set_gates([[sys.executable, "-c", GREEN]])

        result = self._cli("runs", "deliver", DISPATCH_ID)

        self.assertEqual(0, result.returncode, result.stderr)
        lines = [line for line in result.stdout.splitlines() if line]
        self.assertEqual(1, len(lines), result.stdout)
        match = re.fullmatch(r"sha=([0-9a-f]{40}) gates=green", lines[0])
        self.assertIsNotNone(match, lines[0])
        sha = match.group(1)
        head = git(worktree, "rev-parse", "HEAD").stdout.strip()
        self.assertEqual(sha, head)
        self.assertEqual("change\n", (worktree / "change.txt").read_text(encoding="utf-8"))

        store = EvidenceStore(queue_directory(self.env, self.repo))
        entry = store.latest(sha, "quick")
        self.assertIsNotNone(entry)
        self.assertTrue(entry.green)
        self.assertEqual(DISPATCH_ID, entry.task_id)
        self.assertEqual(DISPATCH_ID, entry.dispatch_id)
        self.assertEqual(0, entry.round)

    def test_merge_without_evidence_exits_1(self) -> None:
        worktree = self._worktree()
        (worktree / "change.txt").write_text("change\n", encoding="utf-8")
        delivery = deliver(self.env, DISPATCH_ID)
        self.assertIsNotNone(delivery.sha)
        base = git(self.repo, "rev-parse", "HEAD").stdout.strip()
        ensure_integration(self.env, self.repo, queue_id="crash-merge", base_sha=base)
        self._set_gates([[sys.executable, "-c", GREEN]])

        result = self._cli("runs", "merge", DISPATCH_ID, "--queue-id", "crash-merge")

        self.assertEqual(1, result.returncode, result.stdout + result.stderr)
        self.assertIn("status=refused", result.stdout)

    def test_evidence_lists_entries_for_sha(self) -> None:
        worktree = self._worktree()
        (worktree / "change.txt").write_text("first\n", encoding="utf-8")
        self._set_gates([[sys.executable, "-c", GREEN]])
        first = self._cli("runs", "deliver", DISPATCH_ID)
        self.assertEqual(0, first.returncode, first.stderr)
        first_sha = re.search(r"sha=([0-9a-f]{40})", first.stdout)
        self.assertIsNotNone(first_sha)

        (worktree / "secret.txt").write_text(OUTPUT_SENTINEL, encoding="utf-8")
        self._set_gates([[sys.executable, "-c", READ_SECRET]])
        second = self._cli("runs", "deliver", DISPATCH_ID)
        self.assertEqual(1, second.returncode, second.stdout + second.stderr)
        second_sha = re.search(r"sha=([0-9a-f]{40})", second.stdout)
        self.assertIsNotNone(second_sha)
        self.assertNotEqual(first_sha.group(1), second_sha.group(1))

        green = self._cli("runs", "evidence", first_sha.group(1))
        self.assertEqual(0, green.returncode, green.stderr)
        self.assertIn(f"sha={first_sha.group(1)}", green.stdout)
        self.assertIn("kind=quick", green.stdout)
        self.assertIn("green=true", green.stdout)
        self.assertIn("tampered=false", green.stdout)
        self.assertIn("round=0", green.stdout)

        red = self._cli("runs", "evidence", second_sha.group(1))
        self.assertEqual(0, red.returncode, red.stderr)
        self.assertIn(f"sha={second_sha.group(1)}", red.stdout)
        self.assertIn("green=false", red.stdout)
        self.assertIn("exit=7", red.stdout)
        self.assertIn("secret.txt", red.stdout)  # the failing command's argv, not its output
        self.assertNotIn(OUTPUT_SENTINEL, red.stdout)

        missing = self._cli("runs", "evidence", "0" * 40)
        self.assertEqual(1, missing.returncode)
        self.assertIn("no evidence for", missing.stdout)

        # The printed evidence is the validated store document, not ad-hoc text.
        document = json.loads(
            (queue_directory(self.env, self.repo) / "gate-evidence.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(2, len(document["entries"]))


if __name__ == "__main__":
    unittest.main()
