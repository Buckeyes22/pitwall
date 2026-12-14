"""Tests for the lightweight open-weight model catalog."""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from pitwall.agents.catalog import (
    CatalogError,
    known_family_ids,
    load_catalog,
    validate_catalog,
)
from pitwall.agents.registry import (
    load_registry,
)

ROOT = Path(__file__).resolve().parents[2]


class CatalogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.registry = load_registry()
        cls.catalog = load_catalog(registry=cls.registry)

    def test_seed_catalog_is_valid_and_first_party_linked(self) -> None:
        models = self.catalog["models"]
        self.assertIn("kimi-k3", models)
        self.assertIn("glm-5.3-flash", models)
        self.assertTrue(
            all(entry["modelCardUrl"].startswith("https://") for entry in models.values())
        )
        self.assertEqual("glm", models["glm-5.3-flash"]["family"])

    def test_qwen4_catalog_matches_released_model(self) -> None:
        model = self.catalog["models"]["qwen4-35b-a3b"]
        self.assertEqual("qwen", model["family"])
        self.assertEqual("Qwen/Qwen4-35B-A3B", model["modelId"])
        self.assertEqual(model["modelId"], model["hfRepo"])
        self.assertEqual("Apache-2.0", model["license"])
        self.assertEqual(1_048_576, model["contextWindow"])
        self.assertIn("off/low/high/xhigh", model["reasoningControl"])
        self.assertIn("default high", model["reasoningControl"])

    def test_released_weights_match_their_family_facts(self) -> None:
        families = {
            "mistral": ["mistral-large-4", "mistral-small-4"],
            "nemotron": [
                "nemotron-3.5-super-vl",
                "nemotron-3.5-bolt-74b-a9b",
                "nemotron-3.5-bolt-e4b",
                "nemotron-3.5-bolt-e2b",
                "nemotron-3.5-lightning",
            ],
            "hy": ["hy4", "hy4-flash"],
            "muse-spark": ["muse-spark-open-816b-a42b"],
            "minimax": ["minimax-m3.1-flash"],
            "kimi": ["kimi-k3.1-pro"],
            "deepseek": ["deepseek-v4.1-flash-1017", "deepseek-v4.1-flash-1214"],
            "longcat": ["longcat-2.5"],
        }
        for family, names in families.items():
            path = ROOT / "docs/agents/model-facts/families" / family / "facts.json"
            models = json.loads(path.read_text(encoding="utf-8"))["models"]
            for name in names:
                with self.subTest(model=name):
                    entry = self.catalog["models"][name]
                    self.assertEqual(models[name]["artifact"], entry["hfRepo"])
                    self.assertEqual(entry["hfRepo"], entry["modelId"])
                    self.assertEqual(
                        models[name]["facts"]["contextWindow"]["value"], entry["contextWindow"]
                    )
        self.assertNotIn("minimax-m4", self.catalog["models"])

    def test_family_references_must_exist(self) -> None:
        self.assertIn("glm", known_family_ids(self.registry))
        data = json.loads(json.dumps(self.catalog))
        data["models"]["kimi-k3"]["family"] = "no-such-family"
        with self.assertRaisesRegex(CatalogError, "no-such-family"):
            validate_catalog(data, registry=self.registry)

    def test_ids_fields_and_urls_are_checked(self) -> None:
        base = json.loads(json.dumps(self.catalog))
        bad_id = json.loads(json.dumps(base))
        bad_id["models"]["Bad_ID"] = bad_id["models"]["kimi-k3"]
        with self.assertRaisesRegex(CatalogError, "catalog id"):
            validate_catalog(bad_id, registry=self.registry)
        missing = json.loads(json.dumps(base))
        del missing["models"]["kimi-k3"]["license"]
        with self.assertRaisesRegex(CatalogError, "license"):
            validate_catalog(missing, registry=self.registry)
        insecure = json.loads(json.dumps(base))
        insecure["models"]["kimi-k3"]["modelCardUrl"] = "http://example.invalid"
        with self.assertRaisesRegex(CatalogError, "https"):
            validate_catalog(insecure, registry=self.registry)


if __name__ == "__main__":
    unittest.main()
