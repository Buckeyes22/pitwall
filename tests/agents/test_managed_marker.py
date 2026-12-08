"""Managed YAML markers name their undo command and still accept the old form."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import Any

from pitwall.agents.harnesses.dsh import DshAdapter
from pitwall.agents.harnesses.hermes import HermesAdapter


def _entry(harness: str) -> dict[str, Any]:
    return {
        "harness": harness,
        "model": "route-model",
        "endpoint": {"baseUrl": "http://localhost:9292/v1", "apiKeyEnv": "MY_ENDPOINT_KEY"},
    }


def _new_marker(indent: str, name: str, harness: str) -> str:
    return (
        f"{indent}# managed by pitwall; undo: pitwall agents profiles remove {name}, "
        f"then pitwall agents profiles sync --harness {harness}\n"
    )


def _old_marker(indent: str) -> str:
    return f"{indent}# managed by pitwall\n"


class _MarkerContract:
    adapter: Any
    harness: str
    indent: str
    name = "glimmer"

    @property
    def new_marker(self) -> str:
        return _new_marker(self.indent, self.name, self.harness)

    @property
    def old_marker(self) -> str:
        return _old_marker(self.indent)

    def entry(self) -> dict[str, Any]:
        return _entry(self.harness)

    def _written(self, home: Path) -> tuple[Path, str]:
        path, _before, after = self.adapter.plan_endpoint_sync({self.name: self.entry()}, {}, home)[
            0
        ]
        return path, after

    def check_new_marker_is_written(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            _path, after = self._written(home)
            self.assertIn(self.new_marker, after)
            self.assertIn(f"profiles remove {self.name}", after)
            self.assertNotIn(self.old_marker, after)

    def check_old_marker_is_stale_and_rewritten(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            path, after = self._written(home)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(after, encoding="utf-8")
            self.assertEqual(
                "synced", self.adapter.endpoint_sync_status(self.name, self.entry(), {}, home)
            )
            path.write_text(after.replace(self.new_marker, self.old_marker), encoding="utf-8")
            self.assertEqual(
                "stale", self.adapter.endpoint_sync_status(self.name, self.entry(), {}, home)
            )
            rewritten = self.adapter.plan_endpoint_sync({self.name: self.entry()}, {}, home)[0][2]
            self.assertIn(self.new_marker, rewritten)
            self.assertNotIn(self.old_marker, rewritten)
            path.write_text(rewritten, encoding="utf-8")
            self.assertEqual(
                "synced", self.adapter.endpoint_sync_status(self.name, self.entry(), {}, home)
            )

    def check_removal_drops_both_blocks(self) -> None:
        for marker in (self.new_marker, self.old_marker):
            with self.subTest(marker=marker), tempfile.TemporaryDirectory() as directory:
                home = Path(directory)
                path, after = self._written(home)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(after.replace(self.new_marker, marker), encoding="utf-8")
                pruned = self.adapter.plan_endpoint_sync({}, {}, home)[0][2]
                self.assertNotIn(marker, pruned)
                self.assertNotIn(f"{self.name}:\n", pruned)


class DshManagedMarkerTests(_MarkerContract, unittest.TestCase):
    adapter = DshAdapter()
    harness = "dsh"
    indent = "    "

    def test_sync_writes_the_undo_marker_with_the_route_name(self) -> None:
        self.check_new_marker_is_written()

    def test_old_marker_is_stale_and_rewritten(self) -> None:
        self.check_old_marker_is_stale_and_rewritten()

    def test_removing_a_route_drops_old_and_new_blocks(self) -> None:
        self.check_removal_drops_both_blocks()


class HermesManagedMarkerTests(_MarkerContract, unittest.TestCase):
    adapter = HermesAdapter()
    harness = "hermes"
    indent = "  "

    def test_sync_writes_the_undo_marker_with_the_route_name(self) -> None:
        self.check_new_marker_is_written()

    def test_old_marker_is_stale_and_rewritten(self) -> None:
        self.check_old_marker_is_stale_and_rewritten()

    def test_removing_a_route_drops_old_and_new_blocks(self) -> None:
        self.check_removal_drops_both_blocks()


if __name__ == "__main__":
    unittest.main()
