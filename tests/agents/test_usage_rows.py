"""Usage rows: status rules, rounding, instants, the JSON fetch, and the table."""

from __future__ import annotations

import io
import unittest
from datetime import UTC, datetime
from pathlib import Path
from urllib import error

from pitwall.agents.usage import (
    rows,
)

ROOT = Path(__file__).resolve().parents[2]

NOW = datetime(2026, 9, 28, 12, 0, 0, tzinfo=UTC)


class _Response(io.BytesIO):
    def __enter__(self) -> _Response:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


class StatusTests(unittest.TestCase):
    def test_thresholds(self) -> None:
        def status(*values: int | None) -> str:
            return rows.derive_status([rows.Window("5h", value, None) for value in values])

        self.assertEqual("ok", status(0, 79))
        self.assertEqual("warn", status(80, 10))
        self.assertEqual("warn", status(None, 99))
        self.assertEqual("limit", status(100, 0))
        self.assertEqual("ok", status(None, None))

    def test_a_reported_limit_wins_over_the_numbers(self) -> None:
        windows = [rows.Window("5h", 10, None)]
        self.assertEqual("limit", rows.derive_status(windows, limit_reached=True))

    def test_a_vendor_value_above_one_hundred_is_kept_and_is_a_limit(self) -> None:
        self.assertEqual(104, rows.percent(104.2))
        self.assertEqual("limit", rows.derive_status([rows.Window("7d", 104, None)]))


class PercentTests(unittest.TestCase):
    def test_rounds_half_up_and_refuses_non_numbers(self) -> None:
        self.assertEqual(1, rows.percent(0.5))
        self.assertEqual(42, rows.percent(41.5))
        self.assertEqual(0, rows.percent(0))
        for value in (None, "41", True, float("nan"), float("inf")):
            self.assertIsNone(rows.percent(value))


class InstantTests(unittest.TestCase):
    def test_instants_are_normalised_to_utc(self) -> None:
        self.assertEqual(
            "2026-09-28T14:20:00Z", rows.iso_utc(rows.parse_instant("2026-09-28T16:20:00+02:00"))
        )
        self.assertEqual(
            "2026-09-28T14:20:00Z", rows.iso_utc(rows.parse_instant("2026-09-28T14:20:00Z"))
        )
        self.assertEqual("2026-09-28T12:00:00Z", rows.from_epoch(NOW.timestamp()))


class RowTests(unittest.TestCase):
    def test_round_trip(self) -> None:
        row = rows.Row(
            "claude",
            "work",
            ("claude-work",),
            "Claude",
            "Max 20x",
            (rows.Window("5h", 41, "2026-09-28T14:20:00Z"),),
            "ok",
            "",
            "2026-09-28T12:00:00Z",
        )
        self.assertEqual(row, rows.Row.from_dict(row.to_dict()))

    def test_an_unknown_status_is_refused(self) -> None:
        value = rows.Row("glm", "", (), "GLM", "", (), "ok", "", "2026-09-28T12:00:00Z").to_dict()
        value["status"] = "fine"
        with self.assertRaises(ValueError):
            rows.Row.from_dict(value)


class FetchTests(unittest.TestCase):
    def test_json_is_returned(self) -> None:
        self.assertEqual(
            {"a": 1}, rows.fetch_json(object(), lambda *_a, **_k: _Response(b'{"a": 1}'))
        )  # type: ignore[arg-type]  # reason: the test passes a test double or a deliberately malformed argument

    def test_failures_carry_a_code_and_never_a_body(self) -> None:
        def refuse(*_a: object, **_k: object) -> object:
            raise error.HTTPError(
                "https://example.invalid",
                401,
                "Unauthorized",
                None,
                io.BytesIO(b"echoed-credential"),
            )  # type: ignore[arg-type]  # reason: the test passes a test double or a deliberately malformed argument

        with self.assertRaises(rows.ReadError) as caught:
            rows.fetch_json(object(), refuse)  # type: ignore[arg-type]  # reason: the test passes a test double or a deliberately malformed argument
        self.assertEqual("HTTP 401", str(caught.exception))

        def unreachable(*_a: object, **_k: object) -> object:
            raise error.URLError("refused")

        with self.assertRaises(rows.ReadError) as caught:
            rows.fetch_json(object(), unreachable)  # type: ignore[arg-type]  # reason: the test passes a test double or a deliberately malformed argument
        self.assertEqual("network failure", str(caught.exception))

        with self.assertRaises(rows.ReadError) as caught:
            rows.fetch_json(object(), lambda *_a, **_k: _Response(b"<html>"))  # type: ignore[arg-type]  # reason: the test passes a test double or a deliberately malformed argument
        self.assertEqual("unexpected response", str(caught.exception))


class PaceTests(unittest.TestCase):
    def test_half_elapsed_with_sixty_used_is_ten_points_ahead(self) -> None:
        window = rows.Window("7d", 60, "2026-10-02T00:00:00Z")  # NOW + 3.5 days
        self.assertEqual(10.0, rows.pace(window, NOW))

    def test_a_fractional_lead_keeps_one_decimal(self) -> None:
        window = rows.Window("5h", 62.34, "2026-09-28T14:30:00Z")  # NOW + 2.5h, half elapsed
        self.assertEqual(12.3, rows.pace(window, NOW))

    def test_an_unknown_window_has_no_pace(self) -> None:
        self.assertIsNone(rows.pace(rows.Window("1h", 50, "2026-09-28T13:00:00Z"), NOW))

    def test_missing_numbers_have_no_pace(self) -> None:
        self.assertIsNone(rows.pace(rows.Window("5h", None, "2026-09-28T13:00:00Z"), NOW))
        self.assertIsNone(rows.pace(rows.Window("5h", 50, None), NOW))

    def test_a_past_reset_clamps_elapsed_to_one_hundred(self) -> None:
        self.assertEqual(-90.0, rows.pace(rows.Window("7d", 10, "2026-09-28T06:00:00Z"), NOW))

    def test_half_elapsed_has_no_lead_for_each_window_length(self) -> None:
        self.assertEqual(0.0, rows.pace(rows.Window("5h", 50, "2026-09-28T14:30:00Z"), NOW))
        self.assertEqual(0.0, rows.pace(rows.Window("7d", 50, "2026-10-02T00:00:00Z"), NOW))
        self.assertEqual(0.0, rows.pace(rows.Window("30d", 50, "2026-10-13T12:00:00Z"), NOW))

    def test_a_reset_beyond_the_window_clamps_elapsed_to_zero(self) -> None:
        self.assertEqual(10.0, rows.pace(rows.Window("5h", 10, "2026-09-28T22:00:00Z"), NOW))

    def test_each_window_length_is_the_nominal_span(self) -> None:
        self.assertEqual({"5h": 18000, "7d": 604800, "30d": 2592000}, rows.WINDOW_SECONDS)


class RenewalHintTests(unittest.TestCase):
    def test_a_long_window_with_room_hints(self) -> None:
        self.assertEqual(
            "7d renews in 9h with 60% unused",
            rows.renewal_hint(rows.Window("7d", 40, "2026-09-28T21:00:00Z"), NOW),
        )
        self.assertEqual(
            "30d renews in 1h with 60% unused",
            rows.renewal_hint(rows.Window("30d", 40, "2026-09-28T12:20:00Z"), NOW),
        )

    def test_a_window_with_little_room_does_not_hint(self) -> None:
        self.assertIsNone(rows.renewal_hint(rows.Window("7d", 90, "2026-09-28T21:00:00Z"), NOW))

    def test_the_short_window_never_hints(self) -> None:
        self.assertIsNone(rows.renewal_hint(rows.Window("5h", 10, "2026-09-28T14:00:00Z"), NOW))

    def test_a_reset_beyond_a_day_does_not_hint(self) -> None:
        self.assertIsNone(rows.renewal_hint(rows.Window("7d", 40, "2026-09-30T18:00:00Z"), NOW))

    def test_the_hint_threshold_is_strictly_under_eighty_five(self) -> None:
        for used in (84, 84.9):
            self.assertIsNotNone(
                rows.renewal_hint(rows.Window("7d", used, "2026-09-28T22:00:00Z"), NOW)
            )
        for used in (85, 86):
            self.assertIsNone(
                rows.renewal_hint(rows.Window("7d", used, "2026-09-28T22:00:00Z"), NOW)
            )

    def test_the_hint_window_includes_exactly_one_day(self) -> None:
        self.assertIsNotNone(rows.renewal_hint(rows.Window("7d", 40, "2026-09-29T12:00:00Z"), NOW))
        self.assertIsNone(rows.renewal_hint(rows.Window("7d", 40, "2026-09-29T12:00:01Z"), NOW))

    def test_a_reset_at_the_present_moment_does_not_hint(self) -> None:
        self.assertIsNone(rows.renewal_hint(rows.Window("7d", 40, "2026-09-28T12:00:00Z"), NOW))
        self.assertEqual(
            "7d renews in 1h with 60% unused",
            rows.renewal_hint(rows.Window("7d", 40, "2026-09-28T12:00:01Z"), NOW),
        )

    def test_hours_are_rounded_down(self) -> None:
        self.assertEqual(
            "7d renews in 10h with 60% unused",
            rows.renewal_hint(rows.Window("7d", 40, "2026-09-28T22:59:59Z"), NOW),
        )


class RowDetailTests(unittest.TestCase):
    def row(self, windows: tuple[rows.Window, ...], detail: str) -> rows.Row:
        return rows.Row(
            "claude",
            "",
            (),
            "Claude",
            "Max 20x",
            windows,
            "ok",
            detail,
            "2026-09-28T12:00:00Z",
        )

    def test_the_detail_carries_the_hint(self) -> None:
        row = self.row((rows.Window("7d", 40, "2026-09-28T21:00:00Z"),), "note")
        self.assertEqual("note; 7d renews in 9h with 60% unused", rows.row_detail(row, NOW))

    def test_no_detail_and_no_hint_stay_empty(self) -> None:
        self.assertEqual("", rows.row_detail(self.row((), ""), NOW))

    def test_a_row_with_windows_and_detail_shows_both(self) -> None:
        row = self.row(
            (rows.Window("5h", 41, "2026-09-28T14:20:00Z"),),
            "resting until 2026-09-28 13:00 UTC (quota)",
        )
        lines = rows.render_table([row], now=NOW).splitlines()
        self.assertIn("5h 41% resets 14:20", lines[1])
        self.assertIn("resting until 2026-09-28 13:00 UTC (quota)", lines[1])


class UsageCellTests(unittest.TestCase):
    def usage_line(self, windows: tuple[rows.Window, ...], detail: str) -> str:
        row = rows.Row(
            "claude",
            "home",
            (),
            "Claude",
            "Max 20x",
            windows,
            "ok",
            detail,
            "2026-09-28T12:00:00Z",
        )
        return rows.render_table([row], now=NOW).splitlines()[1]

    def test_windows_and_detail_are_separated_by_two_spaces(self) -> None:
        line = self.usage_line((rows.Window("5h", 41, "2026-09-28T14:20:00Z"),), "note")
        self.assertIn("5h 41% resets 14:20  note", line)

    def test_a_detail_without_windows_is_the_whole_cell(self) -> None:
        line = self.usage_line((), "only a note")
        self.assertIn("only a note", line)

    def test_neither_windows_nor_detail_renders_a_dash(self) -> None:
        line = self.usage_line((), "")
        self.assertEqual(1, line.count("-"))


class TableTests(unittest.TestCase):
    def test_rows_render_with_reset_times_and_routes(self) -> None:
        table = rows.render_table(
            [
                rows.Row(
                    "claude",
                    "work",
                    (),
                    "Claude",
                    "Max 20x",
                    (
                        rows.Window("5h", 92, "2026-09-28T14:20:00Z"),
                        rows.Window("7d", 63, "2026-10-01T09:00:00Z"),
                    ),
                    "warn",
                    "",
                    "2026-09-28T12:00:00Z",
                ),
                rows.Row(
                    "claude",
                    "home",
                    ("claude-home",),
                    "Claude",
                    "Max 5x",
                    (rows.Window("5h", 4, None),),
                    "ok",
                    "",
                    "2026-09-28T12:00:00Z",
                ),
                rows.Row(
                    "model-studio",
                    "",
                    (),
                    "Model Studio",
                    "Pro",
                    (),
                    "unknown",
                    "renews 2026-10-21",
                    "2026-09-28T12:00:00Z",
                ),
            ],
            now=NOW,
        )
        lines = table.splitlines()
        self.assertIn("5h 92% resets 14:20", lines[1])
        self.assertIn("7d 63% resets Thu 09:00", lines[1])
        self.assertTrue(lines[1].rstrip().endswith("(default)"))
        self.assertTrue(lines[2].rstrip().endswith("route claude-home"))
        self.assertIn("renews 2026-10-21", lines[3])

    def test_no_rows(self) -> None:
        self.assertEqual("no subscriptions found on this machine\n", rows.render_table([], now=NOW))


if __name__ == "__main__":
    unittest.main()
