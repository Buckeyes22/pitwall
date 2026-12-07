"""``--verbose`` git echo for ``runs merge`` and ``runs land`` (audit item C35).

With the flag, every git command run through ``workspace._run_git`` prints
``+ git <shell-quoted argv>`` to stderr before it runs. Without it, stderr stays
clean. The environment seam is process-local and restored when the command
returns.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from pitwall.agents.cli import _runs_deliver, _runs_land, _runs_merge
from pitwall.agents.evidence import EvidenceStore, GateRunLog
from pitwall.agents.merge import ensure_integration, integration_branch_name
from pitwall.agents.queue_store import QueueStore, queue_directory
from pitwall.agents.workspace import prepare_isolated_worktree
from tests.agents.test_landing import (
    BASE_BRANCH,
    QUEUE_ID,
    git,
    make_config,
    make_repo,
    prepare_merged_task,
)

DISPATCH_ID = "11111111-1111-4111-8111-111111111111"
GREEN = "raise SystemExit(0)"
ECHO_ENV = "PITWALL_AGENTS_GIT_ECHO"


def prepare_repo(root: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, dict[str, str]]:
    repo = make_repo(root / "repo")
    env = {
        "PITWALL_AGENTS_STATE_HOME": str(root / "state"),
        "XDG_CONFIG_HOME": str(root / "config"),
        "HOME": str(root / "home"),
        "PYTHONPYCACHEPREFIX": str(root / "pycache"),
        "PATH": os.environ.get("PATH", ""),
    }
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.chdir(repo)
    QueueStore(env, repo).set_config("gates", {"quick": [[sys.executable, "-c", GREEN]]})
    return repo, env


def prepare_landable(env: dict[str, str], repo: Path) -> str:
    store = EvidenceStore(queue_directory(env, repo))
    log = GateRunLog(queue_directory(env, repo))
    return prepare_merged_task(env, repo, store, log, make_config())


def echoed(out: str) -> list[str]:
    return [line for line in out.splitlines() if line.startswith("+ git ")]


def test_land_verbose_echoes_git_and_leaves_the_variable_unset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, env = prepare_repo(tmp_path, monkeypatch)
    prepare_landable(env, repo)
    monkeypatch.delenv(ECHO_ENV, raising=False)
    capsys.readouterr()

    rc = _runs_land(QUEUE_ID, verbose=True)

    out = capsys.readouterr()
    assert rc == 0, out.out + out.err
    lines = echoed(out.err)
    assert lines
    assert all(line.startswith("+ git ") for line in out.err.splitlines() if line)
    assert any(line.startswith("+ git merge --ff-only ") for line in lines)
    assert ECHO_ENV not in os.environ


def test_land_without_verbose_does_not_echo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, env = prepare_repo(tmp_path, monkeypatch)
    prepare_landable(env, repo)
    monkeypatch.delenv(ECHO_ENV, raising=False)
    capsys.readouterr()

    rc = _runs_land(QUEUE_ID)

    out = capsys.readouterr()
    assert rc == 0, out.out + out.err
    assert "+ git" not in out.err


def test_land_without_verbose_does_not_echo_even_when_the_variable_is_not_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, env = prepare_repo(tmp_path, monkeypatch)
    prepare_landable(env, repo)
    monkeypatch.setenv(ECHO_ENV, "0")
    capsys.readouterr()

    rc = _runs_land(QUEUE_ID)

    out = capsys.readouterr()
    assert rc == 0, out.out + out.err
    assert not echoed(out.err)


def test_land_verbose_restores_a_previously_set_variable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, env = prepare_repo(tmp_path, monkeypatch)
    prepare_landable(env, repo)
    monkeypatch.setenv(ECHO_ENV, "0")
    capsys.readouterr()

    rc = _runs_land(QUEUE_ID, verbose=True)

    out = capsys.readouterr()
    assert rc == 0, out.out + out.err
    assert echoed(out.err)
    assert os.environ[ECHO_ENV] == "0"


def test_merge_verbose_echoes_git_and_keeps_the_first_stdout_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, env = prepare_repo(tmp_path, monkeypatch)
    worktree = Path(prepare_isolated_worktree(env, DISPATCH_ID, repo).path)
    (worktree / "change.txt").write_text("change\n", encoding="utf-8")
    delivered = _runs_deliver(DISPATCH_ID)
    assert delivered == 0
    ensure_integration(env, repo, queue_id=QUEUE_ID, base_sha=git(repo, "rev-parse", BASE_BRANCH))
    capsys.readouterr()

    rc = _runs_merge(DISPATCH_ID, False, QUEUE_ID, verbose=True)

    out = capsys.readouterr()
    assert rc == 0, out.out + out.err
    lines = echoed(out.err)
    assert lines
    assert all(line.startswith("+ git ") for line in out.err.splitlines() if line)
    tip = git(repo, "rev-parse", integration_branch_name(QUEUE_ID))
    assert out.out.splitlines()[0] == f"status=merged tip={tip}"
