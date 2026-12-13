"""Real wrapper, isolated binary. The observation and wrapper exit agree."""

import json

import pytest

from pitwall.agents.result import read_evidence, verdict
from tests.agents.routing_probes import configs, prep, registry, run
from tests.agents.shim_test_support import ShimSandbox


@pytest.mark.parametrize("harness", list(registry["harnesses"]))
def test_no_answer_never_succeeds(harness):
    box = ShimSandbox()
    try:
        env, _, prompt = prep(box, configs["main"])
        if harness in {"dsh", "kimi"}:
            env["PITWALL_AGENTS_UNRESTRICTED"] = "1"
        args = ["provider/model", prompt] if harness == "opencode" else [prompt]
        process, _ = run([configs["main"], "agents", "_shim", harness, *args], env, box.root)
        assert process.returncode == 77, process.stderr
        (path,) = box.run_directories()
        doc = json.loads((path / "result.json").read_text())
        facts = read_evidence(path, doc)
        assert facts["childExit"] == 0
        assert facts["response"] == "empty"
        assert verdict(doc, facts) == "failed"
    finally:
        box.cleanup()


@pytest.mark.parametrize(
    ("output", "flags", "code", "decision"),
    [
        ('[{"type":"result","result":"ok","model":"different"}]', [], 0, "usable"),
        (
            '[{"type":"result","result":"ok","model":"different"}]',
            ["--routing-strict-identity"],
            77,
            "failed",
        ),
        ('[{"type":"result","result":"oops","is_error":true}]', [], 77, "failed"),
        ('{"type":', [], 77, "failed"),
        ("", ["--routing-task-mode=write"], 0, "needs-verification"),
        ("", ["--routing-expect=transport"], 0, "recorded"),
    ],
)
def test_qwen_decision(output, flags, code, decision):
    s = ShimSandbox()
    try:
        s.install_harness("qwen")
        p = s.run(
            "qwen",
            [str(s.prompt()), "--model", "requested", *flags],
            env=s.environment(FAKE_STDOUT=output),
        )
        assert p.returncode == code, p.stderr
        (path,) = s.run_directories()
        doc = json.loads((path / "result.json").read_text())
        facts = read_evidence(path, doc)
        assert verdict(doc, facts, answer=(path / "stdout.log").read_bytes()) == decision
        from pitwall.agents.managed_channel import _launch_path, _next_event
        from pitwall.agents.result import inspect_decision

        env = s.environment()
        assert inspect_decision(path) == decision
        launch = _launch_path(env, path.name)
        launch.mkdir(parents=True, exist_ok=True)
        capture = launch / "launcher.stdout.log"
        capture.write_bytes(p.stdout)

        def observe():
            return _next_event(env, path.name, None, wait_seconds=0.1)["decision"]

        assert observe() == decision
        if code == 0:
            capture.write_bytes(b"SHIM-DONE exit=0\nmore output\n")
            assert observe() == "awaiting-review"
            capture.write_bytes(p.stdout)
            (path / "completion.json").unlink()
            assert observe() == inspect_decision(path) == "awaiting-review"
        if "different" in output:
            assert facts["identity"] == "mismatch" and facts["reportedModel"] == "different"
        else:
            assert facts["identity"] == "unknown"
    finally:
        s.cleanup()
