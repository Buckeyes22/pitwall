"""Effective queue configuration layers and ``configSources`` (audit C11)."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from pitwall.agents.cli import build_parser
from pitwall.agents.push_check import push_verdict
from pitwall.agents.queue_cli import handle_queue, show_payload
from pitwall.agents.queue_runner import _runtime_config
from pitwall.agents.queue_store import QueueStore

BASE_BRANCH = "main"


def git(repo: Path, *args: str) -> str:
    result = subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True)
    return result.stdout.strip()


def make_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", BASE_BRANCH)
    git(repo, "config", "user.email", "queue-tests@example.invalid")
    git(repo, "config", "user.name", "Queue Tests")
    (repo / "base.txt").write_text("base\n", encoding="utf-8")
    git(repo, "add", "base.txt")
    git(repo, "commit", "-q", "-m", "initial")
    return repo


def make_env(tmp_path: Path, config_text: str | None = None) -> dict[str, str]:
    path = tmp_path / "pitwall.toml"
    if config_text is not None:
        path.write_text(config_text, encoding="utf-8")
    return {
        "PITWALL_AGENTS_STATE_HOME": str(tmp_path / "state"),
        "HOME": str(tmp_path / "home"),
        "PATH": os.environ.get("PATH", ""),
        "PITWALL_CONFIG_FILE": str(path),
    }


def write_private(store: QueueStore, value: dict[str, Any]) -> None:
    store.directory.mkdir(parents=True, exist_ok=True)
    store.config_path.write_text(json.dumps({"schemaVersion": 1, **value}), encoding="utf-8")


def merge_task(repo: Path, task_id: str) -> None:
    branch = f"task-{task_id}"
    git(repo, "checkout", "-q", "-b", branch, BASE_BRANCH)
    (repo / f"{branch}.txt").write_text(f"{branch}\n", encoding="utf-8")
    git(repo, "add", f"{branch}.txt")
    git(repo, "commit", "-q", "-m", f"work {branch}")
    work_sha = git(repo, "rev-parse", "HEAD")
    git(repo, "checkout", "-q", BASE_BRANCH)
    git(
        repo,
        "merge",
        "--no-ff",
        "--no-edit",
        "-m",
        f"pitwall: merge {task_id} ({work_sha})",
        branch,
    )


def run_cli(argv: list[str], env: dict[str, str]) -> int:
    return handle_queue(build_parser().parse_args(argv), env)


def test_user_defaults_lay_under_builtin_push_defaults(tmp_path: Path) -> None:
    env = make_env(
        tmp_path,
        """
[agents.queue.push]
minTasks = 3

[agents.queue.concurrency]
maxConcurrency = 2
""".lstrip(),
    )
    store = QueueStore(env, make_repo(tmp_path))

    config = store.config()

    assert config["push"] == {"minTasks": 3, "warnTasks": 50}
    assert config["concurrency"] == {"maxConcurrency": 2}


def test_private_config_overrides_user_defaults_per_key(tmp_path: Path) -> None:
    env = make_env(
        tmp_path,
        """
[agents.queue.push]
minTasks = 3
warnTasks = 7

[agents.queue.concurrency]
maxConcurrency = 2

[agents.queue.concurrency.providerConcurrency]
opencode = 4
""".lstrip(),
    )
    store = QueueStore(env, make_repo(tmp_path))
    write_private(
        store,
        {"push": {"minTasks": 4}, "concurrency": {"maxConcurrency": 3}},
    )

    config = store.config()

    assert config["push"] == {"minTasks": 4, "warnTasks": 7}
    assert config["concurrency"] == {"maxConcurrency": 3, "providerConcurrency": {"opencode": 4}}


def test_no_layers_yields_builtin_defaults(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    store = QueueStore(env, make_repo(tmp_path))

    config = store.config()

    assert config["push"] == {"minTasks": 10, "warnTasks": 50}
    assert config["concurrency"] == {}


def test_config_sources_name_the_supplying_layer(tmp_path: Path) -> None:
    env = make_env(
        tmp_path,
        """
[agents.queue.push]
minTasks = 3

[agents.queue.concurrency]
maxConcurrency = 2
""".lstrip(),
    )
    repo = make_repo(tmp_path)
    store = QueueStore(env, repo)
    write_private(store, {"push": {"warnTasks": 7}})

    payload = show_payload(env, repo)

    assert payload["configSources"] == {
        "push": {"minTasks": "user", "warnTasks": "private"},
        "concurrency": {"maxConcurrency": "user"},
    }


def test_private_key_wins_when_both_layers_set_it(tmp_path: Path) -> None:
    env = make_env(
        tmp_path,
        """
[agents.queue.push]
minTasks = 3
warnTasks = 7
""".lstrip(),
    )
    repo = make_repo(tmp_path)
    store = QueueStore(env, repo)
    write_private(store, {"push": {"minTasks": 4, "warnTasks": 8}})

    payload = show_payload(env, repo)

    assert payload["config"]["push"] == {"minTasks": 4, "warnTasks": 8}
    assert payload["configSources"]["push"] == {
        "minTasks": "private",
        "warnTasks": "private",
    }


def test_show_payload_gains_only_config_sources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = make_repo(tmp_path)
    env = make_env(tmp_path)
    monkeypatch.chdir(repo)
    store = QueueStore(env, repo)
    store.add([{"title": "one", "brief": "Do one."}])
    document = store.read()
    config = store.config()

    payload = show_payload(env, repo)

    assert payload == {
        **document,
        "config": config,
        "configSources": {
            "push": {"minTasks": "default", "warnTasks": "default"},
            "concurrency": {},
        },
    }
    assert payload["configSources"]["push"] == {
        "minTasks": "default",
        "warnTasks": "default",
    }


def test_queue_show_json_carries_config_sources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_repo(tmp_path)
    env = make_env(tmp_path, "[agents.queue.push]\nminTasks = 3\n")
    monkeypatch.chdir(repo)
    QueueStore(env, repo).add([{"title": "one", "brief": "Do one."}])

    assert run_cli(["queue", "show", "--json"], env) == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["configSources"] == {
        "push": {"minTasks": "user", "warnTasks": "default"},
        "concurrency": {},
    }
    assert payload["config"]["push"] == {"minTasks": 3, "warnTasks": 50}


def test_push_check_reads_the_layered_min_tasks(tmp_path: Path) -> None:
    env = make_env(tmp_path, "[agents.queue.push]\nminTasks = 2\n")
    repo = make_repo(tmp_path)
    merge_task(repo, "T-001")
    merge_task(repo, "T-002")

    result = push_verdict(env, repo, base_branch=BASE_BRANCH)

    assert result["merged_tasks"] == 2
    assert result["verdict"] == "READY"


def test_queue_runner_reads_the_layered_max_concurrency(tmp_path: Path) -> None:
    env = make_env(
        tmp_path,
        """
[agents.queue.concurrency]
maxConcurrency = 2

[agents.queue.concurrency.providerConcurrency]
opencode = 3
""".lstrip(),
    )
    store = QueueStore(env, make_repo(tmp_path))

    runtime = _runtime_config(store, None)

    assert runtime.max_concurrency == 2
    assert runtime.provider_concurrency == {"opencode": 3}
