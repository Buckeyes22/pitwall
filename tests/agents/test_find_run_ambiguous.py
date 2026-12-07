"""C18: an ambiguous prefix names the runs it matches."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from pitwall.agents.run_store import RunStore, find_run


def _env(root: Path) -> dict[str, str]:
    return {"HOME": str(root), "XDG_STATE_HOME": str(root / "state")}


class FindRunAmbiguousTests(unittest.TestCase):
    def test_prefix_lists_matches_sorted(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            env = _env(Path(directory))
            RunStore.create(env, "shared-beta")
            RunStore.create(env, "shared-alpha")
            with self.assertRaises(FileNotFoundError) as raised:
                find_run(env, "shared")
            self.assertEqual(
                "run 'shared' ambiguous: shared-alpha, shared-beta", str(raised.exception)
            )

    def test_prefix_lists_ten_then_the_count_of_the_rest(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            env = _env(Path(directory))
            # Created out of order so the sort is observable.
            for index in reversed(range(12)):
                RunStore.create(env, f"many-{index:02d}")
            with self.assertRaises(FileNotFoundError) as raised:
                find_run(env, "many")
            listed = ", ".join(f"many-{index:02d}" for index in range(10))
            self.assertEqual(f"run 'many' ambiguous: {listed} (and 2 more)", str(raised.exception))

    def test_prefix_lists_all_ten_matches_without_the_rest_count(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            env = _env(Path(directory))
            for index in reversed(range(10)):
                RunStore.create(env, f"decade-{index:02d}")
            with self.assertRaises(FileNotFoundError) as raised:
                find_run(env, "decade")
            listed = ", ".join(f"decade-{index:02d}" for index in range(10))
            self.assertEqual(f"run 'decade' ambiguous: {listed}", str(raised.exception))

    def test_prefix_lists_ten_then_one_more_at_eleven_matches(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            env = _env(Path(directory))
            for index in reversed(range(11)):
                RunStore.create(env, f"eleven-{index:02d}")
            with self.assertRaises(FileNotFoundError) as raised:
                find_run(env, "eleven")
            listed = ", ".join(f"eleven-{index:02d}" for index in range(10))
            self.assertEqual(
                f"run 'eleven' ambiguous: {listed} (and 1 more)", str(raised.exception)
            )

    def test_unknown_prefix_message_is_unchanged(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            env = _env(Path(directory))
            RunStore.create(env, "dispatch-one")
            with self.assertRaises(FileNotFoundError) as raised:
                find_run(env, "nothing-like-it")
            self.assertEqual("run 'nothing-like-it' not found", str(raised.exception))

    def test_exact_id_returns_that_run(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            env = _env(Path(directory))
            RunStore.create(env, "dispatch-one")
            RunStore.create(env, "dispatch-two")
            self.assertEqual("dispatch-one", find_run(env, "dispatch-one").name)

    def test_exact_id_that_is_also_a_prefix_stays_ambiguous(self) -> None:
        # Current observable behaviour, kept deliberately: one match is required,
        # so an id that is a prefix of a longer sibling is still ambiguous.
        with tempfile.TemporaryDirectory() as directory:
            env = _env(Path(directory))
            RunStore.create(env, "dispatch-one")
            RunStore.create(env, "dispatch-one-more")
            with self.assertRaises(FileNotFoundError) as raised:
                find_run(env, "dispatch-one")
            self.assertEqual(
                "run 'dispatch-one' ambiguous: dispatch-one, dispatch-one-more",
                str(raised.exception),
            )


if __name__ == "__main__":
    unittest.main()
