"""Dispatch warns about a prompt that looks like it holds a secret."""

from __future__ import annotations

import unittest

from tests.agents.shim_test_support import ShimSandbox


class PromptSecretWarningTests(unittest.TestCase):
    def setUp(self) -> None:
        self.sandboxes: list[ShimSandbox] = []

    def tearDown(self) -> None:
        for sandbox in self.sandboxes:
            sandbox.cleanup()

    def sandbox(self) -> ShimSandbox:
        value = ShimSandbox()
        self.sandboxes.append(value)
        return value

    def test_prompt_secret_warns_without_echoing_the_value(self) -> None:
        sandbox = self.sandbox()
        sandbox.install_harness("qwen")
        token = "sk-" + "a" * 30  # pragma: allowlist secret
        prompt = sandbox.prompt(f"first line\nsecond line\nkey {token}\n")
        env = sandbox.environment(FAKE_EXIT="7")
        result = sandbox.run("qwen", [str(prompt)], env=env)
        stderr = result.stderr.decode(errors="replace")
        self.assertIn(
            "qwen-shim: warning: the prompt looks like it holds a secret "
            "(token on line 3); the harness and its provider will see it.",
            stderr,
        )
        self.assertNotIn(token, stderr)
        self.assertEqual(7, result.returncode)

    def test_warning_stops_at_five_findings_and_counts_the_rest(self) -> None:
        sandbox = self.sandbox()
        sandbox.install_harness("qwen")
        prompt = sandbox.prompt("".join(f"line {number} sk-{'a' * 30}\n" for number in range(1, 8)))
        result = sandbox.run("qwen", [str(prompt)], env=sandbox.environment())
        stderr = result.stderr.decode(errors="replace")
        for number in range(1, 6):
            self.assertIn(f"(token on line {number})", stderr)
        self.assertNotIn("(token on line 6)", stderr)
        self.assertIn("qwen-shim: warning: ... and 2 more", stderr)
        self.assertEqual(0, result.returncode)

    def test_exactly_five_findings_print_five_warnings_and_no_more_line(self) -> None:
        sandbox = self.sandbox()
        sandbox.install_harness("qwen")
        prompt = sandbox.prompt("".join(f"line {number} sk-{'a' * 30}\n" for number in range(1, 6)))
        result = sandbox.run("qwen", [str(prompt)], env=sandbox.environment())
        stderr = result.stderr.decode(errors="replace")
        for number in range(1, 6):
            self.assertIn(f"(token on line {number})", stderr)
        self.assertNotIn("more", stderr)
        self.assertEqual(0, result.returncode)

    def test_exactly_six_findings_print_five_warnings_and_one_more(self) -> None:
        sandbox = self.sandbox()
        sandbox.install_harness("qwen")
        prompt = sandbox.prompt("".join(f"line {number} sk-{'a' * 30}\n" for number in range(1, 7)))
        result = sandbox.run("qwen", [str(prompt)], env=sandbox.environment())
        stderr = result.stderr.decode(errors="replace")
        for number in range(1, 6):
            self.assertIn(f"(token on line {number})", stderr)
        self.assertNotIn("(token on line 6)", stderr)
        self.assertIn("qwen-shim: warning: ... and 1 more", stderr)
        self.assertEqual(0, result.returncode)
