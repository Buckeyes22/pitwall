"""``runs land`` lifecycle events (audit item C09, land half).

A land attempt writes exactly one ``land.completed`` or ``land.refused`` queue
event before it prints, with the outcome's status, base sha, detail and hint.
The event never changes the command's printed output or exit code, and a broken
hooks.json never changes the land result.
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from typing import Any

import pytest

from pitwall.agents.cli import _runs_land
from pitwall.agents.evidence import EvidenceStore, GateRunLog
from pitwall.agents.landing import BaseHealth
from pitwall.agents.merge import integration_branch_name
from pitwall.agents.paths import config_root
from pitwall.agents.queue_store import QueueStore, queue_directory
from tests.agents.test_land_upstream_sync import advance_remote, make_remote
from tests.agents.test_landing import (
    BASE_BRANCH,
    QUEUE_ID,
    git,
    make_config,
    make_repo,
    prepare_merged_task,
)

GREEN = "raise SystemExit(0)"
RECORDER_ENV = "LAND_EVENT_LOG"
RECORDER = (
    "import os, pathlib, sys\n"
    "with pathlib.Path(os.environ['LAND_EVENT_LOG']).open('a', encoding='utf-8') as handle:\n"
    "    handle.write(sys.stdin.read())\n"
)
EVENT_NAMES = ("land.completed", "land.refused")


def prepare_repo(root: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, dict[str, str]]:
    """A repository with green quick gates and an isolated agents state root."""

    repo = make_repo(root / "repo")
    env = {
        "PITWALL_AGENTS_STATE_HOME": str(root / "state"),
        "XDG_CONFIG_HOME": str(root / "config"),
        "HOME": str(root / "home"),
        "PYTHONPYCACHEPREFIX": str(root / "pycache"),
        "PATH": os.environ.get("PATH", ""),
        RECORDER_ENV: str(root / "hook-events.jsonl"),
    }
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.chdir(repo)
    QueueStore(env, repo).set_config("gates", {"quick": [[sys.executable, "-c", GREEN]]})
    return repo, env


def prepare_landable(env: dict[str, str], repo: Path) -> str:
    """Merge one task into the integration branch; return its tip."""

    store = EvidenceStore(queue_directory(env, repo))
    log = GateRunLog(queue_directory(env, repo))
    config = make_config()
    return prepare_merged_task(env, repo, store, log, config)


def install_hooks(env: dict[str, str], definitions: dict[str, Any]) -> None:
    path = config_root(env) / "hooks.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(definitions), encoding="utf-8")


def install_recorder(env: dict[str, str]) -> None:
    hook = {"command": [sys.executable, "-c", RECORDER], "timeoutSeconds": 10}
    install_hooks(env, {name: [hook] for name in EVENT_NAMES})


def captured(env: dict[str, str]) -> list[dict[str, Any]]:
    path = Path(env[RECORDER_ENV])
    if not path.exists():
        return []
    return [
        json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()
    ]


def test_successful_land_emits_one_land_completed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, env = prepare_repo(tmp_path, monkeypatch)
    install_recorder(env)
    tip = prepare_landable(env, repo)
    capsys.readouterr()

    rc = _runs_land(QUEUE_ID)

    out = capsys.readouterr()
    assert rc == 0, out.err
    assert out.out.splitlines()[0].startswith("status=landed")
    events = captured(env)
    assert [event["event"] for event in events] == ["land.completed"]
    data = events[0]["data"]
    assert data["status"] == "landed"
    assert data["baseSha"] == tip == git(repo, "rev-parse", BASE_BRANCH)
    assert data["baseBranch"] == BASE_BRANCH
    assert data["detail"]
    assert "hint" not in data


def test_refused_land_emits_land_refused_with_the_hint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, env = prepare_repo(tmp_path, monkeypatch)
    install_recorder(env)
    prepare_landable(env, repo)
    base_before = git(repo, "rev-parse", BASE_BRANCH)
    bare = make_remote(repo, tmp_path / "remote")
    advance_remote(bare, tmp_path)
    git(repo, "fetch", "-q", "origin")
    capsys.readouterr()

    rc = _runs_land(QUEUE_ID)

    out = capsys.readouterr()
    assert rc == 1, out.out + out.err
    assert out.out.splitlines()[0].startswith("status=refused")
    events = captured(env)
    assert [event["event"] for event in events] == ["land.refused"]
    data = events[0]["data"]
    assert data["status"] == "refused"
    assert data["baseSha"] == base_before
    assert data["baseBranch"] == BASE_BRANCH
    assert "behind" in data["detail"]
    assert "pull" in data["hint"]
    assert git(repo, "rev-parse", BASE_BRANCH) == base_before


def test_up_to_date_emits_land_completed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, env = prepare_repo(tmp_path, monkeypatch)
    install_recorder(env)
    tip = prepare_landable(env, repo)
    git(repo, "merge", "--ff-only", integration_branch_name(QUEUE_ID))
    capsys.readouterr()

    rc = _runs_land(QUEUE_ID)

    out = capsys.readouterr()
    assert rc == 0, out.out + out.err
    assert out.out.splitlines()[0].startswith("status=up_to_date")
    events = captured(env)
    assert [event["event"] for event in events] == ["land.completed"]
    assert events[0]["data"]["status"] == "up_to_date"
    assert events[0]["data"]["baseSha"] == tip


def _run_land(
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    *,
    with_hooks: bool,
) -> tuple[int, str, str]:
    repo, env = prepare_repo(root, monkeypatch)
    if with_hooks:
        install_recorder(env)
    prepare_landable(env, repo)
    capsys.readouterr()
    rc = _runs_land(QUEUE_ID)
    out = capsys.readouterr()
    return rc, out.out.splitlines()[0], git(repo, "rev-parse", BASE_BRANCH)


def _printed_base_sha(line: str) -> str:
    match = re.search(r"base=([0-9a-f]{7,64})", line)
    assert match is not None, line
    return match.group(1)


def test_hooks_do_not_change_the_printed_line_or_the_exit_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    plain_rc, plain_line, plain_sha = _run_land(
        tmp_path / "plain", monkeypatch, capsys, with_hooks=False
    )
    hooked_rc, hooked_line, hooked_sha = _run_land(
        tmp_path / "hooked", monkeypatch, capsys, with_hooks=True
    )

    assert plain_rc == hooked_rc == 0
    # The two repositories create their merge commits in different seconds, so
    # their shas differ; mask the sha for the comparison but still verify each
    # printed sha against that run's own base branch.
    assert re.sub(r"base=[0-9a-f]{7,64}", "base=<sha>", plain_line) == re.sub(
        r"base=[0-9a-f]{7,64}", "base=<sha>", hooked_line
    )
    assert plain_line.startswith("status=landed")
    assert _printed_base_sha(plain_line) == plain_sha
    assert _printed_base_sha(hooked_line) == hooked_sha


def test_a_failing_hook_does_not_change_the_land_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, env = prepare_repo(tmp_path, monkeypatch)
    failing = {"command": [sys.executable, "-c", "raise SystemExit(1)"], "timeoutSeconds": 5}
    install_hooks(env, {name: [failing] for name in EVENT_NAMES})
    tip = prepare_landable(env, repo)
    capsys.readouterr()

    rc = _runs_land(QUEUE_ID)

    out = capsys.readouterr()
    assert rc == 0, out.out + out.err
    assert out.out.splitlines()[0].startswith("status=landed")
    assert git(repo, "rev-parse", BASE_BRANCH) == tip


LONG_FIX_TASK = "fix-" + "x" * 600


def test_refused_land_truncates_the_event_detail_to_300_characters(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, env = prepare_repo(tmp_path, monkeypatch)
    install_recorder(env)
    tip = prepare_landable(env, repo)
    BaseHealth(queue_directory(env, repo)).mark(tip, red=True, fix_task=LONG_FIX_TASK)
    capsys.readouterr()

    rc = _runs_land(QUEUE_ID)

    out = capsys.readouterr()
    assert rc == 1, out.out + out.err
    expected = f"base health is red on {tip}; fix task {LONG_FIX_TASK} must merge first"
    assert len(expected) > 300
    events = captured(env)
    assert [event["event"] for event in events] == ["land.refused"]
    assert events[0]["data"]["detail"] == expected[:300]


def test_refused_land_passes_a_short_detail_through_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, env = prepare_repo(tmp_path, monkeypatch)
    install_recorder(env)
    tip = prepare_landable(env, repo)
    BaseHealth(queue_directory(env, repo)).mark(tip, red=True, fix_task="fix-1")
    capsys.readouterr()

    rc = _runs_land(QUEUE_ID)

    out = capsys.readouterr()
    assert rc == 1, out.out + out.err
    expected = f"base health is red on {tip}; fix task fix-1 must merge first"
    assert len(expected) < 300
    events = captured(env)
    assert [event["event"] for event in events] == ["land.refused"]
    assert events[0]["data"]["detail"] == expected


def test_a_malformed_hooks_json_does_not_change_the_land_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, env = prepare_repo(tmp_path, monkeypatch)
    path = config_root(env) / "hooks.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not json", encoding="utf-8")
    tip = prepare_landable(env, repo)
    capsys.readouterr()

    rc = _runs_land(QUEUE_ID)

    out = capsys.readouterr()
    assert rc == 0, out.out + out.err
    assert out.out.splitlines()[0].startswith("status=landed")
    assert git(repo, "rev-parse", BASE_BRANCH) == tip
