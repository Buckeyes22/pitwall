"""opencode effort follows the form the installed binary documents.

v2.4.3 dropped ``--variant`` and takes the effort as ``provider/model#variant``.
An older binary that still advertises the flag, and a help probe that does not
run, keep the flag. A model that already ends in ``#...`` keeps that suffix.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from pitwall.agents.harnesses import get_adapter
from pitwall.agents.harnesses.base import PreparedCommand
from tests.agents.shim_test_support import ShimSandbox

MODEL = "provider/model"
# v2.4.3 `opencode run --help`: the model form is documented, `--variant` is not.
NEW_HELP = """\
FLAGS
  --model, -m string        Model to use in the format provider/model#variant
  --format choice           Output format (choices: default, json)
  --auto                    Auto-approve permissions that are not explicitly denied

GLOBAL FLAGS
  --print-logs          Print logs to stderr (server logs require --standalone)
  --standalone          Run with a private server instead of the background service
"""
# A longer flag name must not count as `--variant`, or the hash form would be skipped.
LONGER_NAME_HELP = """\
FLAGS
  --model, -m string        Model to use in the format provider/model#variant
  --variant-dir string      Where a run stores something else
  --standalone              Run with a private server instead of the background service
"""
# The flag is advertised. The model line does not document the hash form.
OLD_HELP = """\
FLAGS
  --model, -m string        Model to use
  --variant string          Reasoning effort variant
  --standalone              Run with a private server instead of the background service
"""
# Both forms are documented. The flag wins and the argv stays as written.
BOTH_HELP = """\
FLAGS
  --model, -m string        Model to use in the format provider/model#variant
  --variant string          Reasoning effort variant
  --standalone              Run with a private server instead of the background service
"""
# `#variant` appears, but not as the `--variant` flag and not as the model form.
SUBSTRING_HELP = """\
FLAGS
  --model, -m string        Model id
  --format string           the notes mention #variant only
"""
NEITHER_HELP = """\
FLAGS
  --model, -m string        Model to use
  --format choice           Output format
"""

FAKE_OPENCODE = (
    f"#!{sys.executable}\n"
    + """\
import os
import sys

if sys.argv[1:] == ["run", "--help"]:
    sys.stdout.write(os.environ.get("FAKE_HELP", ""))
else:
    sys.stdout.write("ok\\n")
"""
)


def _install(tmp_path: Path, help_text: str) -> tuple[Path, dict[str, str]]:
    binary = tmp_path / "opencode"
    binary.write_text(FAKE_OPENCODE, encoding="utf-8")
    binary.chmod(0o755)
    return binary, {"FAKE_HELP": help_text}


def _prepare(
    binary: Path, env: dict[str, str], argv: list[str]
) -> tuple[dict[str, str], PreparedCommand]:
    adapter = get_adapter("opencode")
    request = adapter.parse(argv, env, Path("/nonexistent"))
    data = adapter.preflight(request, str(binary), env)
    return data, adapter.prepare(request, str(binary), b"prompt\n", env, data)


def _route_argv(*extra: str, model: str = MODEL) -> list[str]:
    """Shim argv a route renders for a positional opencode model plus an effort."""
    return [model, "prompt.md", *extra]


def _has_variant(argv: list[str]) -> bool:
    return any(argument == "--variant" or argument.startswith("--variant=") for argument in argv)


def _model_values(argv: list[str]) -> list[str]:
    found: list[str] = []
    previous = ""
    for argument in argv:
        if previous in ("-m", "--model"):
            found.append(argument)
        elif argument.startswith("-m=") or argument.startswith("--model="):
            found.append(argument.split("=", 1)[1])
        previous = argument
    return found


def test_new_help_translates_route_effort_to_model_variant(tmp_path: Path) -> None:
    """A route effort of high becomes provider/model#high and drops --variant."""
    binary, env = _install(tmp_path, NEW_HELP)
    data, prepared = _prepare(binary, env, _route_argv("--title", "t", "--variant", "high"))
    assert data["effortForm"] == "#variant"
    assert data["modelVariant"] == "provider/model#variant"
    assert "variantFlag" not in data
    assert prepared.argv == [
        str(binary),
        "run",
        "--format",
        "json",
        "-m",
        "provider/model#high",
        "--standalone",
        "--title",
        "t",
    ]
    assert not _has_variant(prepared.argv)
    assert prepared.sanitized_args == prepared.argv[1:]


@pytest.mark.parametrize("help_text", [NEW_HELP, LONGER_NAME_HELP], ids=["v2.4.3", "longer-name"])
def test_advertised_hash_form_translates_opencode_variant_effort(
    tmp_path: Path, help_text: str
) -> None:
    binary, env = _install(tmp_path, help_text)
    data, prepared = _prepare(binary, env, _route_argv("--variant", "high"))
    assert data["effortForm"] == "#variant"
    assert not _has_variant(prepared.argv)
    assert prepared.argv[prepared.argv.index("-m") + 1] == "provider/model#high"


@pytest.mark.parametrize(
    "help_text",
    [OLD_HELP, BOTH_HELP],
    ids=["flag-only", "flag-and-hash-form"],
)
def test_old_help_advertising_variant_keeps_opencode_argv(tmp_path: Path, help_text: str) -> None:
    binary, env = _install(tmp_path, help_text)
    data, prepared = _prepare(binary, env, _route_argv("--variant", "high"))
    assert data["variantFlag"] == "--variant"
    assert data["effortForm"] == "--variant"
    if help_text == BOTH_HELP:
        assert data["modelVariant"] == "provider/model#variant"
    else:
        assert "modelVariant" not in data
    assert prepared.argv == [
        str(binary),
        "run",
        "--format",
        "json",
        "-m",
        MODEL,
        "--standalone",
        "--variant",
        "high",
    ]


def test_failed_opencode_help_probe_keeps_variant_argv(tmp_path: Path) -> None:
    binary, env = _install(tmp_path, NEW_HELP)
    missing = tmp_path / "missing" / "opencode"
    data, prepared = _prepare(missing, env, _route_argv("--variant", "high"))
    assert data == {}
    assert prepared.argv == [
        str(missing),
        "run",
        "--format",
        "json",
        "-m",
        MODEL,
        "--variant",
        "high",
    ]


@pytest.mark.parametrize(
    "help_text",
    [SUBSTRING_HELP, NEITHER_HELP, ""],
    ids=["hash-substring", "neither-form", "empty-help"],
)
def test_help_without_either_effort_form_keeps_variant(tmp_path: Path, help_text: str) -> None:
    binary, env = _install(tmp_path, help_text)
    data, prepared = _prepare(binary, env, _route_argv("--variant", "high"))
    assert "effortForm" not in data
    assert "variantFlag" not in data
    assert "modelVariant" not in data
    assert prepared.argv == [
        str(binary),
        "run",
        "--format",
        "json",
        "-m",
        MODEL,
        "--variant",
        "high",
    ]


@pytest.mark.parametrize(
    ("model", "extra", "expected_model"),
    [
        ("other/model", ("-m", "provider/model", "--variant", "high"), "provider/model#high"),
        (MODEL, ("--variant=high",), "provider/model#high"),
        (MODEL, ("--model", MODEL, "--variant", "high"), "provider/model#high"),
        (MODEL, ("--model=provider/model", "--variant=high"), "provider/model#high"),
        # An explicit #x wins. The flag is dropped and the suffix is not repeated.
        ("provider/model#x", ("--variant", "high"), "provider/model#x"),
        ("other/model", ("-m", "provider/model#x", "--variant=high"), "provider/model#x"),
        (MODEL, ("--model=provider/model#x", "--variant", "high"), "provider/model#x"),
    ],
)
def test_variant_spellings_translate_without_double_suffix(
    tmp_path: Path, model: str, extra: tuple[str, ...], expected_model: str
) -> None:
    binary, env = _install(tmp_path, NEW_HELP)
    data, prepared = _prepare(binary, env, _route_argv(*extra, model=model))
    assert data["effortForm"] == "#variant"
    assert not _has_variant(prepared.argv)
    assert expected_model in _model_values(prepared.argv)
    assert "provider/model#x#high" not in _model_values(prepared.argv)


def test_workflow_opencode_effort_is_rewritten_like_a_route(tmp_path: Path) -> None:
    """workflow_args still emits --variant; prepare applies the installed form."""
    binary, env = _install(tmp_path, NEW_HELP)
    prompt = tmp_path / "prompt.md"
    prompt.write_text("go\n", encoding="utf-8")
    shim_argv = get_adapter("opencode").workflow_args(MODEL, "high", prompt)
    assert shim_argv == [MODEL, str(prompt), "--variant", "high"]
    data, prepared = _prepare(binary, env, shim_argv)
    assert data["effortForm"] == "#variant"
    assert not _has_variant(prepared.argv)
    assert prepared.argv == [
        str(binary),
        "run",
        "--format",
        "json",
        "-m",
        "provider/model#high",
        "--standalone",
    ]


def _record(sandbox: ShimSandbox) -> dict[str, object]:
    directories = sandbox.run_directories()
    assert len(directories) == 1
    loaded: dict[str, object] = json.loads(
        (directories[0] / "result.json").read_text(encoding="utf-8")
    )
    return loaded


def test_route_effort_run_record_uses_the_model_variant() -> None:
    sandbox = ShimSandbox()
    try:
        sandbox.write_routes(
            {
                "schemaVersion": 1,
                "defaults": {"harness": "opencode", "endpointHarness": "qwen"},
                "models": {
                    "effortroute": {
                        "model": MODEL,
                        "harness": "opencode",
                        "effort": "high",
                    }
                },
            }
        )
        sandbox.install_harness("opencode")
        prompt = sandbox.prompt()
        result = sandbox.run_route(
            ["effortroute", str(prompt)],
            env=sandbox.environment(FAKE_HELP=NEW_HELP),
        )
        assert result.returncode == 0, result.stderr
        expected = ["run", "--format", "json", "-m", "provider/model#high", "--standalone"]
        assert sandbox.captured_args() == expected
        assert _record(sandbox)["arguments"] == expected
    finally:
        sandbox.cleanup()


def test_workflow_dispatch_effort_run_record_uses_the_model_variant() -> None:
    sandbox = ShimSandbox()
    try:
        sandbox.install_harness("opencode")
        prompt = sandbox.prompt()
        shim_argv = get_adapter("opencode").workflow_args(MODEL, "high", prompt)
        result = sandbox.run(
            "opencode",
            shim_argv,
            env=sandbox.environment(FAKE_HELP=NEW_HELP),
        )
        assert result.returncode == 0, result.stderr
        expected = ["run", "--format", "json", "-m", "provider/model#high", "--standalone"]
        assert sandbox.captured_args() == expected
        record = _record(sandbox)
        assert record["arguments"] == expected
        assert "--variant" not in record["arguments"]
    finally:
        sandbox.cleanup()
