"""Scheduler delivery integration tests (plan Task 11).

A write task with ``gates`` or ``merge`` is delivered, gated and merged through
the same scheduler that runs legacy verify tasks. The fake runner below edits
files in a real isolated worktree so delivery, evidence and merge run for real.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any
from unittest import mock

from pitwall.agents import scheduler as scheduler_module
from pitwall.agents.evidence import EvidenceStore
from pitwall.agents.queue_store import queue_directory
from pitwall.agents.run_store import atomic_write_json, ensure_private_directory, state_root
from pitwall.agents.scheduler import (
    AttemptOutcome,
    _ProductionRunner,
    resume_workflow,
)
from pitwall.agents.workspace import adopt_worktree, prepare_isolated_worktree
from tests.agents.test_scheduler import FakeRunner, SchedulerFixture

GATE_FAILURE_SENTINEL = "QUEUE_GATE_FAILED_SENTINEL"
GREEN_GATE = "raise SystemExit(0)"
FAILING_GATE = (
    f"import sys\nsys.stderr.write({GATE_FAILURE_SENTINEL!r} + '\\n')\nraise SystemExit(1)\n"
)
# Red until the fix round writes ``ok.txt``; the failure output carries the sentinel.
OK_GATE = (
    "import pathlib, sys\n"
    "if pathlib.Path('ok.txt').exists():\n"
    "    raise SystemExit(0)\n"
    f"sys.stderr.write({GATE_FAILURE_SENTINEL!r} + '\\n')\n"
    "raise SystemExit(1)\n"
)
# A gate that leaves a marker when it runs, so a no-delivery task can prove it did not.
MARKER_GATE = "open('gate-ran.txt', 'w', encoding='utf-8').write('ran')\n"


def green_gates() -> dict[str, Any]:
    return {"gates": {"quick": [[sys.executable, "-c", GREEN_GATE]]}}


def gate_script(script: str) -> dict[str, Any]:
    return {"gates": {"quick": [[sys.executable, "-c", script]]}}


def delivery_task(
    *,
    depends: list[str] | None = None,
    mode: str = "write",
    workspace: str = "isolated",
    merge: bool = True,
    gates: list[list[str]] | None = None,
    verify: list[list[str]] | None = None,
    fix_route: dict[str, Any] | None = None,
    max_fix_rounds: int | None = None,
) -> dict[str, Any]:
    value: dict[str, Any] = {
        "route": {"provider": "opencode", "model": "test/model-1"},
        "mode": mode,
        "prompt": {"text": "do the task"},
        "workspace": workspace,
    }
    if depends:
        value["dependsOn"] = depends
    if merge:
        value["merge"] = True
    if gates is not None:
        value["gates"] = gates
    if verify is not None:
        value["verify"] = verify
    if fix_route is not None:
        value["fixRoute"] = fix_route
    if max_fix_rounds is not None:
        value["maxFixRounds"] = max_fix_rounds
    return value


def git(repo: Path, *args: str) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(["git", *args], cwd=repo, capture_output=True, check=False)


def write_change(worktree: Path, name: str, text: str) -> None:
    (worktree / name).write_text(text, encoding="utf-8")


class DeliveryRunner:
    """A fake runner that prepares a real worktree and applies per-task behavior."""

    def __init__(
        self, env: dict[str, str], repo: Path, behaviors: dict[str, list[Any]] | None = None
    ) -> None:
        self.env = env
        self.repo = repo
        self.behaviors = behaviors or {}
        self.calls: list[dict[str, Any]] = []
        self.lock = threading.Lock()

    def __call__(
        self,
        task_id,
        task_value,
        prompt,
        attempt,
        dispatch_id,
        workflow_id,
        workflow_dir,
        env,
        repo_root,
    ):
        adopt = task_value.get("adopt")
        if adopt:
            metadata = adopt_worktree(env, from_dispatch_id=str(adopt), to_dispatch_id=dispatch_id)
        else:
            metadata = prepare_isolated_worktree(
                env, dispatch_id, repo_root, base_ref=task_value.get("base")
            )
        worktree = Path(metadata.path)
        with self.lock:
            index = sum(1 for call in self.calls if call["task"] == task_id)
        sequence = self.behaviors.get(task_id)
        behavior = sequence[min(index, len(sequence) - 1)] if sequence else self.default_behavior
        behavior(self, task_id, task_value, dispatch_id, worktree, workflow_id, index)

        run_dir = state_root(env) / "runs" / dispatch_id
        ensure_private_directory(run_dir)
        (run_dir / "stdout.log").write_bytes(b"")
        (run_dir / "stderr.log").write_bytes(b"")
        (run_dir / "changes.patch").write_bytes(b"")
        atomic_write_json(run_dir / "changeset.json", {"diffstat": {"files": 1}})
        result_path = run_dir / "result.json"
        atomic_write_json(
            result_path,
            {
                "dispatchId": dispatch_id,
                "workflowId": workflow_id,
                "taskId": task_id,
                "status": "succeeded",
                "workspace": {"path": str(worktree), "mode": "isolated"},
            },
        )
        with self.lock:
            self.calls.append(
                {
                    "task": task_id,
                    "attempt": attempt,
                    "dispatch": dispatch_id,
                    "prompt": bytes(prompt),
                    "task_value": dict(task_value),
                    "worktree": worktree,
                    "workflow_id": workflow_id,
                }
            )
        return AttemptOutcome(
            dispatch_id,
            "succeeded",
            0,
            result_path=str(result_path),
            workspace_path=str(worktree),
        )

    @staticmethod
    def default_behavior(runner, task_id, task_value, dispatch_id, worktree, workflow_id, index):
        write_change(worktree, "new.txt", f"{task_id}-{index}\n")


class DeliverySchedulerTests(SchedulerFixture):
    def integration(self, workflow_id: str) -> Path:
        return state_root(self.env) / "integration" / workflow_id

    def test_green_task_is_delivered_gated_and_merged(self) -> None:
        runner = DeliveryRunner(self.env, self.repo)
        state = self.execute(self.workflow({"a": delivery_task()}, green_gates()), runner)

        self.assertEqual("succeeded", state["status"], state)
        record = state["tasks"]["a"]
        self.assertEqual("merged", record["state"])
        self.assertIsNotNone(record["deliverySha"])
        self.assertEqual("merged", record["mergeState"]["status"])
        self.assertTrue(record["gateRounds"][0]["green"])

        integration = self.integration(state["workflowId"])
        self.assertEqual("a-0\n", (integration / "new.txt").read_text(encoding="utf-8"))

    def test_red_gate_starts_fix_round_with_adopt_and_output(self) -> None:
        def initial(runner, task_id, task_value, dispatch_id, worktree, workflow_id, index):
            write_change(worktree, "changes.txt", "initial\n")

        def fix(runner, task_id, task_value, dispatch_id, worktree, workflow_id, index):
            write_change(worktree, "ok.txt", "ok\n")

        runner = DeliveryRunner(self.env, self.repo, {"a": [initial, fix]})
        state = self.execute(self.workflow({"a": delivery_task()}, gate_script(OK_GATE)), runner)

        self.assertEqual("merged", state["tasks"]["a"]["state"], state)
        calls = [call for call in runner.calls if call["task"] == "a"]
        self.assertEqual(2, len(calls))
        self.assertEqual(calls[0]["dispatch"], calls[1]["task_value"]["adopt"])
        self.assertIn(GATE_FAILURE_SENTINEL, calls[1]["task_value"]["fixOutput"])
        integration = self.integration(state["workflowId"])
        self.assertTrue((integration / "ok.txt").is_file())

    def test_fix_rounds_exhausted_ends_verification_failed_and_dependents_blocked(self) -> None:
        def always_red(runner, task_id, task_value, dispatch_id, worktree, workflow_id, index):
            write_change(worktree, "changes.txt", f"attempt-{index}\n")

        runner = DeliveryRunner(self.env, self.repo, {"bad": [always_red]})
        state = self.execute(
            self.workflow(
                {
                    "bad": delivery_task(max_fix_rounds=1),
                    "dependent": delivery_task(mode="read", merge=False, depends=["bad"]),
                },
                gate_script(FAILING_GATE),
            ),
            runner,
        )

        self.assertEqual("verification_failed", state["tasks"]["bad"]["state"], state)
        self.assertEqual("blocked", state["tasks"]["dependent"]["state"], state)
        calls = [call for call in runner.calls if call["task"] == "bad"]
        self.assertEqual(2, len(calls))  # initial round plus one fix round

    def test_fix_round_runs_with_asks_disabled(self) -> None:
        def initial(runner, task_id, task_value, dispatch_id, worktree, workflow_id, index):
            write_change(worktree, "changes.txt", "initial\n")

        def fix(runner, task_id, task_value, dispatch_id, worktree, workflow_id, index):
            write_change(worktree, "ok.txt", "ok\n")

        runner = DeliveryRunner(self.env, self.repo, {"a": [initial, fix]})
        asking = delivery_task()
        asking["askSupport"] = True
        asking["maxAsks"] = 3
        state = self.execute(self.workflow({"a": asking}, gate_script(OK_GATE)), runner)

        self.assertEqual("merged", state["tasks"]["a"]["state"], state)
        calls = [call for call in runner.calls if call["task"] == "a"]
        self.assertEqual(2, len(calls))
        self.assertIs(True, calls[0]["task_value"]["askSupport"])
        self.assertEqual(3, calls[0]["task_value"]["maxAsks"])
        self.assertIs(False, calls[1]["task_value"]["askSupport"])
        self.assertNotIn("maxAsks", calls[1]["task_value"])

    def test_fix_route_used_on_fix_rounds(self) -> None:
        def initial(runner, task_id, task_value, dispatch_id, worktree, workflow_id, index):
            write_change(worktree, "changes.txt", "initial\n")

        def fix(runner, task_id, task_value, dispatch_id, worktree, workflow_id, index):
            write_change(worktree, "ok.txt", "ok\n")

        runner = DeliveryRunner(self.env, self.repo, {"a": [initial, fix]})
        state = self.execute(
            self.workflow(
                {"a": delivery_task(fix_route={"provider": "codex", "model": "gpt-5.6-sol"})},
                gate_script(OK_GATE),
            ),
            runner,
        )

        self.assertEqual("merged", state["tasks"]["a"]["state"], state)
        calls = [call for call in runner.calls if call["task"] == "a"]
        self.assertEqual(
            {"provider": "opencode", "model": "test/model-1"}, calls[0]["task_value"]["route"]
        )
        self.assertEqual(
            {"provider": "codex", "model": "gpt-5.6-sol"}, calls[1]["task_value"]["route"]
        )

    def test_no_changes_means_nothing_delivered_and_no_gates_and_task_succeeds_without_merge(
        self,
    ) -> None:
        def no_changes(runner, task_id, task_value, dispatch_id, worktree, workflow_id, index):
            return None

        runner = DeliveryRunner(self.env, self.repo, {"a": [no_changes]})
        state = self.execute(
            self.workflow({"a": delivery_task()}, gate_script(MARKER_GATE)), runner
        )

        record = state["tasks"]["a"]
        self.assertEqual("succeeded", record["state"], state)
        self.assertIsNone(record["deliverySha"])
        self.assertEqual([], record["gateRounds"])
        self.assertIsNone(record["mergeState"])
        worktree = runner.calls[0]["worktree"]
        self.assertFalse((worktree / "gate-ran.txt").exists())
        integration = self.integration(state["workflowId"])
        merges = git(integration, "rev-list", "--count", "--first-parent", "--merges", "HEAD")
        self.assertEqual("0", merges.stdout.decode().strip())

    def test_merge_conflict_runs_fix_round_merging_integration_tip(self) -> None:
        def first_task(runner, task_id, task_value, dispatch_id, worktree, workflow_id, index):
            write_change(worktree, "shared.txt", "from-a\n")

        def second_task(runner, task_id, task_value, dispatch_id, worktree, workflow_id, index):
            workflow_dir = state_root(runner.env) / "workflows" / workflow_id
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                try:
                    current = json.loads((workflow_dir / "state.json").read_text(encoding="utf-8"))
                except OSError, json.JSONDecodeError:
                    current = {}
                if current.get("tasks", {}).get("a", {}).get("state") == "merged":
                    break
                time.sleep(0.02)
            write_change(worktree, "shared.txt", "from-b\n")

        def second_fix(runner, task_id, task_value, dispatch_id, worktree, workflow_id, index):
            integration = state_root(runner.env) / "integration" / workflow_id
            tip = git(integration, "rev-parse", "HEAD").stdout.decode().strip()
            git(worktree, "merge", tip)
            write_change(worktree, "shared.txt", "resolved-b\n")
            git(worktree, "add", "shared.txt")

        runner = DeliveryRunner(
            self.env, self.repo, {"a": [first_task], "b": [second_task, second_fix]}
        )
        state = self.execute(
            self.workflow(
                {"a": delivery_task(), "b": delivery_task()},
                {**green_gates(), "maxConcurrency": 2, "failurePolicy": "continue"},
            ),
            runner,
        )

        self.assertEqual("merged", state["tasks"]["a"]["state"], state)
        self.assertEqual("merged", state["tasks"]["b"]["state"], state)
        calls = [call for call in runner.calls if call["task"] == "b"]
        self.assertEqual(2, len(calls))
        self.assertIn("integration branch is at", calls[1]["task_value"]["fixOutput"])
        integration = self.integration(state["workflowId"])
        self.assertEqual("resolved-b\n", (integration / "shared.txt").read_text(encoding="utf-8"))

    def test_task_without_gates_or_merge_behaves_as_before(self) -> None:
        runner = FakeRunner(self.env, self.repo)
        state = self.execute(
            self.workflow(
                {
                    "a": delivery_task(
                        mode="read",
                        workspace="shared",
                        merge=False,
                        verify=[[sys.executable, "-c", "print('ok')"]],
                    )
                }
            ),
            runner,
        )

        record = state["tasks"]["a"]
        self.assertEqual("verified", record["state"], state)
        self.assertNotIn("deliverySha", record)
        self.assertNotIn("gateRounds", record)
        self.assertNotIn("mergeState", record)
        self.assertNotIn("baseSha", state)

    def test_merged_resume_rechecks_stale_executor_artifacts(self) -> None:
        runner = DeliveryRunner(self.env, self.repo)
        state = self.execute(self.workflow({"a": delivery_task()}, green_gates()), runner)
        self.assertEqual("merged", state["tasks"]["a"]["state"], state)
        resumed = resume_workflow(
            state["workflowId"],
            repo_root=self.repo,
            env=self.env,
            registry=self.registry,
            runner=runner,
        )
        self.assertEqual("merged", resumed["tasks"]["a"]["state"], resumed)
        path = Path(state["tasks"]["a"]["attempts"][-1]["resultPath"])
        value = json.loads(path.read_bytes())
        value["workspace"]["path"] = "/wrong"
        atomic_write_json(path, value)
        with self.assertRaisesRegex(scheduler_module.WorkflowRunError, "delivery evidence"):
            resume_workflow(
                state["workflowId"],
                repo_root=self.repo,
                env=self.env,
                registry=self.registry,
                runner=runner,
            )
        self.assertEqual(1, len(runner.calls))

    def test_gate_generated_files_never_become_a_delivery_on_resume(self) -> None:
        runner = DeliveryRunner(self.env, self.repo)
        state = self.execute(
            self.workflow(
                {"a": delivery_task(max_fix_rounds=1)},
                gate_script("from pathlib import Path;Path('draft').write_text('keep')"),
            ),
            runner,
        )
        self.assertEqual("verification_failed", state["tasks"]["a"]["state"], state)
        worktree = runner.calls[0]["worktree"]
        sha = git(worktree, "rev-parse", "HEAD").stdout
        resumed = resume_workflow(
            state["workflowId"],
            repo_root=self.repo,
            env=self.env,
            registry=self.registry,
            runner=runner,
        )
        self.assertNotEqual("succeeded", resumed["status"])
        self.assertEqual(sha, git(worktree, "rev-parse", "HEAD").stdout)
        self.assertEqual("keep", (worktree / "draft").read_text())
        self.assertEqual(1, len(runner.calls))

    def test_resume_after_scheduler_death_between_gate_and_merge_does_not_merge_twice(
        self,
    ) -> None:
        runner = DeliveryRunner(self.env, self.repo)
        path = self.workflow({"a": delivery_task()}, green_gates())
        with mock.patch.object(
            scheduler_module, "merge_task", side_effect=RuntimeError("scheduler died")
        ):
            first = self.execute(path, runner)
        self.assertEqual("failed", first["tasks"]["a"]["state"], first)
        self.assertIsNotNone(first["tasks"]["a"]["deliverySha"])
        self.assertEqual(1, len(runner.calls))

        resumed = resume_workflow(
            first["workflowId"],
            repo_root=self.repo,
            env=self.env,
            registry=self.registry,
            runner=runner,
        )

        self.assertEqual("merged", resumed["tasks"]["a"]["state"], resumed)
        self.assertEqual(1, len(runner.calls))  # the executor is not dispatched again
        integration = self.integration(first["workflowId"])
        log = git(
            integration, "log", "--first-parent", "--merges", "--format=%H", "--grep", "merge a "
        )
        self.assertEqual(1, len([line for line in log.stdout.decode().splitlines() if line]))

    def _crash_workflow(
        self, task_value: dict[str, Any], behaviors: list[Any]
    ) -> tuple[str, dict[str, Any]]:
        """Run a workflow whose fake runner dies the way SIGKILL would.

        The last behavior raises ``KeyboardInterrupt`` from the worker thread
        after the attempt record was written, leaving the persisted task and its
        last attempt ``running`` with no run.json for that dispatch.
        """

        def interrupted(behavior: Any) -> Any:
            def run(runner, task_id, task_value, dispatch_id, worktree, workflow_id, index):
                behavior(runner, task_id, task_value, dispatch_id, worktree, workflow_id, index)
                raise KeyboardInterrupt

            return run

        path = self.workflow({"a": task_value}, gate_script(OK_GATE))
        sequence = [*behaviors[:-1], interrupted(behaviors[-1])]
        runner = DeliveryRunner(self.env, self.repo, {"a": sequence})
        with self.assertRaises(KeyboardInterrupt):
            self.execute(path, runner)
        workflow_dir = next((state_root(self.env) / "workflows").iterdir())
        persisted = json.loads((workflow_dir / "state.json").read_text(encoding="utf-8"))
        return workflow_dir.name, persisted

    def test_resume_after_kill_in_fix_round_regates_next_round(self) -> None:
        def initial(runner, task_id, task_value, dispatch_id, worktree, workflow_id, index):
            write_change(worktree, "changes.txt", "initial\n")

        def interrupted_fix(runner, task_id, task_value, dispatch_id, worktree, workflow_id, index):
            write_change(worktree, "ok.txt", "ok\n")

        workflow_id, persisted = self._crash_workflow(delivery_task(), [initial, interrupted_fix])
        record = persisted["tasks"]["a"]
        self.assertEqual("running", record["state"])
        self.assertEqual("running", record["attempts"][-1]["status"])
        self.assertIs(True, record["attempts"][-1]["fixRound"])
        fix_dispatch = record["attempts"][-1]["dispatchId"]
        run_dir = state_root(self.env) / "runs" / fix_dispatch
        self.assertFalse((run_dir / "run.json").exists())

        runner = DeliveryRunner(self.env, self.repo)
        state = resume_workflow(
            workflow_id,
            repo_root=self.repo,
            env=self.env,
            registry=self.registry,
            runner=runner,
        )

        task = state["tasks"]["a"]
        self.assertEqual("merged", task["state"], state)
        self.assertEqual([0, 1], [entry["round"] for entry in task["gateRounds"]])
        self.assertTrue(task["gateRounds"][-1]["green"])
        self.assertEqual("cancelled", task["attempts"][-1]["status"])
        self.assertEqual(130, task["attempts"][-1]["exitCode"])
        self.assertEqual([], runner.calls)  # the interrupted fix is not dispatched again

    def test_resume_after_kill_in_fix_round_still_red_dispatches_next_fix(self) -> None:
        def initial(runner, task_id, task_value, dispatch_id, worktree, workflow_id, index):
            write_change(worktree, "changes.txt", "initial\n")

        def interrupted_fix(runner, task_id, task_value, dispatch_id, worktree, workflow_id, index):
            write_change(worktree, "attempt.txt", "still red\n")

        workflow_id, persisted = self._crash_workflow(
            delivery_task(max_fix_rounds=2), [initial, interrupted_fix]
        )
        fix_dispatch = persisted["tasks"]["a"]["attempts"][-1]["dispatchId"]

        def next_fix(runner, task_id, task_value, dispatch_id, worktree, workflow_id, index):
            write_change(worktree, "ok.txt", "ok\n")

        runner = DeliveryRunner(self.env, self.repo, {"a": [next_fix]})
        state = resume_workflow(
            workflow_id,
            repo_root=self.repo,
            env=self.env,
            registry=self.registry,
            runner=runner,
        )

        task = state["tasks"]["a"]
        self.assertEqual("merged", task["state"], state)
        self.assertEqual([0, 1, 2], [entry["round"] for entry in task["gateRounds"]])
        self.assertFalse(task["gateRounds"][1]["green"])
        self.assertTrue(task["gateRounds"][2]["green"])
        self.assertEqual(1, len(runner.calls))
        self.assertEqual(fix_dispatch, runner.calls[0]["task_value"]["adopt"])
        self.assertNotEqual(fix_dispatch, runner.calls[0]["dispatch"])
        self.assertIs(True, task["attempts"][-1]["fixRound"])

    def test_resume_in_fix_round_past_cap_fails_verification(self) -> None:
        def initial(runner, task_id, task_value, dispatch_id, worktree, workflow_id, index):
            write_change(worktree, "changes.txt", "initial\n")

        def interrupted_fix(runner, task_id, task_value, dispatch_id, worktree, workflow_id, index):
            write_change(worktree, "attempt.txt", "still red\n")

        workflow_id, persisted = self._crash_workflow(
            delivery_task(max_fix_rounds=1), [initial, interrupted_fix]
        )
        record = persisted["tasks"]["a"]
        fix_dispatch = record["attempts"][-1]["dispatchId"]
        # The cap is already consumed: resuming would gate round 2, past maxFixRounds=1.
        record["gateRounds"].append(
            {
                "round": 1,
                "dispatchId": fix_dispatch,
                "green": False,
                "evidencePath": record["gateRounds"][0]["evidencePath"],
                "exitCodes": [1],
            }
        )
        workflow_dir = state_root(self.env) / "workflows" / workflow_id
        atomic_write_json(workflow_dir / "state.json", persisted)

        runner = DeliveryRunner(self.env, self.repo)
        state = resume_workflow(
            workflow_id,
            repo_root=self.repo,
            env=self.env,
            registry=self.registry,
            runner=runner,
        )

        task = state["tasks"]["a"]
        self.assertEqual("verification_failed", task["state"], state)
        self.assertEqual(2, len(task["gateRounds"]))  # nothing gated after the cap
        self.assertEqual([], runner.calls)
        self.assertEqual(2, len(task["attempts"]))

    def test_running_first_attempt_still_cancelled_on_resume(self) -> None:
        def interrupted_initial(
            runner, task_id, task_value, dispatch_id, worktree, workflow_id, index
        ):
            write_change(worktree, "changes.txt", "initial\n")

        workflow_id, persisted = self._crash_workflow(delivery_task(), [interrupted_initial])
        record = persisted["tasks"]["a"]
        self.assertEqual("running", record["state"])
        self.assertNotIn("fixRound", record["attempts"][-1])

        runner = DeliveryRunner(self.env, self.repo)
        state = resume_workflow(
            workflow_id,
            repo_root=self.repo,
            env=self.env,
            registry=self.registry,
            runner=runner,
        )

        task = state["tasks"]["a"]
        self.assertEqual("cancelled", task["state"], state)
        self.assertEqual([], task["gateRounds"])
        self.assertEqual([], runner.calls)

    def test_resume_keeps_fix_round_when_dispatch_alive(self) -> None:
        def initial(runner, task_id, task_value, dispatch_id, worktree, workflow_id, index):
            write_change(worktree, "changes.txt", "initial\n")

        def interrupted_fix(runner, task_id, task_value, dispatch_id, worktree, workflow_id, index):
            write_change(worktree, "ok.txt", "ok\n")

        workflow_id, persisted = self._crash_workflow(delivery_task(), [initial, interrupted_fix])
        record = persisted["tasks"]["a"]
        fix_dispatch = record["attempts"][-1]["dispatchId"]
        run_dir = state_root(self.env) / "runs" / fix_dispatch
        ensure_private_directory(run_dir)
        atomic_write_json(
            run_dir / "run.json",
            {"state": "running", "supervisor": {"pid": os.getpid()}},
        )

        runner = DeliveryRunner(self.env, self.repo)
        state = resume_workflow(
            workflow_id,
            repo_root=self.repo,
            env=self.env,
            registry=self.registry,
            runner=runner,
        )

        task = state["tasks"]["a"]
        self.assertEqual("cancelled", task["state"], state)
        self.assertEqual("running", task["attempts"][-1]["status"])
        self.assertEqual(1, len(task["gateRounds"]))
        self.assertEqual([], runner.calls)

    def test_gate_failure_output_not_in_state_json(self) -> None:
        def failing(runner, task_id, task_value, dispatch_id, worktree, workflow_id, index):
            write_change(worktree, "changes.txt", "unused\n")

        runner = DeliveryRunner(self.env, self.repo, {"a": [failing]})
        state = self.execute(
            self.workflow({"a": delivery_task(max_fix_rounds=0)}, gate_script(FAILING_GATE)),
            runner,
        )

        self.assertEqual("verification_failed", state["tasks"]["a"]["state"], state)
        state_path = state_root(self.env) / "workflows" / state["workflowId"] / "state.json"
        raw = state_path.read_text(encoding="utf-8")
        self.assertNotIn(GATE_FAILURE_SENTINEL, raw)
        round_record = state["tasks"]["a"]["gateRounds"][0]
        self.assertLessEqual(
            set(round_record),
            {"round", "dispatchId", "green", "evidencePath", "exitCodes"},
        )
        evidence = EvidenceStore(queue_directory(self.env, self.repo))
        self.assertIn(GATE_FAILURE_SENTINEL, evidence.text())

    def test_child_env_push_block_only_for_write_delivery_tasks(self) -> None:
        runner = _ProductionRunner(self.registry, self.env)
        route = {"provider": "opencode", "model": "test/model-1"}
        write_task = {
            "route": route,
            "mode": "write",
            "workspace": "isolated",
            "gates": [["true"]],
            "merge": False,
            "timeoutSeconds": 10,
        }
        child = runner._child_env(
            write_task,
            self.env,
            "dispatch-1",
            "workflow-1",
            "a",
            1,
            repo_root=self.repo,
        )
        self.assertIn("GIT_CONFIG_COUNT", child)
        hook = queue_directory(self.env, self.repo) / "queue-hooks" / "pre-push"
        self.assertTrue(hook.is_file())

        read_task = dict(write_task, mode="read")
        read_child = runner._child_env(
            read_task,
            self.env,
            "dispatch-2",
            "workflow-1",
            "b",
            1,
            repo_root=self.repo,
        )
        self.assertNotIn("GIT_CONFIG_COUNT", read_child)

        legacy_task = {
            "route": route,
            "mode": "write",
            "workspace": "isolated",
            "timeoutSeconds": 10,
        }
        legacy_child = runner._child_env(
            legacy_task,
            self.env,
            "dispatch-3",
            "workflow-1",
            "c",
            1,
            repo_root=self.repo,
        )
        self.assertNotIn("GIT_CONFIG_COUNT", legacy_child)
