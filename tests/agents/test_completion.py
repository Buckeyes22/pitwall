"""``pitwall agents completion`` and the parser-generated completion scripts (audit C21)."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from pitwall.agents import completion
from pitwall.agents.cli import build_parser
from pitwall.cli import GROUPS
from tests.agents.shim_test_support import PITWALL

SHELLS = ("bash", "zsh", "fish")
GROUPS_ARG = [name for name, _module, _function in GROUPS]


def tree() -> dict[tuple[str, ...], completion.Node]:
    return {node.path: node for node in completion._walk(build_parser())}


def test_walk_finds_every_command_level() -> None:
    nodes = tree()

    merge = nodes[("runs", "merge")]
    assert {"--abort", "--resume", "--json", "--verbose"} <= set(merge.options)
    sync = nodes[("queue", "config", "sync")]
    assert "--trust" in sync.options
    shell_init = nodes[("shell-init",)]
    assert {"bash", "zsh", "fish"} <= set(shell_init.choices)
    prune = nodes[("worktrees", "prune")]
    assert "--dry-run" in prune.options
    assert {"dispatch", "runs", "queue", "worktrees"} <= set(nodes[()].subcommands)
    assert {"merge", "land", "list", "path"} <= set(nodes[("runs",)].subcommands)


def test_walk_omits_hidden_commands() -> None:
    nodes = tree()

    offered = {name for node in nodes.values() for name in node.subcommands}
    assert "_shim" not in offered
    assert "_steer-gate" not in offered
    assert not [path for path in nodes if any(part.startswith("_") for part in path)]


def test_render_mentions_tree_words_in_every_shell() -> None:
    parser = build_parser()

    for shell in SHELLS:
        text = completion.render(shell, parser, groups=GROUPS_ARG)
        for word in ("agents", "--abort", "--resume", "--trust", "--dry-run", "bash"):
            assert word in text, (shell, word)


def test_render_registers_the_pitwall_command() -> None:
    parser = build_parser()

    bash = completion.render("bash", parser, groups=GROUPS_ARG)
    zsh = completion.render("zsh", parser, groups=GROUPS_ARG)
    fish = completion.render("fish", parser, groups=GROUPS_ARG)

    assert "complete -F _pitwall_complete pitwall" in bash
    assert zsh.startswith("#compdef pitwall\n")
    assert "-c pitwall" in fish


def test_render_is_generated_not_static() -> None:
    parser = argparse.ArgumentParser(prog="demo")
    commands = parser.add_subparsers(dest="command", required=True)
    thing = commands.add_parser("thing")
    thing.add_argument("--before", action="store_true")
    before = {shell: completion.render(shell, parser) for shell in SHELLS}

    thing.add_argument("--added-now", action="store_true")
    after = {shell: completion.render(shell, parser) for shell in SHELLS}

    for shell in SHELLS:
        assert "--added-now" not in before[shell]
        assert "--added-now" in after[shell]


def test_render_rejects_an_unknown_shell() -> None:
    with pytest.raises(ValueError):
        completion.render("tcsh", build_parser())


def test_render_drops_words_a_shell_would_reinterpret() -> None:
    parser = argparse.ArgumentParser(prog="x")
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run")
    run.add_argument(
        "--mode",
        choices=["$(touch pwned-q84)", "odd a b word", ";rm-q84", "`id-q84`", "safe-value"],
    )
    run.add_argument("--weird $(touch pwned-q84) ;rm-q84", action="store_true")
    unsafe = ("$(touch pwned-q84)", "odd a b word", ";rm-q84", "`id-q84`")

    for shell in SHELLS:
        text = completion.render(shell, parser, groups=["$(touch pwned-q84)", "agents"])

        for word in unsafe:
            assert word not in text, (shell, word)
        for word in ("run", "--mode", "safe-value", "agents"):
            assert word in text, (shell, word)


def run_cli(tmp_path: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(PITWALL), "agents", "completion", *args],
        capture_output=True,
        text=True,
        env={
            "HOME": str(tmp_path / "home"),
            "PATH": os.environ.get("PATH", ""),
            "PYTHONPYCACHEPREFIX": str(tmp_path / "pycache"),
        },
        check=False,
        timeout=120,
    )


def test_cli_prints_the_script_only(tmp_path: Path) -> None:
    result = run_cli(tmp_path, "bash")

    assert result.returncode == 0
    assert result.stdout == completion.render("bash", build_parser(), groups=GROUPS_ARG)
    assert result.stderr == ""


@pytest.mark.parametrize("shell", SHELLS)
def test_cli_serves_every_shell(tmp_path: Path, shell: str) -> None:
    result = run_cli(tmp_path, shell)

    assert result.returncode == 0
    assert result.stdout.startswith("#")
    assert result.stderr == ""


def test_cli_rejects_an_unknown_shell(tmp_path: Path) -> None:
    result = run_cli(tmp_path, "tcsh")

    assert result.returncode == 2


def test_module_imports_only_the_standard_library() -> None:
    code = (
        "import json, sys\n"
        "import pitwall.agents.completion\n"
        "names = {name.split('.')[0] for name in sys.modules}\n"
        "extra = sorted(\n"
        "    name\n"
        "    for name in names - set(sys.stdlib_module_names) - {'pitwall'}\n"
        "    if not name.startswith('_')\n"
        ")\n"
        "print(json.dumps(extra))\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True, timeout=120
    )

    assert json.loads(result.stdout) == []


def test_shim_entry_paths_never_import_completion(tmp_path: Path) -> None:
    for command in ("_shim", "_steer-gate"):
        result = subprocess.run(
            [sys.executable, "-X", "importtime", "-m", "pitwall", "agents", command, "--help"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path)},
            check=False,
            timeout=120,
        )
        assert "| pitwall.agents.completion" not in result.stderr, command
