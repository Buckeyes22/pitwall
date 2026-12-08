#!/usr/bin/env python3
"""Report where the recorded model facts disagree with the models.dev catalog."""

from __future__ import annotations

import argparse
import json
import urllib.request
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
FACTS_ROOT = ROOT / "docs/agents/model-facts"
URL = "https://models.dev/api.json"
USER_AGENT = "pitwall-model-facts/1 (+https://github.com/Buckeyes22/pitwall)"
TIMEOUT_SECONDS = 30


def _fact_value(facts: Mapping[str, Any], key: str) -> Any:
    """The recorded value of one fact, or None when it is absent."""
    fact = facts.get(key)
    if not isinstance(fact, Mapping):
        return None
    return fact.get("value")


def compare(facts_root: Path, catalog: Mapping[str, Any]) -> list[str]:
    """One line per model fact that differs from the catalog."""
    differences: list[str] = []
    for path in sorted(facts_root.glob("families/*/facts.json")):
        family = path.parent.name
        document: Any = json.loads(path.read_text(encoding="utf-8"))
        models = document.get("models", {}) if isinstance(document, Mapping) else {}
        if not isinstance(models, Mapping):
            continue
        for model in models.values():
            if not isinstance(model, Mapping):
                continue
            facts = model.get("facts", {})
            if not isinstance(facts, Mapping):
                facts = {}
            ours = {
                "context": _fact_value(facts, "contextWindow"),
                "output": _fact_value(facts, "maxOutput"),
            }
            routes = model.get("routes", [])
            if not isinstance(routes, list):
                continue
            for route in routes:
                if not isinstance(route, Mapping):
                    continue
                name = route.get("model")
                if not isinstance(name, str) or "/" not in name:
                    continue
                provider, model_name = name.split("/", 1)
                entry = catalog.get(provider)
                if not isinstance(entry, Mapping):
                    continue
                remote_models = entry.get("models")
                if not isinstance(remote_models, Mapping):
                    continue
                remote = remote_models.get(model_name)
                if not isinstance(remote, Mapping):
                    continue
                limit = remote.get("limit")
                if not isinstance(limit, Mapping):
                    continue
                for key, label in (("context", "contextWindow"), ("output", "maxOutput")):
                    ours_value = ours[key]
                    theirs = limit.get(key)
                    if ours_value is None or theirs is None:
                        continue
                    if ours_value != theirs:
                        differences.append(
                            f"{family}: {provider}/{model_name}: "
                            f"{label} {ours_value} vs models.dev {theirs}"
                        )
    return differences


def _fetch(url: str) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
        body: bytes = response.read()
    return body


def main(argv: list[str] | None = None, *, fetch: Callable[[str], bytes] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--facts-root",
        type=Path,
        default=FACTS_ROOT,
        help="root of the model facts tree (default: the repository copy)",
    )
    args = parser.parse_args(argv)
    catalog: Any = json.loads((fetch or _fetch)(URL))
    differences = compare(args.facts_root, catalog)
    for line in differences:
        print(line)
    print(f"models.dev: {len(differences)} differences")
    return 1 if differences else 0


if __name__ == "__main__":
    raise SystemExit(main())
