"""Failure signature normalization tests."""

from __future__ import annotations

import unittest

from pitwall.agents.failure_signature import normalize_first_error, signature


class FailureSignatureTests(unittest.TestCase):
    def test_paths_line_numbers_times_ids_shas_and_addresses_are_tokenized(self) -> None:
        output = (
            "E AssertionError: /tmp/worktree-a/tests/test_mod.py:42 failed at 12:34:56 "
            "id 123e4567-e89b-12d3-a456-426614174000 "
            "commit abcdef1 and deadbeefcafebabe0123 address 0xdeadbeef"
        )

        normalized = normalize_first_error(output)

        self.assertIsNotNone(normalized)
        assert normalized is not None
        self.assertNotIn("/tmp/worktree-a", normalized)
        self.assertNotIn(":42", normalized)
        self.assertNotIn("12:34:56", normalized)
        self.assertNotIn("123e4567-e89b-12d3-a456-426614174000", normalized)
        self.assertNotIn("abcdef1", normalized)
        self.assertNotIn("deadbeefcafebabe0123", normalized)
        self.assertNotIn("0xdeadbeef", normalized)
        self.assertIn("<path>", normalized)
        self.assertIn("<n>", normalized)
        self.assertIn("<time>", normalized)
        self.assertIn("<id>", normalized)
        self.assertEqual(3, normalized.count("<sha>"))

    def test_secrets_are_redacted(self) -> None:
        output = (
            "E AuthError: key sk-live-abc123DEF456 rejected; "
            "header Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig"
        )

        normalized = normalize_first_error(output)

        self.assertIsNotNone(normalized)
        assert normalized is not None
        self.assertNotIn("sk-live-abc123DEF456", normalized)
        self.assertNotIn("eyJhbGciOiJIUzI1NiJ9.payload.sig", normalized)
        self.assertEqual(2, normalized.count("<secret>"))

    def test_same_failure_in_two_worktrees_same_signature(self) -> None:
        first = "E AssertionError: /tmp/worktree-a/tests/test_mod.py:10: expected 1 got 2"
        second = "E AssertionError: /tmp/worktree-b/tests/test_mod.py:204: expected 1 got 2"

        first_normalized = normalize_first_error(first)
        second_normalized = normalize_first_error(second)

        self.assertIsNotNone(first_normalized)
        self.assertEqual(first_normalized, second_normalized)
        self.assertEqual(
            signature("pytest", first_normalized),
            signature("pytest", second_normalized),
        )

    def test_green_output_gives_none(self) -> None:
        self.assertIsNone(normalize_first_error(""))
        self.assertIsNone(normalize_first_error("\n \n"))
        self.assertIsNone(normalize_first_error("5 passed in 0.42s\n"))

    def test_error_line_found_after_noise(self) -> None:
        cases = (
            ("collecting ...\nprogress 10%\nnoise\nE   AssertionError: boom", "E   AssertionError"),
            ("collecting ...\nprogress 10%\nnoise\nError: bad thing", "Error: bad thing"),
            ("collecting ...\nprogress 10%\nnoise\nerror: bad thing", "error: bad thing"),
            (
                "collecting ...\nprogress 10%\nnoise\nFAILED tests/test_mod.py::test_x",
                "FAILED <path>::test_x",
            ),
        )
        for output, expected_prefix in cases:
            with self.subTest(output=output):
                normalized = normalize_first_error(output)
                self.assertIsNotNone(normalized)
                assert normalized is not None
                self.assertTrue(normalized.startswith(expected_prefix))

    def test_traceback_final_exception_line_wins(self) -> None:
        output = (
            "collecting ...\n"
            "Traceback (most recent call last):\n"
            '  File "/tmp/worktree-a/tests/test_mod.py", line 3, in test_x\n'
            "    raise RuntimeError('boom')\n"
            "RuntimeError: boom"
        )

        self.assertEqual("RuntimeError: boom", normalize_first_error(output))

    def test_trailing_wrapper_noise_does_not_change_signature(self) -> None:
        traceback = (
            "Traceback (most recent call last):\n"
            '  File "/x/a.py", line 3, in f\n'
            "    boom()\n"
            "ValueError: bad thing 42\n"
        )
        without_noise = normalize_first_error(traceback)
        with_noise = normalize_first_error(traceback + "make: *** [Makefile:12: test] Error 1\n")

        self.assertEqual("ValueError: bad thing 42", without_noise)
        self.assertEqual(without_noise, with_noise)

    def test_different_exceptions_stay_distinct_with_same_trailing_noise(self) -> None:
        traceback = (
            "Traceback (most recent call last):\n"
            '  File "/x/a.py", line 3, in f\n'
            "    boom()\n"
            "ValueError: {} 42\n"
        )
        noise = "make: *** [Makefile:12: test] Error 1\n"

        first = normalize_first_error(traceback.format("bad thing") + noise)
        second = normalize_first_error(traceback.format("other thing") + noise)

        self.assertIsNotNone(first)
        self.assertIsNotNone(second)
        self.assertNotEqual(first, second)

    def test_chained_traceback_uses_final_exception(self) -> None:
        output = (
            "Traceback (most recent call last):\n"
            '  File "/x/a.py", line 3, in f\n'
            "    boom()\n"
            "ValueError: first failure\n"
            "\n"
            "During handling of the above exception, another exception occurred:\n"
            "\n"
            "Traceback (most recent call last):\n"
            '  File "/x/a.py", line 7, in g\n'
            "    bang()\n"
            "KeyError: 'second failure'\n"
        )

        self.assertEqual("KeyError: 'second failure'", normalize_first_error(output))

    def test_truncated_traceback_falls_back_to_scan(self) -> None:
        output = (
            "FAILED tests/x.py::t\n"
            "Traceback (most recent call last):\n"
            '  File "/x/a.py", line 3, in f\n'
            "    boom()\n"
        )

        self.assertEqual("FAILED <path>::t", normalize_first_error(output))

    def test_signature_is_stable_16_hex_chars(self) -> None:
        first = signature("pytest", "FAILED <path>::test_x")
        second = signature("pytest", "FAILED <path>::test_x")

        self.assertEqual(first, second)
        self.assertEqual(16, len(first))
        int(first, 16)
        self.assertNotEqual(first, signature("ruff", "FAILED <path>::test_x"))
        self.assertNotEqual(first, signature("pytest", "error: other"))
        self.assertEqual(16, len(signature("pytest", None)))


if __name__ == "__main__":
    unittest.main()
