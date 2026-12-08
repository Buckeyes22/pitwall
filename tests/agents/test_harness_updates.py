"""``pitwall agents harnesses --check-updates`` (E3): network lookups, comparison and rendering."""

from __future__ import annotations

import json
import os
from pathlib import Path
from unittest import mock

import pytest

from pitwall.agents import cli
from pitwall.agents.harnesses import inventory
from pitwall.agents.registry import load_registry
from pitwall.agents.resources import read_resource_json
from tests.agents.usage_test_support import FakeOpener


def installed_binary(home: Path, name: str, version: str) -> Path:
    bin_dir = home / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    binary = bin_dir / name
    binary.write_text(f'#!/bin/sh\necho "{version}"\n', encoding="utf-8")
    binary.chmod(0o755)
    return binary


def test_latest_version_reads_the_npm_registry() -> None:
    opener = FakeOpener({"registry.npmjs.org/@openai%2Fcodex/latest": {"version": "0.174.0"}})
    assert inventory.latest_version({"npm": "@openai/codex"}, opener=opener) == "0.174.0"
    assert opener.urls == ["https://registry.npmjs.org/@openai%2Fcodex/latest"]


def test_latest_version_reads_a_plain_text_url() -> None:
    opener = FakeOpener({"x.ai/cli/stable": b"1.0.104\n"})
    assert inventory.latest_version({"url": "https://x.ai/cli/stable"}, opener=opener) == "1.0.104"


def test_latest_version_answers_none_when_the_lookup_fails() -> None:
    opener = FakeOpener({"registry.npmjs.org": 503})
    assert inventory.latest_version({"npm": "@openai/codex"}, opener=opener) is None


@pytest.mark.parametrize(
    ("installed", "latest", "expected"),
    [
        ("codex-cli 0.173.0", "0.174.0", True),
        ("2.1.337 (Claude Code)", "2.1.337", False),
        ("0.2.2-rc.5", "0.2.2", True),
        ("v2.4.3", "garbage", None),
        (None, "0.2.3", None),
    ],
)
def test_update_available_compares_numeric_releases(
    installed: str | None, latest: str | None, expected: bool | None
) -> None:
    assert inventory.update_available(installed, latest) is expected


def test_inspect_harnesses_makes_no_request_without_the_flag(tmp_path: Path) -> None:
    home = tmp_path / "home"
    installed_binary(home, "codex", "codex-cli 0.173.0")
    registry = load_registry()
    installers = read_resource_json("config/harness-installers.json")
    opener = FakeOpener()
    rows = inventory.inspect_harnesses(
        registry,
        installers,
        None,
        {"HOME": str(home), "PATH": str(home / "bin")},
        home,
        opener=opener,
    )
    assert opener.calls == []
    assert all(row.latest is None for row in rows)
    assert all(row.update_available is None for row in rows)


def test_table_shows_the_latest_version_only_with_the_flag() -> None:
    rows = [
        inventory.HarnessRow(
            id="codex",
            display_name="Codex",
            installed="/bin/codex",
            version="codex-cli 0.173.0",
            kind="model-bound",
            endpoint_delivery="native",
            effort="-",
            default_model_source="positional",
            routes=(),
            latest="0.174.0",
            update_available=True,
        ),
        inventory.HarnessRow(
            id="pi",
            display_name="Pi",
            installed=None,
            version=None,
            kind="model-bound",
            endpoint_delivery="native",
            effort="-",
            default_model_source="positional",
            routes=(),
        ),
        inventory.HarnessRow(
            id="grok",
            display_name="Grok",
            installed="/bin/grok",
            version="1.0.0",
            kind="model-bound",
            endpoint_delivery="native",
            effort="-",
            default_model_source="positional",
            routes=(),
        ),
    ]
    plain = inventory.render_table(rows)
    assert "update" not in plain.splitlines()[0].split()
    checked = inventory.render_table(rows, check_updates=True)
    header, *lines = checked.splitlines()
    assert "update" in header.split()
    assert lines[0].split()[-1] == "0.174.0"
    assert lines[1].split()[-1] == "-"
    assert lines[2].split()[-1] == "?"


def test_cli_check_updates_json_reports_latest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    home = tmp_path / "home"
    installed_binary(home, "codex", "codex-cli 0.173.0")
    env = {
        "HOME": str(home),
        "PATH": str(home / "bin"),
        "XDG_CONFIG_HOME": str(home / "config"),
        "XDG_STATE_HOME": str(home / "state"),
    }
    opener = FakeOpener({"registry.npmjs.org/@openai%2Fcodex": {"version": "0.174.0"}})
    with (
        mock.patch.dict(os.environ, env, clear=True),
        mock.patch.object(inventory, "open_http_url", opener),
    ):
        assert cli.main(["harnesses", "--check-updates", "--json"]) == 0
    rows = json.loads(capsys.readouterr().out)
    codex = next(row for row in rows if row["id"] == "codex")
    assert codex["version"] == "codex-cli 0.173.0"
    assert codex["latest"] == "0.174.0"
    assert codex["updateAvailable"] is True
    assert [call for call in opener.urls if "@openai%2Fcodex" in call]


@pytest.mark.parametrize(
    ("installed", "latest", "expected"),
    [
        ("2.1.337", "2.1.337", False),
        ("2.2.0", "2.1.9", False),
        ("2.1.8", "2.1.9", True),
        ("1.9.9", "2.0.0", True),
        ("0.2.2-rc.5", "0.2.2-rc.9", False),
        ("0.2.2", "0.2.2-rc.1", False),
    ],
)
def test_update_available_orders_releases_by_numbers_and_prerelease(
    installed: str, latest: str, expected: bool
) -> None:
    assert inventory.update_available(installed, latest) is expected


class _ReleaseProbe:
    """Ordering double whose ``>=`` claims equality while ``>`` does not."""

    def __eq__(self, other: object) -> bool:
        return False

    def __gt__(self, other: object) -> bool:
        return False

    def __ge__(self, other: object) -> bool:
        return True


def test_update_available_requires_a_strictly_greater_release(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def parsed(_text: str | None) -> tuple[tuple[_ReleaseProbe], bool]:
        return ((_ReleaseProbe(),), False)

    monkeypatch.setattr(inventory, "_numeric_version", parsed)
    assert inventory.update_available("1.0.0", "1.0.0") is False


def test_latest_version_returns_only_the_version_text() -> None:
    opener = FakeOpener({"x.ai/cli/stable": b"stable 1.0.104 (build 77)\n"})
    assert inventory.latest_version({"url": "https://x.ai/cli/stable"}, opener=opener) == "1.0.104"


def test_latest_version_answers_none_when_the_body_has_no_version() -> None:
    opener = FakeOpener({"x.ai/cli/stable": b"no version here\n"})
    assert inventory.latest_version({"url": "https://x.ai/cli/stable"}, opener=opener) is None


def test_table_update_column_shows_a_version_only_when_it_is_newer() -> None:
    rows = [
        inventory.HarnessRow(
            id="codex",
            display_name="Codex",
            installed="/bin/codex",
            version="2.1.9",
            kind="model-bound",
            endpoint_delivery="native",
            effort="-",
            default_model_source="positional",
            routes=(),
            latest="2.1.9",
            update_available=False,
        ),
        inventory.HarnessRow(
            id="grok",
            display_name="Grok",
            installed="/bin/grok",
            version="1.0.0",
            kind="model-bound",
            endpoint_delivery="native",
            effort="-",
            default_model_source="positional",
            routes=(),
            latest="1.0.104",
            update_available=True,
        ),
        inventory.HarnessRow(
            id="kimi",
            display_name="Kimi",
            installed="/bin/kimi",
            version="0.9.0",
            kind="model-bound",
            endpoint_delivery="native",
            effort="-",
            default_model_source="positional",
            routes=(),
        ),
        inventory.HarnessRow(
            id="pi",
            display_name="Pi",
            installed=None,
            version=None,
            kind="model-bound",
            endpoint_delivery="native",
            effort="-",
            default_model_source="positional",
            routes=(),
            latest="9.9.9",
            update_available=True,
        ),
    ]
    header, *lines = inventory.render_table(rows, check_updates=True).splitlines()
    assert "update" in header.split()
    assert lines[0].split()[-1] == "-"
    assert lines[1].split()[-1] == "1.0.104"
    assert lines[2].split()[-1] == "?"
    assert lines[3].split()[-1] == "-"


def test_to_dict_only_includes_update_fields_when_asked() -> None:
    row = inventory.HarnessRow(
        id="codex",
        display_name="Codex",
        installed="/bin/codex",
        version="codex-cli 0.173.0",
        kind="model-bound",
        endpoint_delivery="native",
        effort="-",
        default_model_source="positional",
        routes=(),
        latest="0.174.0",
        update_available=True,
    )
    plain = row.to_dict()
    assert "latest" not in plain
    assert "updateAvailable" not in plain
    detailed = row.to_dict(include_updates=True)
    assert detailed["latest"] == "0.174.0"
    assert detailed["updateAvailable"] is True


def test_inspect_harnesses_queries_only_installed_harnesses(tmp_path: Path) -> None:
    home = tmp_path / "home"
    installed_binary(home, "codex", "codex-cli 0.173.0")
    registry = load_registry()
    installers = read_resource_json("config/harness-installers.json")
    opener = FakeOpener({"registry.npmjs.org/@openai%2Fcodex/latest": {"version": "0.174.0"}})
    rows = inventory.inspect_harnesses(
        registry,
        installers,
        None,
        {"HOME": str(home), "PATH": str(home / "bin")},
        home,
        check_updates=True,
        opener=opener,
    )
    assert "https://x.ai/cli/stable" not in opener.urls
    assert len([url for url in opener.urls if "@openai%2Fcodex" in url]) == 1
    codex = next(row for row in rows if row.id == "codex")
    assert codex.latest == "0.174.0"
    assert codex.update_available is True
