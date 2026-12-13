"""The integration overview in ``queue show`` (audit item C23).

Each test drives a real Git repository and queue state. The upstream is a local
bare repository on disk, so nothing touches the network: the tracking ref is
read as of the last ``git fetch``, exactly as ``queue push-check`` reads it.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from pitwall.agents.cli import build_parser
from pitwall.agents.landing import BaseHealth
from pitwall.agents.merge import ensure_integration
from pitwall.agents.queue_cli import handle_queue
from pitwall.agents.queue_store import QueueStore, queue_directory
from tests.agents.test_land_upstream_sync import advance_remote, make_remote
from tests.agents.test_landing import BASE_BRANCH, make_repo

QUEUE_ID = "queue-1"


def make_env(tmp_path: Path) -> dict[str, str]:
    return {
        "PITWALL_AGENTS_STATE_HOME": str(tmp_path / "state"),
        "HOME": str(tmp_path / "home"),
        "PYTHONPYCACHEPREFIX": str(tmp_path / "pycache"),
        "PATH": os.environ.get("PATH", ""),
    }


def git(repo: Path, *args: str) -> str:
    result = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, check=True)
    return result.stdout.strip()


def add_merged_task(env: dict[str, str], repo: Path) -> None:
    QueueStore(env, repo).add(
        [
            {
                "title": "one",
                "brief": "Do one.",
                "route": {"provider": "opencode", "model": "test/model-1"},
                "mode": "write",
                "state": "merged",
            }
        ]
    )


def pin(env: dict[str, str], repo: Path, *, branch: str = BASE_BRANCH) -> str:
    """Write the run.json the queue runner pins on its first run."""

    base_sha = git(repo, "rev-parse", branch)
    directory = queue_directory(env, repo)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "run.json").write_text(
        json.dumps({"queueId": QUEUE_ID, "baseSha": base_sha, "baseBranch": branch}),
        encoding="utf-8",
    )
    return base_sha


def run_show(env: dict[str, str], capsys: pytest.CaptureFixture[str], *extra: str) -> str:
    argv = ["queue", "show", *extra]
    assert handle_queue(build_parser().parse_args(argv), env) == 0
    return capsys.readouterr().out


def show_json(env: dict[str, str], capsys: pytest.CaptureFixture[str]) -> dict[str, object]:
    return json.loads(run_show(env, capsys, "--json"))


def test_header_and_overview_json_for_a_pinned_queue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)
    monkeypatch.chdir(repo)
    add_merged_task(env, repo)
    old_text = run_show(env, capsys)
    old_json = show_json(env, capsys)
    assert old_text.splitlines()[0] == "ID\tSTATE\tPRIORITY\tMODE\tDEPS\tTITLE"

    base_sha = pin(env, repo)
    ensure_integration(env, repo, queue_id=QUEUE_ID, base_sha=base_sha)
    BaseHealth(queue_directory(env, repo)).mark(base_sha, red=False)
    bare = make_remote(repo, tmp_path)
    advance_remote(bare, tmp_path)
    git(repo, "fetch", "-q", "origin")

    text = run_show(env, capsys)
    lines = text.splitlines()
    assert lines[0] == (
        f"base main @ {base_sha[:7]} | integration {base_sha[:7]} | 1 merged, not landed"
        " | upstream origin/main +0/-1 | health green"
    )
    assert lines[1:] == old_text.splitlines()

    payload = show_json(env, capsys)
    assert payload["overview"] == {
        "baseBranch": "main",
        "baseSha": base_sha,
        "integrationBranch": "pitwall-queue/queue-1",
        "integrationTip": base_sha,
        "mergedUnlanded": 1,
        "upstream": {"ref": "origin/main", "ahead": 0, "behind": 1},
        "baseHealth": "green",
    }
    assert {key: value for key, value in payload.items() if key != "overview"} == {
        key: value for key, value in old_json.items() if key != "overview"
    }


def test_never_run_queue_prints_no_header(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)
    monkeypatch.chdir(repo)

    text = run_show(env, capsys)

    assert text == "ID\tSTATE\tPRIORITY\tMODE\tDEPS\tTITLE\n"
    payload = show_json(env, capsys)
    assert payload["overview"] == {
        "baseBranch": None,
        "baseSha": None,
        "integrationBranch": None,
        "integrationTip": None,
        "mergedUnlanded": 0,
        "upstream": None,
        "baseHealth": "unknown",
    }


@pytest.mark.parametrize(("red", "health"), [(True, "red"), (False, "green")])
def test_header_reads_the_saved_base_health(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    red: bool,
    health: str,
) -> None:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)
    monkeypatch.chdir(repo)
    base_sha = pin(env, repo)
    ensure_integration(env, repo, queue_id=QUEUE_ID, base_sha=base_sha)
    BaseHealth(queue_directory(env, repo)).mark(base_sha, red=red)

    text = run_show(env, capsys)

    assert text.splitlines()[0] == (
        f"base main @ {base_sha[:7]} | integration {base_sha[:7]} | 0 merged, not landed"
        f" | health {health}"
    )
    assert show_json(env, capsys)["overview"]["baseHealth"] == health


def test_missing_integration_worktree_shows_no_tip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)
    monkeypatch.chdir(repo)
    base_sha = pin(env, repo)

    text = run_show(env, capsys)

    assert text.splitlines()[0] == (
        f"base main @ {base_sha[:7]} | integration - | 0 merged, not landed | health unknown"
    )
    overview = show_json(env, capsys)["overview"]
    assert overview["integrationBranch"] == "pitwall-queue/queue-1"
    assert overview["integrationTip"] is None
    assert overview["upstream"] is None
