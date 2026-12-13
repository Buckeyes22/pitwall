"""Model routes and release discovery for MiniMax and Meta."""

import pytest

from pitwall.agents import profiles
from pitwall.agents.catalog import load_catalog
from pitwall.agents.registry import load_registry
from tools.agents.model_facts_common import load_sources
from tools.agents.model_sources import FetchResult, watch_names


@pytest.mark.parametrize("model", ["muse-ember-1.0", "muse-ember-1.1"])
def test_ember_cli_efforts_are_distinct_from_spark_open(model: str) -> None:
    registry = load_registry()
    muse = registry["harnesses"]["muse"]
    assert muse["defaultModel"]["fallback"] == "muse-wonder-1.0"
    for effort in ("minimal", "low", "medium", "high", "xhigh", "max", "ultra"):
        assert profiles.validate_effort(registry, "muse", model, effort, "effort") == effort
    with pytest.raises(profiles.ProfilesError):
        profiles.validate_effort(registry, "muse", model, "none", "effort")
    assert muse["models"][model]["provenance"] == "model-facts:families/muse-spark"


def test_only_released_checkpoints_appear_in_the_picker() -> None:
    registry = load_registry()
    catalog = load_catalog(registry=registry)["models"]
    assert "minimax-m4" not in catalog
    assert catalog["minimax-m3.1-flash"]["contextWindow"] == 1048576
    spark = catalog["muse-spark-open-816b-a42b"]
    assert spark["hfRepo"] == "meta-models/Muse-Spark-Open-816B-A42B"
    assert spark["modelId"] not in registry["harnesses"]["muse"]["models"]


@pytest.mark.parametrize(
    ("unit", "watch_id", "body", "expected"),
    [
        ("minimax", "minimax-api", b"| [MiniMax-M5](url) | [MiniMax-H3](url) |", ["MiniMax-M5"]),
        (
            "muse-spark",
            "meta-models",
            b"`muse-ember-1.2` `muse-spark-1.4`",
            ["muse-ember-1.2", "muse-spark-1.4"],
        ),
        ("muse-wonder", "meta-wonder", b"`muse-wonder-1.1`", ["muse-wonder-1.1"]),
        (
            "muse-spark",
            "meta-spark-open",
            b'[{"id":"meta-models/Muse-Spark-Open-900B"},{"id":"meta-models/Muse-Spark-Open-900B-FP8"}]',
            ["Muse-Spark-Open-900B"],
        ),
    ],
)
def test_watches_cover_api_only_and_open_releases(
    unit: str, watch_id: str, body: bytes, expected: list[str]
) -> None:
    watches = load_sources(f"families/{unit}")["watch"]
    watch = next(w for w in watches if w["id"] == watch_id)
    assert watch_names(watch, lambda _: FetchResult(200, "", body)) == expected
