"""User-level queue defaults from ``[agents.queue]`` (audit C11)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from pitwall.agents import queue_user_defaults
from pitwall.agents.queue_store import QueueStore
from pitwall.config import ConfigFileError, PitwallSettings

EMPTY = {"push": {}, "concurrency": {}}


def env_for(tmp_path: Path, text: str | None = None) -> dict[str, str]:
    path = tmp_path / "pitwall.toml"
    if text is not None:
        path.write_text(text, encoding="utf-8")
    return {"PITWALL_CONFIG_FILE": str(path)}


def test_no_file_returns_empty_sections(tmp_path: Path) -> None:
    env = env_for(tmp_path)

    assert queue_user_defaults.load(env) == EMPTY
    assert queue_user_defaults.problems(env) == []


def test_file_without_the_table_returns_empty_sections(tmp_path: Path) -> None:
    env = env_for(tmp_path, "[agents.profiles]\nversion = 1\n")

    assert queue_user_defaults.load(env) == EMPTY
    assert queue_user_defaults.problems(env) == []


@pytest.mark.parametrize(
    "text",
    [
        pytest.param("[something]\nkey = 1\n", id="no-agents-table"),
        pytest.param("[agents]\n", id="agents-without-queue"),
        pytest.param("agents = 3\n", id="agents-not-a-table"),
        pytest.param("[agents.queue]\npush = 5\n", id="push-not-a-table"),
    ],
)
def test_unusable_agents_shapes_return_empty_sections(tmp_path: Path, text: str) -> None:
    env = env_for(tmp_path, text)

    assert queue_user_defaults.load(env) == EMPTY
    assert queue_user_defaults.problems(env) == []


def test_queue_store_config_matches_a_missing_file(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    state = {"PITWALL_AGENTS_STATE_HOME": str(tmp_path / "state")}
    with_file = {**state, **env_for(tmp_path, "[something]\nkey = 1\n")}
    without_file = {**state, "PITWALL_CONFIG_FILE": str(tmp_path / "absent.toml")}

    assert QueueStore(with_file, repo).config() == QueueStore(without_file, repo).config()


def test_invalid_toml_returns_empty_sections(tmp_path: Path) -> None:
    env = env_for(tmp_path, "[agents.queue.push\nminTasks = 3\n")

    assert queue_user_defaults.load(env) == EMPTY
    assert queue_user_defaults.problems(env) == []


def test_invalid_value_is_dropped_and_reported(tmp_path: Path) -> None:
    env = env_for(
        tmp_path,
        """
[agents.queue.push]
minTasks = -1
warnTasks = "many"

[agents.queue.concurrency]
maxConcurrency = 0
""".lstrip(),
    )

    assert queue_user_defaults.load(env) == EMPTY
    assert queue_user_defaults.problems(env) == [
        "agents.queue.push.minTasks: must be an integer of at least 0",
        "agents.queue.push.warnTasks: must be an integer of at least 0",
        "agents.queue.concurrency.maxConcurrency: must be an integer of at least 1",
    ]


def test_valid_values_are_returned(tmp_path: Path) -> None:
    env = env_for(
        tmp_path,
        """
[agents.queue.push]
minTasks = 3
maxAgeHours = 12.5

[agents.queue.concurrency]
maxConcurrency = 2

[agents.queue.concurrency.providerConcurrency]
opencode = 4
""".lstrip(),
    )

    assert queue_user_defaults.load(env) == {
        "push": {"minTasks": 3, "maxAgeHours": 12.5},
        "concurrency": {"maxConcurrency": 2, "providerConcurrency": {"opencode": 4}},
    }
    assert queue_user_defaults.problems(env) == []


def test_partial_invalid_values_keep_the_valid_keys(tmp_path: Path) -> None:
    env = env_for(
        tmp_path,
        """
[agents.queue.push]
minTasks = 3
warnTasks = -2

[agents.queue.concurrency]
maxConcurrency = 2

[agents.queue.concurrency.providerConcurrency]
opencode = 0
""".lstrip(),
    )

    assert queue_user_defaults.load(env) == {
        "push": {"minTasks": 3},
        "concurrency": {"maxConcurrency": 2},
    }
    assert queue_user_defaults.problems(env) == [
        "agents.queue.push.warnTasks: must be an integer of at least 0",
        "agents.queue.concurrency.providerConcurrency.opencode: must be an integer of at least 1",
    ]


def test_settings_loader_accepts_agents_queue_and_rejects_unknown_tables(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "pitwall.toml"
    path.write_text("[agents.queue.push]\nminTasks = 3\n", encoding="utf-8")
    monkeypatch.setenv("PITWALL_CONFIG_FILE", str(path))

    PitwallSettings()

    path.write_text("[agents.nope]\nvalue = 1\n", encoding="utf-8")

    with pytest.raises(ConfigFileError, match="agents.nope"):
        PitwallSettings()


def test_import_loads_no_pydantic_or_settings_model() -> None:
    code = (
        "import json, sys\n"
        "import pitwall.agents.queue_user_defaults\n"
        "print(json.dumps(sorted(m for m in ('pydantic', 'pydantic_settings', 'pitwall.config') "
        "if m in sys.modules)))\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    )

    assert json.loads(result.stdout) == []
