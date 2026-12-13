"""The models.dev cross-check: comparison lines and the command exit code."""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from tools.agents import models_dev_check as check


def family_tree(root: Path, models: dict) -> Path:
    """A temporary facts root holding one family named demo."""
    base = root / "docs/agents/model-facts/families/demo"
    base.mkdir(parents=True)
    document = {"schemaVersion": 1, "unit": "families/demo", "models": models}
    (base / "facts.json").write_text(json.dumps(document), encoding="utf-8")
    return root / "docs/agents/model-facts"


def model(routes: list[dict], *, context: int | None = None, output: int | None = None) -> dict:
    facts: dict = {}
    if context is not None:
        facts["contextWindow"] = {"value": context}
    if output is not None:
        facts["maxOutput"] = {"value": output}
    return {"status": "current", "routes": routes, "facts": facts}


def catalog(context: int | None = None, output: int | None = None) -> dict:
    limit: dict = {}
    if context is not None:
        limit["context"] = context
    if output is not None:
        limit["output"] = output
    return {"acme": {"models": {"alpha": {"limit": limit}}}}


class ModelsDevCheckTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_equal_values_give_no_differences(self) -> None:
        root = family_tree(
            self.root,
            {
                "alpha": model(
                    [{"harness": "demo", "model": "acme/alpha"}], context=200000, output=64000
                )
            },
        )
        self.assertEqual(check.compare(root, catalog(context=200000, output=64000)), [])

    def test_context_difference_gives_one_line(self) -> None:
        root = family_tree(
            self.root,
            {
                "alpha": model(
                    [{"harness": "demo", "model": "acme/alpha"}], context=128000, output=64000
                )
            },
        )
        self.assertEqual(
            check.compare(root, catalog(context=200000, output=64000)),
            ["demo: acme/alpha: contextWindow 128000 vs models.dev 200000"],
        )

    def test_max_output_difference_gives_one_line(self) -> None:
        root = family_tree(
            self.root,
            {
                "alpha": model(
                    [{"harness": "demo", "model": "acme/alpha"}], context=200000, output=32000
                )
            },
        )
        self.assertEqual(
            check.compare(root, catalog(context=200000, output=64000)),
            ["demo: acme/alpha: maxOutput 32000 vs models.dev 64000"],
        )

    def test_unknown_provider_is_skipped(self) -> None:
        root = family_tree(
            self.root,
            {
                "alpha": model(
                    [{"harness": "demo", "model": "unknown/alpha"}], context=128000, output=64000
                )
            },
        )
        self.assertEqual(check.compare(root, catalog(context=200000, output=64000)), [])

    def test_missing_context_fact_is_skipped_per_field(self) -> None:
        root = family_tree(
            self.root,
            {"alpha": model([{"harness": "demo", "model": "acme/alpha"}], output=32000)},
        )
        self.assertEqual(
            check.compare(root, catalog(context=200000, output=64000)),
            ["demo: acme/alpha: maxOutput 32000 vs models.dev 64000"],
        )

    def test_missing_output_fact_is_skipped_per_field(self) -> None:
        root = family_tree(
            self.root,
            {"alpha": model([{"harness": "demo", "model": "acme/alpha"}], context=128000)},
        )
        self.assertEqual(
            check.compare(root, catalog(context=200000, output=64000)),
            ["demo: acme/alpha: contextWindow 128000 vs models.dev 200000"],
        )

    def test_catalog_limit_without_context_is_skipped_per_field(self) -> None:
        root = family_tree(
            self.root,
            {
                "alpha": model(
                    [{"harness": "demo", "model": "acme/alpha"}], context=128000, output=32000
                )
            },
        )
        self.assertEqual(
            check.compare(root, catalog(output=64000)),
            ["demo: acme/alpha: maxOutput 32000 vs models.dev 64000"],
        )

    def test_route_without_a_slash_never_matches_a_provider(self) -> None:
        root = family_tree(
            self.root,
            {"alpha": model([{"harness": "demo", "model": "gpt-5"}], context=128000)},
        )
        self.assertEqual(
            check.compare(root, {"gpt-5": {"models": {"gpt-5": {"limit": {"context": 200000}}}}}),
            [],
        )

    def test_model_name_keeps_its_own_slash(self) -> None:
        root = family_tree(
            self.root,
            {
                "alpha": model(
                    [{"harness": "demo", "model": "opencode-go/vendor/model-x"}],
                    context=128000,
                )
            },
        )
        self.assertEqual(
            check.compare(
                root,
                {"opencode-go": {"models": {"vendor/model-x": {"limit": {"context": 200000}}}}},
            ),
            ["demo: opencode-go/vendor/model-x: contextWindow 128000 vs models.dev 200000"],
        )

    def test_main_returns_one_and_prints_the_count(self) -> None:
        root = family_tree(
            self.root,
            {
                "alpha": model(
                    [{"harness": "demo", "model": "acme/alpha"}], context=128000, output=64000
                )
            },
        )
        payload = json.dumps(catalog(context=200000, output=64000)).encode("utf-8")
        stream = io.StringIO()
        with contextlib.redirect_stdout(stream):
            status = check.main(["--facts-root", str(root)], fetch=lambda url: payload)
        self.assertEqual(status, 1)
        self.assertEqual(
            stream.getvalue().splitlines(),
            [
                "demo: acme/alpha: contextWindow 128000 vs models.dev 200000",
                "models.dev: 1 differences",
            ],
        )

    def test_main_returns_zero_when_the_catalog_agrees(self) -> None:
        root = family_tree(
            self.root,
            {
                "alpha": model(
                    [{"harness": "demo", "model": "acme/alpha"}], context=200000, output=64000
                )
            },
        )
        payload = json.dumps(catalog(context=200000, output=64000)).encode("utf-8")
        stream = io.StringIO()
        with contextlib.redirect_stdout(stream):
            status = check.main(["--facts-root", str(root)], fetch=lambda url: payload)
        self.assertEqual(status, 0)
        self.assertEqual(stream.getvalue().splitlines(), ["models.dev: 0 differences"])


if __name__ == "__main__":
    unittest.main()
