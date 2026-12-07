"""``pitwall agents shell-init`` and the generated ``pwcd`` wrappers (audit C20)."""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
from pathlib import Path

import pytest

from pitwall.agents import shell_init
from tests.agents.shim_test_support import PITWALL

SHELLS = ("bash", "zsh", "fish")
SHELL_PARAMS = [
    pytest.param(
        shell,
        marks=pytest.mark.skipif(shutil.which(shell) is None, reason=f"{shell} is not installed"),
    )
    for shell in SHELLS
]
SYNTAX_FLAG = {"bash": "-n", "zsh": "-n", "fish": "--no-execute"}


def test_render_names_the_wrapper_pieces() -> None:
    for shell in SHELLS:
        text = shell_init.render(shell)
        assert "pwcd" in text
        assert "mktemp" in text
        assert "PITWALL_AGENTS_CD_FILE" in text


def test_render_rejects_an_unknown_shell() -> None:
    with pytest.raises(ValueError):
        shell_init.render("tcsh")


def test_quiet_drops_only_the_leading_comments() -> None:
    for shell in SHELLS:
        loud = shell_init.render(shell)
        quiet = shell_init.render(shell, quiet=True)
        assert loud.startswith("#")
        assert not quiet.startswith("#")
        body = "\n".join(line for line in loud.splitlines() if not line.startswith("#"))
        assert quiet.splitlines() == body.splitlines()


def run_cli(tmp_path: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(PITWALL), "agents", "shell-init", *args],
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


def test_cli_prints_the_wrapper_only(tmp_path: Path) -> None:
    result = run_cli(tmp_path, "bash")

    assert result.returncode == 0
    assert result.stdout == shell_init.render("bash")
    assert result.stderr == ""


def test_cli_quiet_prints_the_body_only(tmp_path: Path) -> None:
    result = run_cli(tmp_path, "zsh", "--quiet")

    assert result.returncode == 0
    assert result.stdout == shell_init.render("zsh", quiet=True)
    assert result.stderr == ""


def test_cli_rejects_an_unknown_shell(tmp_path: Path) -> None:
    result = run_cli(tmp_path, "tcsh")

    assert result.returncode == 2


def write_wrapper(tmp_path: Path, shell: str) -> Path:
    suffix = ".fish" if shell == "fish" else ".sh"
    path = tmp_path / f"pwcd{suffix}"
    path.write_text(shell_init.render(shell, quiet=True), encoding="utf-8")
    return path


def write_stub(tmp_path: Path, *, target: Path | None, status: int = 0) -> Path:
    directory = tmp_path / "bin"
    directory.mkdir()
    stub = directory / "pitwall"
    body = "#!/bin/sh\n"
    if target is not None:
        body += f"printf '%s\\n' {shlex.quote(str(target))} > \"$PITWALL_AGENTS_CD_FILE\"\n"
    body += f"exit {status}\n"
    stub.write_text(body, encoding="utf-8")
    stub.chmod(0o755)
    return directory


def shell_script(shell: str, wrapper: Path, start: Path) -> str:
    if shell == "fish":
        return (
            f"source {shlex.quote(str(wrapper))}\n"
            f"cd {shlex.quote(str(start))}\n"
            "pwcd x\n"
            "set -l rc $status\n"
            'printf "STATUS=%s\\n" $rc\n'
            'printf "PWD=%s\\n" $PWD\n'
        )
    return (
        f". {shlex.quote(str(wrapper))}\n"
        f"cd {shlex.quote(str(start))}\n"
        "pwcd x\n"
        'printf "STATUS=%s\\n" "$?"\n'
        'printf "PWD=%s\\n" "$PWD"\n'
    )


def run_shell(shell: str, tmp_path: Path, script: str, tmpdir: Path, bindir: Path) -> str:
    if shell == "fish":
        command = [shell, "--no-config", "-c", script]
    elif shell == "zsh":
        command = [shell, "-f", "-c", script]
    else:
        command = [shell, "--noprofile", "--norc", "-c", script]
    result = subprocess.run(
        command,
        capture_output=True,
        text=True,
        env={
            "HOME": str(tmp_path / "home"),
            "PATH": f"{bindir}:{os.environ.get('PATH', '')}",
            "TMPDIR": str(tmpdir),
        },
        check=False,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout


def parse(stdout: str) -> tuple[str, str]:
    status = next(line for line in stdout.splitlines() if line.startswith("STATUS="))
    pwd = next(line for line in stdout.splitlines() if line.startswith("PWD="))
    return status.removeprefix("STATUS="), pwd.removeprefix("PWD=")


@pytest.mark.parametrize("shell", SHELL_PARAMS)
def test_rendered_wrapper_parses(tmp_path: Path, shell: str) -> None:
    wrapper = write_wrapper(tmp_path, shell)

    result = subprocess.run(
        [shell, SYNTAX_FLAG[shell], str(wrapper)],
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )

    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("shell", SHELL_PARAMS)
def test_pwcd_changes_into_the_stub_target(tmp_path: Path, shell: str) -> None:
    wrapper = write_wrapper(tmp_path, shell)
    target = tmp_path / "target"
    target.mkdir()
    start = tmp_path / "start"
    start.mkdir()
    bindir = write_stub(tmp_path, target=target)
    tmpdir = tmp_path / "tmpdir"
    tmpdir.mkdir()

    status, pwd = parse(
        run_shell(shell, tmp_path, shell_script(shell, wrapper, start), tmpdir, bindir)
    )

    assert status == "0"
    assert pwd == str(target)
    assert list(tmpdir.iterdir()) == []


@pytest.mark.parametrize("shell", SHELL_PARAMS)
def test_pwcd_keeps_the_tool_status_and_the_directory(tmp_path: Path, shell: str) -> None:
    wrapper = write_wrapper(tmp_path, shell)
    start = tmp_path / "start"
    start.mkdir()
    bindir = write_stub(tmp_path, target=None, status=3)
    tmpdir = tmp_path / "tmpdir"
    tmpdir.mkdir()

    status, pwd = parse(
        run_shell(shell, tmp_path, shell_script(shell, wrapper, start), tmpdir, bindir)
    )

    assert status == "3"
    assert pwd == str(start)
    assert list(tmpdir.iterdir()) == []


@pytest.mark.parametrize("shell", SHELL_PARAMS)
def test_pwcd_reports_a_failed_directory_change(tmp_path: Path, shell: str) -> None:
    wrapper = write_wrapper(tmp_path, shell)
    target = tmp_path / "missing-target"
    start = tmp_path / "start"
    start.mkdir()
    bindir = write_stub(tmp_path, target=target)
    tmpdir = tmp_path / "tmpdir"
    tmpdir.mkdir()

    status, pwd = parse(
        run_shell(shell, tmp_path, shell_script(shell, wrapper, start), tmpdir, bindir)
    )

    assert status != "0"
    assert pwd == str(start)
    assert list(tmpdir.iterdir()) == []


@pytest.mark.parametrize("shell", SHELL_PARAMS)
def test_pwcd_handles_a_target_with_a_space(tmp_path: Path, shell: str) -> None:
    wrapper = write_wrapper(tmp_path, shell)
    target = tmp_path / "with space" / "target dir"
    target.mkdir(parents=True)
    start = tmp_path / "start"
    start.mkdir()
    bindir = write_stub(tmp_path, target=target)
    tmpdir = tmp_path / "tmpdir"
    tmpdir.mkdir()

    status, pwd = parse(
        run_shell(shell, tmp_path, shell_script(shell, wrapper, start), tmpdir, bindir)
    )

    assert status == "0"
    assert pwd == str(target)
    assert list(tmpdir.iterdir()) == []
