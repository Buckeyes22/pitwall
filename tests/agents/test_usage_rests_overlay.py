"""An active rest overlays its account's usage row, live or cached."""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

from pitwall.agents import profiles, usage
from pitwall.agents.registry import load_registry
from pitwall.agents.rests import Rest, rest_path
from pitwall.agents.usage import cache
from tests.agents.usage_test_support import FakeOpener

ROOT = Path(__file__).resolve().parents[2]

NOW = datetime(2026, 9, 28, 12, 0, 0, tzinfo=UTC)
GLM_OK = {"code": 200, "data": {"level": "pro", "limits": []}}
CACHED_OK = {
    "plan": "glm",
    "account": "",
    "routes": [],
    "label": "GLM",
    "tier": "Pro",
    "windows": [],
    "status": "ok",
    "detail": "",
    "observed_at": "2026-09-28T12:00:00Z",
}


def write_rest(env: dict[str, str], subject: str, *, kind: str, until: datetime) -> None:
    rest = Rest(
        subject=subject,
        kind=kind,
        until=until,
        until_source="reported",
        rung=0,
        failures=1,
        dispatch_id="d-1",
        harness="codex",
        route=None,
        evidence="e",
        set_at=NOW - timedelta(minutes=1),
    )
    path = rest_path(env, subject)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(rest.to_dict()), encoding="utf-8")


class RestOverlayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.registry = load_registry()

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.env = {"HOME": str(self.home), "XDG_STATE_HOME": str(self.home / "state")}
        self.config = profiles.validate_profiles(profiles.empty_profiles(), registry=self.registry)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def collect(
        self,
        opener: FakeOpener,
        *,
        now: datetime = NOW,
        installed: tuple[str, ...] = (),
    ) -> list[usage.Row]:
        return usage.collect(
            self.env,
            registry=self.registry,
            routes_config=self.config,
            home=self.home,
            now=now,
            opener=opener,
            installed=lambda harness: harness in installed,
        )

    def test_resting_account_shows_limit(self) -> None:
        self.env["GLM_API_KEY"] = "glm-key"  # pragma: allowlist secret
        write_rest(self.env, "glm", kind="quota", until=NOW + timedelta(hours=1))
        (row,) = self.collect(FakeOpener({"quota/limit": GLM_OK}))
        self.assertEqual("limit", row.status)
        self.assertIn("resting until", row.detail)
        self.assertIn("(quota)", row.detail)
        self.assertEqual("resting until 2026-09-28 13:00 UTC (quota)", row.detail)

    def test_rest_time_is_shown_in_utc_whatever_its_offset(self) -> None:
        self.env["GLM_API_KEY"] = "glm-key"  # pragma: allowlist secret
        write_rest(
            self.env,
            "glm",
            kind="quota",
            until=datetime(2026, 12, 7, 5, 30, tzinfo=timezone(timedelta(hours=2))),
        )
        (row,) = self.collect(FakeOpener({"quota/limit": GLM_OK}))
        self.assertEqual("limit", row.status)
        self.assertIn("resting until 2026-12-07 03:30 UTC", row.detail)

    def test_ended_rest_has_no_effect(self) -> None:
        self.env["GLM_API_KEY"] = "glm-key"  # pragma: allowlist secret
        write_rest(self.env, "glm", kind="quota", until=NOW - timedelta(minutes=1))
        (row,) = self.collect(FakeOpener({"quota/limit": GLM_OK}))
        self.assertEqual(("ok", ""), (row.status, row.detail))

    def test_cached_ok_row_is_overlaid(self) -> None:
        self.env["GLM_API_KEY"] = "glm-key"  # pragma: allowlist secret
        cache.store(self.env, "glm", "", NOW.timestamp(), row=CACHED_OK, error=None)
        write_rest(self.env, "glm", kind="quota", until=NOW + timedelta(hours=1))
        opener = FakeOpener()
        (row,) = self.collect(opener)
        self.assertEqual([], opener.calls)
        self.assertEqual("limit", row.status)
        self.assertEqual("resting until 2026-09-28 13:00 UTC (quota)", row.detail)

    def test_harness_only_plan_rest(self) -> None:
        write_rest(self.env, "kimi", kind="quota", until=NOW + timedelta(hours=2))
        (row,) = self.collect(FakeOpener(), installed=("kimi",))
        self.assertEqual(("kimi", "limit"), (row.plan, row.status))
        self.assertEqual("no usage source; resting until 2026-09-28 14:00 UTC (quota)", row.detail)


if __name__ == "__main__":
    unittest.main()
