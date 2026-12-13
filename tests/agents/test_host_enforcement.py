"""Host policy, attached hooks and offline channel evidence are distinct controls."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from pitwall.agents.capability_inventory import (
    CHANNEL_HARNESSES,
    channel_config_path,
    mcp_channel_registered,
)
from pitwall.agents.harnesses import adapter_ids
from pitwall.agents.managed_channel import ManagedChannelError, verify_child_channel
from pitwall.agents.mcp_registration import render_entry
from pitwall.agents.mcp_server import ToolError
from pitwall.agents.mcp_tools import OrchestratorTools
from pitwall.agents.registry import load_registry
from pitwall.agents.workflow import WorkflowError
from tests.agents.test_workflow import validate
from tests.agents.test_workflow_all_harnesses import EXPECTED, _body

ROOT = Path(__file__).resolve().parents[2]
NATIVE = {"claude": ["claude"], "codex": ["codex"], "copilot": []}
GUARD = "launch-guard.py"
HOOKS = {
    "claude": {
        "PreToolUse": ["steer-gate.py", GUARD],
        "UserPromptExpansion": [GUARD],
        "PostToolUse": [GUARD],
        "PostToolUseFailure": [GUARD],
        "SessionEnd": [GUARD],
        "Stop": [GUARD, "dag-tripwire.py", "ledger-tripwire.py"],
    },
    "codex": {"PreToolUse": ["steer-gate.py"]},
    "copilot": {},
}


@pytest.mark.parametrize("host", NATIVE)
def test_shipped_controls(host: str) -> None:
    hosts = load_registry()["hosts"]
    assert hosts.keys() == NATIVE.keys()
    assert hosts[host]["nativeHarnesses"] == NATIVE[host]
    plugin = ROOT / hosts[host]["packagePath"]
    assert (plugin / "skills/subagent-model-routing/SKILL.md").is_file()
    manifest = plugin / "hooks/hooks.json"
    hooks = json.loads(manifest.read_text())["hooks"] if manifest.exists() else {}
    assert hooks.keys() == HOOKS[host].keys()
    for event, groups in hooks.items():
        scripts = []
        for group in groups:
            if event == "PreToolUse":
                assert group["matcher"] == "*"
            for hook in group["hooks"]:
                assert hook["type"] == "command"
                script = hook["command"].split("/hooks/")[-1].rstrip('"')
                assert (manifest.parent / script).is_file()
                scripts.append(script)
        assert scripts == HOOKS[host][event]


@pytest.mark.parametrize("host", NATIVE)
@pytest.mark.parametrize("harness", sorted(adapter_ids()))
def test_external_workflow_matrix(host: str, harness: str, tmp_path: Path) -> None:
    assert adapter_ids() == EXPECTED.keys()
    model, effort, _ = EXPECTED[harness]
    body = _body(harness, model, None if harness == "opencode" else effort)
    registry = load_registry()
    if harness in NATIVE[host]:
        with pytest.raises(WorkflowError, match="native to host"):
            validate(body, tmp_path=tmp_path, host=host, registry=registry)
    else:
        workflow, _ = validate(body, tmp_path=tmp_path, host=host, registry=registry)
        assert workflow["tasks"]["one"]["route"]["provider"] == harness


@pytest.mark.parametrize("harness", ["pi", "dsh"])
def test_unsupported_child_refused_before_probe(harness: str, tmp_path: Path) -> None:
    assert adapter_ids() - set(CHANNEL_HARNESSES) == {"pi", "dsh"}
    server = OrchestratorTools({"HOME": str(tmp_path), "PATH": str(tmp_path)})
    with patch("pitwall.agents.mcp_tools.verify_child_channel") as probe:
        with pytest.raises(ToolError, match=f"{harness}.*file-backed") as exc:
            server._require_child_channel({"provider": harness})
        assert "setup mcp" not in str(exc.value)
        probe.assert_not_called()


@pytest.mark.parametrize("host", NATIVE)
@pytest.mark.parametrize("fault", ["missing", "wrong-version", "error", "missing-tool", None])
def test_registration_and_probe_never_call_tools(
    host: str, fault: str | None, tmp_path: Path
) -> None:
    env = {"HOME": str(tmp_path), "XDG_STATE_HOME": str(tmp_path)}
    command = tmp_path / "pitwall"
    log = tmp_path / "requests"
    config = channel_config_path(host, env, tmp_path)
    config.parent.mkdir(parents=True, exist_ok=True)
    entry = render_entry(host, str(command))
    config.write_text(
        entry if host == "codex" else json.dumps({"mcpServers": {"pitwall-channel": entry}})
    )
    assert mcp_channel_registered(host, env, tmp_path)
    assert not log.exists()
    init = {
        "protocolVersion": "bad" if fault == "wrong-version" else "2025-06-18",
        "capabilities": {"tools": {}},
        "serverInfo": {"name": "fake", "version": "1"},
    }
    tools = ["ask_orchestrator", "read_steering", "ack_steer"]
    if fault == "missing-tool":
        tools.pop()
    replies = [
        {"jsonrpc": "2.0", "id": 1, "result": init},
        {"jsonrpc": "2.0", "id": 2, "result": {"tools": [{"name": name} for name in tools]}},
    ]
    if fault == "missing":
        replies.pop(0)
    if fault == "error":
        replies[0]["error"] = {"message": "private detail"}
    command.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        f"with open({str(log)!r}, 'w') as out:\n"
        "    out.write(sys.stdin.read())\n"
        f"print({chr(10).join(map(json.dumps, replies))!r})\n"
    )
    command.chmod(0o700)
    if fault:
        with pytest.raises(ManagedChannelError, match="MCP handshake") as exc:
            verify_child_channel(host, env, tmp_path)
        assert "private detail" not in str(exc.value)
    else:
        verify_child_channel(host, env, tmp_path)
    assert [json.loads(line)["method"] for line in log.read_text().splitlines()] == [
        "initialize",
        "notifications/initialized",
        "tools/list",
    ]
