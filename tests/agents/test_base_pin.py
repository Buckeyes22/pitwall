"""The pinned base branch read from a queue's ``run.json`` (audit item C03)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from pitwall.agents.base_pin import pinned_base_branch


def write_run(directory: Path, payload: object) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "run.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def test_pin_present_returns_the_name(tmp_path: Path) -> None:
    write_run(tmp_path / "queue", {"queueId": "q", "baseSha": "0" * 40, "baseBranch": "develop"})

    assert pinned_base_branch(tmp_path / "queue") == "develop"


def test_absent_file_returns_none(tmp_path: Path) -> None:
    assert pinned_base_branch(tmp_path / "missing") is None


def test_missing_key_returns_none(tmp_path: Path) -> None:
    write_run(tmp_path / "queue", {"queueId": "q"})

    assert pinned_base_branch(tmp_path / "queue") is None


def test_empty_string_returns_none(tmp_path: Path) -> None:
    write_run(tmp_path / "queue", {"baseBranch": ""})

    assert pinned_base_branch(tmp_path / "queue") is None


def test_head_returns_none(tmp_path: Path) -> None:
    write_run(tmp_path / "queue", {"baseBranch": "HEAD"})

    assert pinned_base_branch(tmp_path / "queue") is None


def test_non_string_returns_none(tmp_path: Path) -> None:
    write_run(tmp_path / "queue", {"baseBranch": 7})

    assert pinned_base_branch(tmp_path / "queue") is None


def test_non_object_json_raises_with_the_path(tmp_path: Path) -> None:
    path = write_run(tmp_path / "queue", [1])

    with pytest.raises(ValueError) as raised:
        pinned_base_branch(tmp_path / "queue")

    assert str(path) in str(raised.value)


def test_invalid_json_raises_with_the_path(tmp_path: Path) -> None:
    directory = tmp_path / "queue"
    directory.mkdir(parents=True)
    path = directory / "run.json"
    path.write_text("{not json", encoding="utf-8")

    with pytest.raises(ValueError) as raised:
        pinned_base_branch(directory)

    assert str(path) in str(raised.value)
