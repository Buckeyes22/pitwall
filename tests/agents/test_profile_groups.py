"""``[agents.profiles.groups]`` route groups: validation and TOML round trip."""

from __future__ import annotations

import unittest
from typing import Any

from pitwall.agents import profiles, profiles_toml
from pitwall.agents.registry import load_registry


def document(groups: dict[str, Any] | None = None) -> dict[str, Any]:
    models = {
        name: {"model": name, "harness": "opencode"}
        for name in ("alpha", "beta", "gamma", "delta", "epsilon", "zeta", "eta", "theta", "iota")
    }
    data: dict[str, Any] = {
        "schemaVersion": 1,
        "defaults": {"harness": "opencode", "endpointHarness": "qwen"},
        "models": models,
    }
    if groups is not None:
        data["groups"] = groups
    return data


class ProfileGroupsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.registry = load_registry()

    def validate(self, groups: dict[str, Any]) -> dict[str, Any]:
        return profiles.validate_profiles(document(groups), registry=self.registry)

    def assert_rejected(self, groups: dict[str, Any], message: str) -> None:
        with self.assertRaises(profiles.ProfilesError) as caught:
            self.validate(groups)
        self.assertIn(message, str(caught.exception))

    def test_valid_group_is_kept(self) -> None:
        normalized = self.validate({"cheap-read": {"members": ["alpha", "beta"]}})
        self.assertEqual({"cheap-read": {"members": ["alpha", "beta"]}}, normalized["groups"])

    def test_one_member_is_rejected(self) -> None:
        self.assert_rejected(
            {"g": {"members": ["alpha"]}},
            "groups.g: members must list 2 to 8 unique route names",
        )

    def test_nine_members_are_rejected(self) -> None:
        members = ["alpha", "beta", "gamma", "delta", "epsilon", "zeta", "eta", "theta", "iota"]
        self.assert_rejected(
            {"g": {"members": members}},
            "groups.g: members must list 2 to 8 unique route names",
        )

    def test_duplicate_member_is_rejected(self) -> None:
        self.assert_rejected(
            {"g": {"members": ["alpha", "alpha"]}},
            "groups.g: members must list 2 to 8 unique route names",
        )

    def test_unknown_route_is_rejected(self) -> None:
        self.assert_rejected(
            {"g": {"members": ["alpha", "missing"]}},
            "groups.g: unknown route 'missing'",
        )

    def test_harness_override_member_is_rejected(self) -> None:
        self.assert_rejected(
            {"g": {"members": ["alpha", "beta@codex"]}},
            "groups.g: unknown route 'beta@codex'",
        )

    def test_group_named_like_a_route_is_rejected(self) -> None:
        self.assert_rejected(
            {"alpha": {"members": ["alpha", "beta"]}},
            "groups.alpha: the name is already a route",
        )

    def test_extra_key_is_rejected(self) -> None:
        self.assert_rejected(
            {"g": {"members": ["alpha", "beta"], "note": "x"}},
            "groups.g: unknown key 'note'",
        )

    def test_toml_round_trip_keeps_groups_between_models_and_pitwall(self) -> None:
        data = document({"cheap-read": {"members": ["alpha", "beta"]}})
        data["pitwall"] = {"autoRegister": {"write": "alpha"}}
        normalized = profiles.validate_profiles(data, registry=self.registry)
        rendered = profiles_toml.render(normalized)
        self.assertLess(
            rendered.index("[agents.profiles.models"),
            rendered.index("[agents.profiles.groups.cheap-read]"),
        )
        self.assertLess(
            rendered.index("[agents.profiles.groups.cheap-read]"),
            rendered.index("[agents.profiles.pitwall"),
        )
        parsed = profiles_toml.parse(rendered)
        self.assertEqual({"cheap-read": {"members": ["alpha", "beta"]}}, parsed["groups"])
        self.assertEqual(
            normalized,
            profiles.validate_profiles(parsed, registry=self.registry),
        )


if __name__ == "__main__":
    unittest.main()
