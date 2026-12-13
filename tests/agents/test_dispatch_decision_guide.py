"""Check public counts, host instructions and run the documented task fragments."""

import json
import re
from pathlib import Path

import pytest

from pitwall.agents.capability_inventory import CHANNEL_HARNESSES
from pitwall.agents.registry import load_registry
from tests.agents.routing_probes import configs, prep, run
from tests.agents.shim_test_support import ShimSandbox
from tests.agents.test_dispatch_rests import git_repository
from tests.agents.test_task_acceptance import execute, task

ROOT = Path(__file__).resolve().parents[2]
GUIDE = ROOT / "docs/agents/dispatch-decisions.md"


def test_inventory_claims_and_host_instructions():
    registry = load_registry()
    readme = (ROOT / "README.md").read_text()
    count = len(registry["harnesses"])
    assert f"to {count} agent harnesses" in readme
    assert f"**{count} dispatch harnesses**" in readme
    assert f"**{len(CHANNEL_HARNESSES)} supported channel registrations**" in readme
    guide = (ROOT / "docs/agents/routing-readme.md").read_text()
    assert (
        set(re.findall(r"`(\w+)-shim\.sh`", guide.split("plus `route-shim.sh`")[0]))
        == registry["harnesses"].keys()
    )
    for host in registry["hosts"].values():
        plugin = ROOT / host["packagePath"]
        assert "host-enforcement.md" in (plugin / "README.md").read_text()
        skill = (plugin / "skills/subagent-model-routing/SKILL.md").read_text()
        for term in (
            "--decision",
            "selected artifact",
            "cooldowns",
            "reported model",
            "distill observations manually",
        ):
            assert term in skill


@pytest.mark.parametrize("mode", ["read", "write"])
def test_verified_examples_from_guide(mode):
    fragments = [
        json.loads(block) for block in re.findall(r"```json\n(.*?)\n```", GUIDE.read_text(), re.S)
    ]
    assert len(fragments) == 2
    fragment = next(item for item in fragments if item["mode"] == mode)
    box = ShimSandbox()
    try:
        env, fake, _ = prep(box, configs["main"])
        repo = git_repository(box)
        if mode == "write":
            fake.write_text("#!/bin/sh\necho yes > proof\n")
        else:
            env["OUT"] = "answer"
        body = {"schemaVersion": 1, "name": "guide", "tasks": {"a": {**task(), **fragment}}}
        result = execute(box, env, repo, body)
        assert result.returncode == 0, (result.stdout, result.stderr)
        (dispatch,) = box.run_directories()
        shown, _ = run(
            [configs["main"], "agents", "runs", "show", dispatch.name, "--decision"], env, repo
        )
        assert json.loads(shown.stdout)["decision"] == "verified", shown.stderr
    finally:
        box.cleanup()
