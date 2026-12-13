"""Crash tests for delivery, merge resume and fix-round resume (plan Task 12).

Every case starts a real subprocess, waits for a marker the step leaves behind,
then SIGKILLs the whole process group. The assertions read what survived on
disk, never what the dead process would have reported.
"""

from __future__ import annotations

import contextlib
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

from pitwall.agents.evidence import EvidenceStore
from pitwall.agents.merge import ensure_integration
from pitwall.agents.queue_store import QueueStore, queue_directory
from pitwall.agents.run_store import state_root
from pitwall.agents.scheduler import resume_workflow
from pitwall.agents.workspace import load_worktree_metadata, prepare_isolated_worktree
from tests.agents.test_scheduler_delivery import OK_GATE, DeliveryRunner
from tests.agents.test_workflow import make_registry

ROOT = Path(__file__).resolve().parents[2]
DRIVER = [sys.executable, "-m", "tests.agents.support_delivery_crash"]


def git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, check=False)


def run_driver(env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [*DRIVER, *args],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
        start_new_session=True,
    )


class CrashFixture(unittest.TestCase):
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
        self._processes: list[subprocess.Popen[str]] = []

    def tearDown(self) -> None:
        for process in self._processes:
            self._kill_group(process)
        self._temp.cleanup()

    def _spawn(self, *args: str) -> subprocess.Popen[str]:
        process = subprocess.Popen(
            [*DRIVER, *args],
            cwd=ROOT,
            env=self.env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        self._processes.append(process)
        return process

    @staticmethod
    def _kill_group(process: subprocess.Popen[str]) -> None:
        if process.poll() is None:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(os.getpgid(process.pid), signal.SIGKILL)
        try:
            process.communicate(timeout=15)
        except subprocess.TimeoutExpired:
            process.kill()
            process.communicate()

    def _wait_for_marker(
        self, marker: Path, process: subprocess.Popen[str], *, timeout: float = 40
    ) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if marker.exists():
                return
            if process.poll() is not None:
                stdout, stderr = process.communicate()
                self.fail(
                    f"driver exited before writing {marker} ({process.returncode}):\n"
                    f"{stdout}\n{stderr}"
                )
            time.sleep(0.02)
        self.fail(f"marker {marker} did not appear within {timeout}s")

    def _set_gates(self, script: str) -> None:
        QueueStore(self.env, self.repo).set_config(
            "gates", {"quick": [[sys.executable, "-c", script]]}
        )

    @staticmethod
    def _merge_commits(worktree: Path) -> list[str]:
        log = git(worktree, "log", "--first-parent", "--merges", "--format=%H", "HEAD")
        return [line for line in log.stdout.splitlines() if line]

    def test_kill_during_gate_leaves_no_evidence_and_rerun_works(self) -> None:
        dispatch_id = "22222222-2222-4222-8222-222222222222"
        marker = self.root / "slow-gate.marker"
        slow_gate = (
            "import pathlib, time\n"
            f"pathlib.Path({str(marker)!r}).write_text('started', encoding='utf-8')\n"
            "time.sleep(120)\n"
        )
        self._set_gates(slow_gate)

        process = self._spawn("deliver", str(self.repo), dispatch_id)
        try:
            self._wait_for_marker(marker, process)
            self._kill_group(process)
        finally:
            self._kill_group(process)

        metadata = load_worktree_metadata(self.env, dispatch_id)
        sha = git(Path(metadata.path), "rev-parse", "HEAD").stdout.strip()
        self.assertRegex(sha, r"^[0-9a-f]{40}$")
        store = EvidenceStore(queue_directory(self.env, self.repo))
        snapshot = store.snapshot()
        self.assertTrue(snapshot.valid)
        self.assertEqual([], [entry for entry in snapshot.entries if entry.get("sha") == sha])
        if store.path.exists():
            json.loads(store.path.read_text(encoding="utf-8"))

        self._set_gates("raise SystemExit(0)")
        rerun = run_driver(self.env, "deliver", str(self.repo), dispatch_id)
        self.assertEqual(0, rerun.returncode, rerun.stdout + rerun.stderr)
        self.assertIn(f"sha={sha} gates=green", rerun.stdout)
        entry = EvidenceStore(queue_directory(self.env, self.repo)).latest(sha, "quick")
        self.assertIsNotNone(entry)
        self.assertTrue(entry.green)

    def test_kill_between_merge_and_gates_then_resume_merges_once(self) -> None:
        dispatch_id = "33333333-3333-4333-8333-333333333333"
        queue_id = "crash-merge"
        base = git(self.repo, "rev-parse", "HEAD").stdout.strip()
        metadata = prepare_isolated_worktree(self.env, dispatch_id, self.repo)
        (Path(metadata.path) / "change.txt").write_text("change\n", encoding="utf-8")

        flag = self.root / "slow-merge-gate.flag"
        marker = self.root / "slow-merge-gate.marker"
        gated = (
            "import pathlib, time\n"
            f"if pathlib.Path({str(flag)!r}).exists():\n"
            f"    pathlib.Path({str(marker)!r}).write_text('started', encoding='utf-8')\n"
            "    time.sleep(120)\n"
            "raise SystemExit(0)\n"
        )
        self._set_gates(gated)

        delivered = run_driver(self.env, "deliver", str(self.repo), dispatch_id)
        self.assertEqual(0, delivered.returncode, delivered.stdout + delivered.stderr)
        ensure_integration(self.env, self.repo, queue_id=queue_id, base_sha=base)
        integration = state_root(self.env) / "integration" / queue_id
        flag.write_text("slow\n", encoding="utf-8")

        process = self._spawn("merge", str(self.repo), dispatch_id, queue_id)
        try:
            self._wait_for_marker(marker, process)
            self.assertEqual(1, len(self._merge_commits(integration)))
            self._kill_group(process)
        finally:
            self._kill_group(process)

        self.assertEqual(1, len(self._merge_commits(integration)))
        flag.unlink()

        resumed = run_driver(self.env, "merge", str(self.repo), dispatch_id, queue_id, "--resume")
        self.assertEqual(0, resumed.returncode, resumed.stdout + resumed.stderr)
        self.assertIn("status=merged", resumed.stdout)
        self.assertEqual(1, len(self._merge_commits(integration)))

    def test_kill_scheduler_mid_fix_round_then_resume_continues_same_task(self) -> None:
        workflow_path = self.repo / "crash-workflow.json"
        workflow = {
            "schemaVersion": 1,
            "name": "crash-fix-round",
            "defaults": {"gates": {"quick": [[sys.executable, "-c", OK_GATE]]}},
            "tasks": {
                "a": {
                    "route": {"provider": "opencode", "model": "test/model-1"},
                    "mode": "write",
                    "prompt": {"text": "do the task"},
                    "workspace": "isolated",
                    "merge": True,
                }
            },
        }
        workflow_path.write_text(json.dumps(workflow), encoding="utf-8")
        marker = self.root / "fix-round.marker"

        process = self._spawn("workflow", str(self.repo), str(workflow_path), str(marker))
        try:
            self._wait_for_marker(marker, process)
            self._kill_group(process)
        finally:
            self._kill_group(process)

        workflow_dir = next((state_root(self.env) / "workflows").iterdir())
        persisted = json.loads((workflow_dir / "state.json").read_text(encoding="utf-8"))
        record = persisted["tasks"]["a"]
        self.assertEqual("running", record["state"])
        first_dispatch = record["attempts"][0]["dispatchId"]

        calls: list[dict[str, Any]] = []

        def resume_fix(
            runner: Any,
            task_id: str,
            task_value: dict[str, Any],
            dispatch_id: str,
            worktree: Path,
            workflow_id: str,
            index: int,
        ) -> None:
            calls.append({"dispatch": dispatch_id, "adopt": task_value.get("adopt")})
            (worktree / "ok.txt").write_text("ok\n", encoding="utf-8")

        runner = DeliveryRunner(self.env, self.repo, {"a": [resume_fix]})
        state = resume_workflow(
            workflow_dir.name,
            repo_root=self.repo,
            env=self.env,
            registry=make_registry(),
            runner=runner,
        )

        task = state["tasks"]["a"]
        self.assertEqual("merged", task["state"], state)
        self.assertEqual(1, len(calls))
        self.assertEqual(first_dispatch, calls[0]["adopt"])
        self.assertNotEqual(first_dispatch, calls[0]["dispatch"])
        self.assertEqual(2, len(task["gateRounds"]))
        self.assertEqual(0, task["gateRounds"][0]["round"])
        self.assertFalse(task["gateRounds"][0]["green"])
        self.assertTrue(task["gateRounds"][1]["green"])
        delivery_sha = task["deliverySha"]
        self.assertRegex(delivery_sha, r"^[0-9a-f]{40}$")
        integration = state_root(self.env) / "integration" / state["workflowId"]
        contained = git(integration, "merge-base", "--is-ancestor", delivery_sha, "HEAD")
        self.assertEqual(0, contained.returncode, contained.stderr)


if __name__ == "__main__":
    unittest.main()
