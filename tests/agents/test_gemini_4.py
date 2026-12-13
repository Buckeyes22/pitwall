"""Gemini 4 effort control, legacy route preservation and source discovery."""

from __future__ import annotations

from pathlib import Path

import pytest

from pitwall.agents import discovery, profiles
from pitwall.agents.errors import UsageError
from pitwall.agents.harnesses import get_adapter
from pitwall.agents.registry import load_registry
from pitwall.agents.workflow import WorkflowError
from tests.agents.test_workflow import validate
from tools.agents.model_facts_common import load_sources
from tools.agents.model_sources import FetchResult, watch_names


@pytest.mark.parametrize("model", ["gemini-4-neon", "gemini-4-hydrogen"])
def test_xhigh_suffix_is_discovered_and_never_doubled(model: str, tmp_path: Path) -> None:
    slug = f"{model}-xhigh"
    assert model in discovery._agy_reported_models([slug], [model])
    adapter = get_adapter("agy")
    args = ["prompt.md", "--model", slug]
    request = adapter.parse(args, {}, tmp_path)
    assert request.adapter_data["effort"] == "xhigh"
    prepared = adapter.prepare(request, "agy", b"hello", {}, {"workspacePath": str(tmp_path)})
    assert slug in prepared.argv
    assert "--effort" not in prepared.argv
    with pytest.raises(UsageError, match="already carries an effort suffix"):
        adapter.parse([*args, "--effort=high"], {}, tmp_path)


def test_raw_antigravity_slug_passes_through_for_cli_validation(tmp_path: Path) -> None:
    # Carbon does not advertise xhigh. Literal CLI slugs still belong to Antigravity.
    adapter = get_adapter("agy")
    slug = "gemini-4-carbon-xhigh"
    request = adapter.parse(["prompt.md", "--model", slug], {}, tmp_path)
    prepared = adapter.prepare(request, "agy", b"hello", {}, {"workspacePath": str(tmp_path)})
    assert prepared.argv[prepared.argv.index("--model") + 1] == slug
    assert "--effort" not in prepared.argv
    assert request.adapter_data["effort"] == "xhigh"


@pytest.mark.parametrize(
    ("model", "allows_xhigh"),
    [
        ("gemini-4-hydrogen", True),
        ("gemini-4-neon", True),
        ("gemini-4-carbon", False),
        ("gemini-4-argon", False),
        ("gemini-3.8-flash", False),
    ],
)
def test_gemini_effort_is_model_specific(model: str, allows_xhigh: bool, tmp_path: Path) -> None:
    registry = load_registry()
    assert model in registry["harnesses"]["agy"]["models"]
    assert profiles.validate_effort(registry, "agy", model, "high", "effort") == "high"
    body = {
        "schemaVersion": 1,
        "name": "gemini",
        "tasks": {
            "one": {
                "route": {"provider": "agy", "model": model, "effort": "xhigh"},
                "mode": "read",
                "prompt": {"text": "go"},
            }
        },
    }
    if allows_xhigh:
        assert profiles.validate_effort(registry, "agy", model, "xhigh", "effort") == "xhigh"
        validate(body, tmp_path=tmp_path, registry=registry)
    else:
        with pytest.raises(profiles.ProfilesError):
            profiles.validate_effort(registry, "agy", model, "xhigh", "effort")
        with pytest.raises(WorkflowError, match="not allowed for model"):
            validate(body, tmp_path=tmp_path, registry=registry)


def test_gemini_watch_accepts_current_and_legacy_markdown_links() -> None:
    watch = load_sources("families/gemini")["watch"][0]
    index = (
        b"[Carbon](https://aistudio.google.com/docs/models/gemini-4-carbon.md)\n"
        b"[Neon](https://aistudio.google.com/docs/models/gemini-4-neon.md?generate-content=true)\n"
        b"[Flash](https://ai.google.dev/gemini-api/docs/models/gemini-3.8-flash.md.txt)\n"
        b"[Live](https://aistudio.google.com/docs/models/gemini-4-live.md)\n"
    )
    assert watch_names(watch, lambda _: FetchResult(200, "text/plain", index)) == [
        "gemini-4-carbon",
        "gemini-4-neon",
        "gemini-3.8-flash",
    ]
