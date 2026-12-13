"""Real workflow CLI and disposable provider, repository and storage."""

import json

import pytest

from tests.agents.routing_probes import configs, prep, record, run
from tests.agents.shim_test_support import ShimSandbox
from tests.agents.test_dispatch_rests import git_repository


def execute(box, env, repo, body):
    path = box.root / "workflow.json"
    path.write_text(json.dumps(body))
    return run([configs["main"], "agents", "workflow", "run", path, "--host", "codex"], env, repo)[
        0
    ]


def task():
    return {
        "mode": "read",
        "route": {"provider": "qwen", "model": "fake"},
        "prompt": {"text": "reply"},
    }


@pytest.mark.parametrize(
    ("text", "check", "count"),
    [
        ("", None, 1),
        ("", "true", 1),
        ("answer", "false", 1),
        ("answer", "true", 2),
        ("answer", None, 2),
    ],
)
def test_required_answer(text, check, count):
    s = ShimSandbox()
    try:
        env, _, _ = prep(s, configs["main"])
        env["OUT"] = text
        repo = git_repository(s)
        a = task()
        if check:
            a["verify"] = [["/bin/" + check]]
        b = {
            **task(),
            "dependsOn": ["a"],
            "contextFrom": [{"task": "a", "artifact": "stdout", "maxBytes": 3}],
        }
        body = {"schemaVersion": 1, "name": "test", "tasks": {"a": a, "b": b}}
        proc = execute(s, env, repo, body)
        assert len(record(s)) == count, (proc.stdout, proc.stderr)
        assert proc.returncode == (0 if count == 2 else 1)
        producer = next(r for r in record(s) if r["taskId"] == "a")
        inspected, _ = run(
            [configs["main"], "agents", "runs", "show", producer["dispatchId"], "--decision"],
            env,
            repo,
        )
        expected = (
            "failed"
            if not text
            else {"false": "verification-failed", "true": "verified", None: "usable"}[check]
        )
        assert json.loads(inspected.stdout)["decision"] == expected, inspected.stderr
        if count == 2:
            producer = next(r for r in record(s) if r["taskId"] == "a")
            run_dir = next(p for p in s.run_directories() if p.name == producer["dispatchId"])
            (run_dir / "stdout.log").write_text("forged")
            resumed, _ = run(
                [
                    configs["main"],
                    "agents",
                    "workflow",
                    "resume",
                    producer["workflowId"],
                    "--host",
                    "codex",
                ],
                env,
                repo,
            )
            assert resumed.returncode != 0 and len(record(s)) == 2
            assert b"changed" in resumed.stderr or b"reconcile" in resumed.stderr
    finally:
        s.cleanup()


@pytest.mark.parametrize(
    ("changed", "check", "success"),
    [(True, True, True), (False, True, False), (True, False, False)],
)
def test_silent_change_needs_patch_and_verifier(changed, check, success):
    s = ShimSandbox()
    try:
        env, fake, _ = prep(s, configs["main"])
        fake.write_text("#!/bin/sh\n" + ("echo yes > proof\n" if changed else "exit 0\n"))
        repo = git_repository(s)
        a = {**task(), "mode": "write", "expect": "change", "workspace": "isolated"}
        if check:
            a["verify"] = [["/bin/sh", "-c", "test -s proof" if changed else "true"]]
        proc = execute(s, env, repo, {"schemaVersion": 1, "name": "test", "tasks": {"a": a}})
        assert (proc.returncode == 0) == success, (proc.stdout, proc.stderr)
        assert len(record(s)) == 1
    finally:
        s.cleanup()
