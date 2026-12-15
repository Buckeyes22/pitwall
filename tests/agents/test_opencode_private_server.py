"""opencode dispatches keep a private server, so a stop, timeout or kill ends the session."""

from __future__ import annotations

import json
import sys
from collections.abc import Sequence
from pathlib import Path

import pytest

from pitwall.agents.harnesses import get_adapter
from pitwall.agents.harnesses.base import PreparedCommand
from tests.agents.shim_test_support import ShimSandbox

MODEL = "test-provider/test-model"
RESTRICTED = {"PITWALL_AGENTS_UNRESTRICTED": "0"}
UNRESTRICTED = {"PITWALL_AGENTS_UNRESTRICTED": "1"}
URL = "http://127.0.0.1:1"
# (environment, permission flag the shim adds under it)
MODES = [
    pytest.param(RESTRICTED, None, id="restricted"),
    pytest.param({}, None, id="unset"),
    pytest.param(UNRESTRICTED, "--auto", id="unrestricted"),
]
# Excerpt of `opencode run --help` on v2.4.3, which lists the flag.
HELP_2_4_3 = """\
FLAGS
  --model, -m string        Model to use in the format provider/model#variant
  --format choice           Output format (choices: default, json)
  --auto                    Auto-approve permissions that are not explicitly denied

GLOBAL FLAGS
  --print-logs          Print logs to stderr (server logs require --standalone)
  --standalone          Run with a private server instead of the background service
  --server string       Connect to a server URL instead of the background service
"""

# A fake opencode: every invocation is logged, `run --help` answers from FAKE_HELP, and
# any other invocation drains the prompt and answers.
FAKE_OPENCODE = (
    f"#!{sys.executable}\n"
    + """\
import os
import sys

with open(os.environ["FAKE_CALLS"], "a", encoding="utf-8") as log:
    log.write(" ".join(sys.argv[1:]) + "\\n")
if sys.argv[1:] == ["run", "--help"]:
    sys.stdout.write(os.environ["FAKE_HELP"])
else:
    sys.stdin.read()
    sys.stdout.write("answer\\n")
"""
)


def _install(tmp_path: Path, help_text: str) -> tuple[Path, dict[str, str]]:
    """A fake opencode under ``tmp_path``, and the environment it reads its help from."""
    binary = tmp_path / "opencode"
    binary.write_text(FAKE_OPENCODE, encoding="utf-8")
    binary.chmod(0o755)
    return binary, {"FAKE_CALLS": str(tmp_path / "calls.log"), "FAKE_HELP": help_text}


def _dispatch(
    binary: Path, env: dict[str, str], *extra: str
) -> tuple[dict[str, str], PreparedCommand]:
    """Preflight and prepare one dispatch; of the run itself the adapter launches the probe only."""
    adapter = get_adapter("opencode")
    request = adapter.parse([MODEL, "prompt.md", *extra], env, Path("/nonexistent"))
    data = adapter.preflight(request, str(binary), env)
    return data, adapter.prepare(request, str(binary), b"prompt\n", env, data)


def _previous_argv(binary: Path, extra: Sequence[str], permission: str | None) -> list[str]:
    """The argv `prepare` built before the private-server flag existed."""
    managed = ["run", "--format", "json", "-m", MODEL]
    return [str(binary), *managed, *([permission] if permission else []), *extra]


def _calls(env: dict[str, str]) -> list[str]:
    """One line per fake invocation: its arguments, without the binary."""
    return Path(env["FAKE_CALLS"]).read_text(encoding="utf-8").splitlines()


@pytest.mark.parametrize("mode, permission", MODES)
def test_advertised_standalone_is_added_once_in_every_mode(
    tmp_path: Path, mode: dict[str, str], permission: str | None
) -> None:
    binary, fake = _install(tmp_path, HELP_2_4_3)
    env = {**fake, **mode}
    data, prepared = _dispatch(binary, env, "--title", "t")
    assert prepared.argv == [
        str(binary),
        "run",
        "--format",
        "json",
        "-m",
        MODEL,
        "--standalone",
        *([permission] if permission else []),
        "--title",
        "t",
    ]
    assert prepared.argv.count("--standalone") == 1
    # The run records the sanitized argv, flag included.
    assert prepared.sanitized_args == prepared.argv[1:]
    assert data == {
        "privateServer": "--standalone",
        **({"permissionFlag": permission} if permission else {}),
    }
    assert get_adapter("opencode").policy_profile(mode, data) == (
        "unrestricted" if permission else "cli-policy"
    )
    assert _calls(env) == ["run --help"]


def test_flag_follows_the_managed_model_or_the_format_flag(tmp_path: Path) -> None:
    binary, fake = _install(tmp_path, HELP_2_4_3)
    env = {**fake, **RESTRICTED}
    _, default_model = _dispatch(binary, env)
    assert default_model.argv == [
        str(binary),
        "run",
        "--format",
        "json",
        "-m",
        MODEL,
        "--standalone",
    ]
    _, own_model = _dispatch(binary, env, "-m", "picked", "--title", "t")
    assert own_model.argv == [
        str(binary),
        "run",
        "--format",
        "json",
        "--standalone",
        "-m",
        "picked",
        "--title",
        "t",
    ]


@pytest.mark.parametrize(
    "extra",
    [
        pytest.param(("--server", URL), id="--server URL"),
        pytest.param((f"--server={URL}",), id="--server=URL"),
        pytest.param(("--attach", URL), id="--attach URL"),
        pytest.param((f"--attach={URL}",), id="--attach=URL"),
    ],
)
def test_caller_server_flag_is_respected(tmp_path: Path, extra: tuple[str, ...]) -> None:
    binary, fake = _install(tmp_path, HELP_2_4_3)
    env = {**fake, **RESTRICTED}
    data, prepared = _dispatch(binary, env, *extra)
    assert data == {}
    assert prepared.argv == _previous_argv(binary, extra, None)


def test_caller_standalone_is_not_duplicated(tmp_path: Path) -> None:
    binary, fake = _install(tmp_path, HELP_2_4_3)
    env = {**fake, **UNRESTRICTED}
    data, prepared = _dispatch(binary, env, "--standalone", "--title", "t")
    assert data == {"permissionFlag": "--auto"}
    assert prepared.argv == [
        str(binary),
        "run",
        "--format",
        "json",
        "-m",
        MODEL,
        "--auto",
        "--standalone",
        "--title",
        "t",
    ]
    assert prepared.argv.count("--standalone") == 1


@pytest.mark.parametrize(
    "help_text",
    [
        pytest.param("usage: opencode run --auto\n", id="older-opencode"),
        pytest.param(
            "  --auto                    Auto-approve permissions that are not explicitly denied\n"
            "  --standalone-dir string   Where the run keeps its server\n",
            id="longer-name",
        ),
    ],
)
@pytest.mark.parametrize("mode, permission", MODES)
def test_help_without_the_flag_keeps_the_previous_argv(
    tmp_path: Path, mode: dict[str, str], permission: str | None, help_text: str
) -> None:
    binary, fake = _install(tmp_path, help_text)
    env = {**fake, **mode}
    data, prepared = _dispatch(binary, env, "--title", "t")
    assert data == ({"permissionFlag": permission} if permission else {})
    assert prepared.argv == _previous_argv(binary, ("--title", "t"), permission)
    assert prepared.sanitized_args == prepared.argv[1:]
    assert _calls(env) == ["run --help"]


@pytest.mark.parametrize("broken", ["missing", "not-executable"])
@pytest.mark.parametrize("mode, permission", MODES)
def test_failed_probe_keeps_the_previous_argv(
    tmp_path: Path, mode: dict[str, str], permission: str | None, broken: str
) -> None:
    binary, fake = _install(tmp_path, HELP_2_4_3)
    if broken == "missing":
        binary = tmp_path / "missing" / "opencode"
    else:
        binary.chmod(0o644)
    env = {**fake, **mode}
    data, prepared = _dispatch(binary, env, "--title", "t")
    assert data == {}
    # An unrestricted request gets no permission flag either: nothing was learned.
    assert prepared.argv == _previous_argv(binary, ("--title", "t"), None)
    assert not Path(env["FAKE_CALLS"]).exists()


@pytest.mark.parametrize("advertised", ["--dangerously-skip-permissions", "--auto"])
def test_permission_flag_comes_from_the_same_single_probe(tmp_path: Path, advertised: str) -> None:
    binary, fake = _install(tmp_path, f"usage: opencode run {advertised} --standalone\n")
    env = {**fake, **UNRESTRICTED}
    data, prepared = _dispatch(binary, env)
    assert data == {"permissionFlag": advertised, "privateServer": "--standalone"}
    assert prepared.argv == [
        str(binary),
        "run",
        "--format",
        "json",
        "-m",
        MODEL,
        "--standalone",
        advertised,
    ]
    assert _calls(env) == ["run --help"]


@pytest.mark.parametrize("mode, permission", MODES)
def test_run_record_shows_the_flag(mode: dict[str, str], permission: str | None) -> None:
    """Through the installed shim: the harness receives the flag and the run record lists it."""
    sandbox = ShimSandbox()
    try:
        sandbox.install_harness("opencode")
        prompt = sandbox.prompt()
        result = sandbox.run(
            "opencode",
            [MODEL, str(prompt)],
            env=sandbox.environment(FAKE_HELP=HELP_2_4_3, **mode),
        )
        assert result.returncode == 0, result.stderr
        expected = [
            "run",
            "--format",
            "json",
            "-m",
            MODEL,
            "--standalone",
            *([permission] if permission else []),
        ]
        assert sandbox.captured_args() == expected
        record = json.loads(
            (sandbox.run_directories()[0] / "result.json").read_text(encoding="utf-8")
        )
        assert record["arguments"] == expected
    finally:
        sandbox.cleanup()
