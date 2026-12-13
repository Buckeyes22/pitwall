"""The OpenCode Go reader against recorded response shapes."""

from __future__ import annotations

import json
import unittest

from pitwall.agents.usage import opencode_go
from pitwall.agents.usage.accounts import OPENCODE_GO_ENTRY, Account
from pitwall.agents.usage.rows import ReadError, Unmeasured, Window
from tests.agents.usage_test_support import NOW, FakeOpener, ReaderCase

URL = opencode_go.URL


class OpenCodeGoReaderTests(ReaderCase):
    def setUp(self) -> None:
        super().setUp()
        self.account = Account("opencode-go", "")
        self.give_key()

    def give_key(self, key: str = "go-key") -> None:
        path = self.home / ".local" / "share" / "opencode" / "auth.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({OPENCODE_GO_ENTRY: {"key": key}}), encoding="utf-8")

    def usage(self, **windows: object) -> dict[str, object]:
        return {"usage": dict(windows)}

    def test_the_three_windows_are_named_and_a_limited_window_is_reported(self) -> None:
        payload = self.usage(
            rolling={
                "status": "ok",
                "percent": 12.5,
                "resetsAt": "2026-12-07T03:00:00Z",
            },
            weekly={"status": "ok", "percent": 40, "resetsAt": "2026-12-10T00:00:00Z"},
            monthly={
                "status": "rate-limited",
                "percent": 100,
                "resetsAt": "2026-12-31T00:00:00Z",
            },
        )
        reading = opencode_go.read(
            self.account, self.env, self.home, NOW, FakeOpener({URL: payload})
        )
        self.assertEqual(
            (
                Window("5h", 13, "2026-12-07T03:00:00Z"),
                Window("7d", 40, "2026-12-10T00:00:00Z"),
                Window("30d", 100, "2026-12-31T00:00:00Z"),
            ),
            reading.windows,
        )
        self.assertEqual("", reading.tier)
        self.assertTrue(reading.limit_reached)

    def test_an_unused_window_reports_no_reset_time(self) -> None:
        payload = self.usage(
            rolling={"status": "ok", "percent": 0, "resetsAt": "2026-12-07T03:00:00Z"},
            weekly={"status": "ok", "percent": 40, "resetsAt": "2026-12-10T00:00:00Z"},
        )
        reading = opencode_go.read(
            self.account, self.env, self.home, NOW, FakeOpener({URL: payload})
        )
        self.assertEqual(
            (Window("5h", 0, None), Window("7d", 40, "2026-12-10T00:00:00Z")),
            reading.windows,
        )
        self.assertFalse(reading.limit_reached)

    def test_a_bad_reset_time_is_dropped_without_losing_the_window(self) -> None:
        cases: list[tuple[int, dict[str, object]]] = [
            (42, {"status": "ok", "percent": 42}),
            (42, {"status": "ok", "percent": 42, "resetsAt": "not a date"}),
            (42, {"status": "ok", "percent": 42, "resetsAt": 123}),
            (0, {"status": "ok", "percent": 0, "resetsAt": "not a date"}),
        ]
        for used, rolling in cases:
            with self.subTest(rolling=rolling):
                payload = self.usage(
                    rolling=rolling,
                    weekly={"status": "ok", "percent": 40, "resetsAt": "2026-12-10T00:00:00Z"},
                )
                reading = opencode_go.read(
                    self.account, self.env, self.home, NOW, FakeOpener({URL: payload})
                )
                self.assertEqual(
                    (
                        Window("5h", used, None),
                        Window("7d", 40, "2026-12-10T00:00:00Z"),
                    ),
                    reading.windows,
                )

    def test_the_request_goes_to_the_documented_url(self) -> None:
        opener = FakeOpener(
            {URL: self.usage(rolling={"percent": 1, "resetsAt": "2026-12-07T03:00:00Z"})}
        )
        opencode_go.read(self.account, self.env, self.home, NOW, opener)
        self.assertEqual("https://opencode.ai/inference/go/v1/usage", opener.urls[0])

    def test_the_key_is_sent(self) -> None:
        opener = FakeOpener(
            {URL: self.usage(rolling={"percent": 1, "resetsAt": "2026-12-07T03:00:00Z"})}
        )
        opencode_go.read(self.account, self.env, self.home, NOW, opener)
        self.assertEqual("Bearer go-key", opener.calls[0].get_header("Authorization"))

    def test_a_missing_key_is_unmeasured(self) -> None:
        (self.home / ".local" / "share" / "opencode" / "auth.json").unlink()
        with self.assertRaises(Unmeasured) as caught:
            opencode_go.read(self.account, self.env, self.home, NOW, FakeOpener())
        self.assertEqual("no OpenCode Go key", str(caught.exception))

    def test_an_unexpected_shape(self) -> None:
        for payload in ({"usage": []}, {"usage": {}}, [], {"usage": "none"}):
            with self.subTest(payload=payload):
                with self.assertRaises(ReadError) as caught:
                    opencode_go.read(
                        self.account, self.env, self.home, NOW, FakeOpener({URL: payload})
                    )
                self.assertEqual("unexpected response shape", str(caught.exception))

    def test_an_http_error_is_reported_by_code_only(self) -> None:
        with self.assertRaises(ReadError) as caught:
            opencode_go.read(self.account, self.env, self.home, NOW, FakeOpener({URL: 401}))
        self.assertEqual("HTTP 401", str(caught.exception))
        self.assertNotIn("body-that-must-not-leak", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
