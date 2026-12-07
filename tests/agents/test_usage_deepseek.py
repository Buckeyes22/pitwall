"""The DeepSeek balance reader against recorded response shapes."""

from __future__ import annotations

import unittest
from unittest import mock

from pitwall.agents.usage import accounts, deepseek
from pitwall.agents.usage.accounts import Account
from pitwall.agents.usage.rows import DETAIL_MAX, ReadError, Reading, Unmeasured
from tests.agents.usage_test_support import NOW, FakeOpener, ReaderCase

URL = deepseek.URL


class DeepSeekReaderTests(ReaderCase):
    def setUp(self) -> None:
        super().setUp()
        self.env["DEEPSEEK_API_KEY"] = "ds-key"  # pragma: allowlist secret
        self.account = Account("deepseek", "")
        patcher = mock.patch.dict(accounts.KEYED, {"deepseek": ("DEEPSEEK_API_KEY", "deepseek")})
        patcher.start()
        self.addCleanup(patcher.stop)

    def payload(self, *infos: dict[str, object], available: bool = True) -> dict[str, object]:
        return {"is_available": available, "balance_infos": list(infos)}

    def read(self, payload: object) -> Reading:
        return deepseek.read(self.account, self.env, self.home, NOW, FakeOpener({URL: payload}))

    def test_the_spec_sample_gives_one_balance_detail(self) -> None:
        payload = self.payload(
            {
                "currency": "USD",
                "total_balance": "12.40",
                "granted_balance": "0.00",
                "topped_up_balance": "12.40",
            }
        )
        reading = self.read(payload)
        self.assertEqual("balance USD 12.40", reading.detail)
        self.assertEqual((), reading.windows)
        self.assertEqual("", reading.tier)
        self.assertFalse(reading.limit_reached)

    def test_several_currencies_are_joined(self) -> None:
        payload = self.payload(
            {"currency": "USD", "total_balance": "12.40"},
            {"currency": "CNY", "total_balance": "5.00"},
        )
        self.assertEqual("balance USD 12.40, CNY 5.00", self.read(payload).detail)

    def test_a_long_detail_is_capped(self) -> None:
        payload = self.payload(
            *({"currency": f"C{index:02d}", "total_balance": "1.00"} for index in range(40))
        )
        detail = self.read(payload).detail
        self.assertEqual(DETAIL_MAX, len(detail))
        self.assertTrue(detail.startswith("balance C00 1.00"))

    def test_an_unavailable_balance_is_a_reached_limit(self) -> None:
        payload = self.payload(available=False)
        reading = self.read(payload)
        self.assertTrue(reading.limit_reached)
        self.assertEqual("balance exhausted", reading.detail)

    def test_an_unexpected_shape(self) -> None:
        for payload in (
            [],
            {"balance_infos": []},
            {"is_available": "yes", "balance_infos": []},
            {"is_available": True, "balance_infos": "none"},
            {"is_available": True, "balance_infos": [1]},
        ):
            with self.subTest(payload=payload):
                with self.assertRaises(ReadError) as caught:
                    self.read(payload)
                self.assertEqual("unexpected response shape", str(caught.exception))

    def test_an_http_error_is_reported_by_code_only(self) -> None:
        with self.assertRaises(ReadError) as caught:
            self.read(401)
        self.assertEqual("HTTP 401", str(caught.exception))
        self.assertNotIn("body-that-must-not-leak", str(caught.exception))

    def test_the_key_is_sent_as_a_bearer(self) -> None:
        opener = FakeOpener({URL: self.payload({"currency": "USD", "total_balance": "1.00"})})
        deepseek.read(self.account, self.env, self.home, NOW, opener)
        self.assertEqual("Bearer ds-key", opener.calls[0].get_header("Authorization"))

    def test_a_missing_key_is_unmeasured(self) -> None:
        del self.env["DEEPSEEK_API_KEY"]
        with self.assertRaises(Unmeasured) as caught:
            deepseek.read(self.account, self.env, self.home, NOW, FakeOpener())
        self.assertEqual("no DeepSeek key", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
