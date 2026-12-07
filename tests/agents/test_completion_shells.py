"""The generated completion scripts are valid shell and really complete (audit C21)."""

from __future__ import annotations

import shlex
import shutil
import subprocess
from pathlib import Path

import pytest

from pitwall.agents import completion
from pitwall.agents.cli import build_parser
from pitwall.cli import GROUPS

SHELLS = ("bash", "zsh", "fish")
SYNTAX_FLAG = {"bash": "-n", "zsh": "-n", "fish": "--no-execute"}
SHELL_PARAMS = [
    pytest.param(
        shell,
        marks=pytest.mark.skipif(shutil.which(shell) is None, reason=f"{shell} is not installed"),
    )
    for shell in SHELLS
]
GROUPS_ARG = [name for name, _module, _function in GROUPS]


def write_script(tmp_path: Path, shell: str) -> Path:
    suffix = ".fish" if shell == "fish" else ".sh"
    path = tmp_path / f"pitwall-completion{suffix}"
    path.write_text(completion.render(shell, build_parser(), groups=GROUPS_ARG), encoding="utf-8")
    return path


@pytest.mark.parametrize("shell", SHELL_PARAMS)
def test_generated_script_parses(tmp_path: Path, shell: str) -> None:
    script = write_script(tmp_path, shell)

    result = subprocess.run(
        [shell, SYNTAX_FLAG[shell], str(script)],
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )

    assert result.returncode == 0, result.stderr


def bash_completions(tmp_path: Path, words: tuple[str, ...], cword: int) -> list[str]:
    script = write_script(tmp_path, "bash")
    command = (
        f". {shlex.quote(str(script))}\n"
        "COMP_WORDS=(" + " ".join(shlex.quote(word) for word in words) + ")\n"
        f"COMP_CWORD={cword}\n"
        "_pitwall_complete\n"
        'printf "%s\\n" "${COMPREPLY[@]}"\n'
    )
    result = subprocess.run(
        ["bash", "--noprofile", "--norc", "-c", command],
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    return [line for line in result.stdout.splitlines() if line]


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash is not installed")
def test_bash_completes_nested_options(tmp_path: Path) -> None:
    replies = bash_completions(tmp_path, ("pitwall", "agents", "runs", "merge", "--"), 4)

    assert "--abort" in replies
    assert "--resume" in replies
    assert "--trust" not in replies


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash is not installed")
def test_bash_completes_runs_subcommands(tmp_path: Path) -> None:
    replies = bash_completions(tmp_path, ("pitwall", "agents", "runs", ""), 3)

    for word in ("merge", "land", "list", "path"):
        assert word in replies


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash is not installed")
def test_bash_completes_groups_before_agents(tmp_path: Path) -> None:
    replies = bash_completions(tmp_path, ("pitwall", ""), 1)

    for word in ("agents", "models", "gateway"):
        assert word in replies
