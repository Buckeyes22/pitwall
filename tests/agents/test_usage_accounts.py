"""Accounts are found from login directories, keys, routes, and installed harnesses."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from pitwall.agents import profiles
from pitwall.agents.registry import (
    load_registry,
)
from pitwall.agents.usage import (
    accounts,
)

ROOT = Path(__file__).resolve().parents[2]


class AccountDiscoveryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.registry = load_registry()

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.env = {"HOME": str(self.home)}

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def login(self, directory: Path, name: str) -> Path:
        directory.mkdir(parents=True, exist_ok=True)
        (directory / name).write_text("{}", encoding="utf-8")
        return directory

    def auth(self, home: Path, mapping: dict[str, object]) -> Path:
        store = home / ".local" / "share" / "opencode"
        store.mkdir(parents=True, exist_ok=True)
        path = store / "auth.json"
        path.write_text(json.dumps(mapping), encoding="utf-8")
        return path

    def database(self, rows: list[tuple[str, str, int, int]], home: Path | None = None) -> Path:
        store = (home or self.home) / ".local" / "share" / "opencode"
        store.mkdir(parents=True, exist_ok=True)
        path = store / "opencode.db"
        connection = sqlite3.connect(path)
        try:
            connection.execute(
                "CREATE TABLE credential ("
                "id TEXT PRIMARY KEY, integration_id TEXT NOT NULL, label TEXT, "
                "value TEXT NOT NULL, connector_id TEXT, method_id TEXT, "
                "active INTEGER NOT NULL, time_created INTEGER, time_updated INTEGER)"
            )
            connection.executemany(
                "INSERT INTO credential (id, integration_id, label, value, active, "
                "time_created, time_updated) VALUES (?, ?, '', ?, ?, ?, ?)",
                [
                    (f"c{index}", entry, value, active, updated, updated)
                    for index, (entry, value, active, updated) in enumerate(rows)
                ],
            )
            connection.commit()
        finally:
            connection.close()
        return path

    def config(
        self, models: dict[str, object], endpoints: dict[str, object] | None = None
    ) -> dict[str, object]:
        document = {
            "schemaVersion": 1,
            "defaults": {"harness": "opencode", "endpointHarness": "qwen"},
            "endpoints": endpoints or {},
            "models": models,
        }
        return profiles.validate_profiles(document, registry=self.registry)

    def discover(
        self, config: dict[str, object], installed: tuple[str, ...] = ()
    ) -> list[accounts.Account]:
        return accounts.discover(
            config,
            self.registry,
            self.env,
            self.home,
            installed=lambda harness: harness in installed,
        )

    def test_nothing_configured_gives_no_accounts(self) -> None:
        self.assertEqual([], self.discover(self.config({})))

    def test_one_login_has_no_label(self) -> None:
        self.login(self.home / ".claude", ".credentials.json")
        found = self.discover(
            self.config({"labelled": {"model": "sonnet", "harness": "claude", "account": "work"}})
        )
        self.assertEqual([accounts.Account("claude", "", (), self.home / ".claude")], found)

    def test_a_route_declares_a_second_login(self) -> None:
        self.login(self.home / ".claude", ".credentials.json")
        second = self.login(self.home / "logins" / ".claude-home", ".credentials.json")
        config = self.config(
            {
                "claude-home": {
                    "model": "sonnet",
                    "harness": "claude",
                    "env": {"CLAUDE_CONFIG_DIR": str(second)},
                },
                "claude-home-opus": {
                    "model": "opus",
                    "harness": "claude",
                    "env": {"CLAUDE_CONFIG_DIR": str(second)},
                },
                "claude-work": {"model": "sonnet", "harness": "claude", "account": "work"},
            }
        )
        found = self.discover(config)
        self.assertEqual(
            [
                accounts.Account("claude", "work", (), self.home / ".claude"),
                accounts.Account("claude", "home", ("claude-home", "claude-home-opus"), second),
            ],
            found,
        )

    def test_an_explicit_label_beats_the_directory_name(self) -> None:
        second = self.login(self.home / "logins" / "codex-b", "auth.json")
        config = self.config(
            {
                "spare": {
                    "model": "gpt-5.6-sol",
                    "harness": "codex",
                    "env": {"CODEX_HOME": str(second)},
                    "account": "spare",
                }
            }
        )
        self.assertEqual(
            [accounts.Account("codex", "spare", ("spare",), second)], self.discover(config)
        )

    def test_a_home_relative_directory_is_expanded(self) -> None:
        second = self.login(self.home / "logins" / "second", ".credentials.json")
        config = self.config(
            {
                "two": {
                    "model": "sonnet",
                    "harness": "claude",
                    "env": {"CLAUDE_CONFIG_DIR": "~/logins/second"},
                }
            }
        )
        self.assertEqual(
            [accounts.Account("claude", "second", ("two",), second)], self.discover(config)
        )

    def test_a_missing_or_relative_login_directory_is_a_problem_that_names_the_route(self) -> None:
        config = self.config(
            {
                "gone": {
                    "model": "sonnet",
                    "harness": "claude",
                    "env": {"CLAUDE_CONFIG_DIR": str(self.home / "nowhere")},
                },
                "loose": {
                    "model": "sonnet",
                    "harness": "claude",
                    "env": {"CLAUDE_CONFIG_DIR": "logins/relative"},
                },
            }
        )
        problems = {account.label: account.problem for account in self.discover(config)}
        self.assertEqual(
            "route gone names a login directory with no login in it", problems["nowhere"]
        )
        self.assertEqual(
            "route loose names a login directory that is not an absolute path", problems["relative"]
        )

    def test_labels_never_collide(self) -> None:
        first = self.login(self.home / "a" / "claude", ".credentials.json")
        second = self.login(self.home / "b" / "claude", ".credentials.json")
        config = self.config(
            {
                "one": {
                    "model": "sonnet",
                    "harness": "claude",
                    "env": {"CLAUDE_CONFIG_DIR": str(first)},
                },
                "two": {
                    "model": "sonnet",
                    "harness": "claude",
                    "env": {"CLAUDE_CONFIG_DIR": str(second)},
                },
            }
        )
        self.assertEqual(["2", "2-2"], [account.label for account in self.discover(config)])

    def test_derived_labels(self) -> None:
        for name, expected in (
            (".claude-work", "work"),
            (".claude", "2"),
            ("codex_b", "b"),
            ("my login!", "my-login"),
            ("x" * 40, "x" * 16),
        ):
            with self.subTest(name=name):
                self.assertEqual(
                    expected,
                    accounts.derived_label(
                        "claude" if "claude" in name else "codex", Path("/srv") / name
                    ),
                )

    def test_keyed_plans_come_from_the_environment_or_the_opencode_store(self) -> None:
        self.assertEqual([], self.discover(self.config({})))
        store = self.home / ".local" / "share" / "opencode"
        store.mkdir(parents=True)
        (store / "auth.json").write_text(
            json.dumps(
                {
                    "zai-coding-plan": {"type": "api", "key": "k1"},
                    "opencode-go": {"type": "api", "key": "k2"},
                }
            ),
            encoding="utf-8",
        )
        self.env["MINIMAX_API_KEY"] = "k3"  # pragma: allowlist secret
        self.assertEqual(
            ["glm", "minimax", "opencode-go"],
            [account.plan for account in self.discover(self.config({}))],
        )

    def test_deepseek_is_found_from_the_opencode_store_entry_named_deepseek(self) -> None:
        store = self.home / ".local" / "share" / "opencode"
        store.mkdir(parents=True)
        (store / "auth.json").write_text(
            json.dumps({"opencode-go": {"type": "api", "key": "k1"}}),
            encoding="utf-8",
        )
        self.assertEqual(
            [],
            [
                account.plan
                for account in self.discover(self.config({}))
                if account.plan == "deepseek"
            ],
        )
        (store / "auth.json").write_text(
            json.dumps({"deepseek": {"type": "api", "key": "ds-key"}}),  # pragma: allowlist secret
            encoding="utf-8",
        )
        self.assertEqual(["deepseek"], [account.plan for account in self.discover(self.config({}))])

    def test_deepseek_is_found_only_with_its_key(self) -> None:
        self.assertEqual([], self.discover(self.config({})))
        self.env["DEEPSEEK_API_KEY"] = "ds-key"  # pragma: allowlist secret
        self.assertEqual(["deepseek"], [account.plan for account in self.discover(self.config({}))])

    def test_a_store_that_is_not_an_object_is_ignored(self) -> None:
        store = self.home / ".local" / "share" / "opencode"
        store.mkdir(parents=True)
        (store / "auth.json").write_text("[]", encoding="utf-8")
        self.assertEqual([], self.discover(self.config({})))

    def test_the_active_database_credential_beats_an_inactive_row_and_auth_json(self) -> None:
        self.database(
            [
                ("opencode-go", json.dumps({"type": "key", "key": "old-key"}), 0, 1),
                ("opencode-go", json.dumps({"type": "key", "key": "db-key"}), 1, 2),
            ]
        )
        self.auth(self.home, {"opencode-go": {"key": "file-key"}})
        self.assertEqual("db-key", accounts.opencode_key(self.env, self.home, "opencode-go"))

    def test_the_newer_of_two_active_rows_wins(self) -> None:
        self.database(
            [
                ("opencode-go", json.dumps({"type": "key", "key": "newer"}), 1, 20),
                ("opencode-go", json.dumps({"type": "key", "key": "older"}), 1, 10),
            ]
        )
        self.assertEqual("newer", accounts.opencode_key(self.env, self.home, "opencode-go"))

    def test_no_active_row_falls_back_to_auth_json(self) -> None:
        self.database([("opencode-go", json.dumps({"type": "key", "key": "old"}), 0, 1)])
        self.auth(self.home, {"opencode-go": {"key": "file-key"}})
        self.assertEqual("file-key", accounts.opencode_key(self.env, self.home, "opencode-go"))

    def test_a_missing_database_falls_back_to_auth_json(self) -> None:
        self.auth(self.home, {"opencode-go": {"key": "file-key"}})
        self.assertEqual("file-key", accounts.opencode_key(self.env, self.home, "opencode-go"))

    def test_a_file_that_is_not_a_database_falls_back_without_raising(self) -> None:
        store = self.home / ".local" / "share" / "opencode"
        store.mkdir(parents=True)
        (store / "opencode.db").write_bytes(b"this is not sqlite")
        self.auth(self.home, {"opencode-go": {"key": "file-key"}})
        self.assertEqual("file-key", accounts.opencode_key(self.env, self.home, "opencode-go"))

    def test_a_malformed_database_value_falls_back_to_auth_json(self) -> None:
        cases = {
            "not-json": "not json",
            "no-key": json.dumps({"type": "key"}),
            "numeric-key": json.dumps({"type": "key", "key": 42}),
            "empty-key": json.dumps({"type": "key", "key": ""}),
            "list": json.dumps(["type", "key"]),
        }
        for name, value in cases.items():
            with self.subTest(name=name):
                home = self.home / name
                self.database([("opencode-go", value, 1, 1)], home)
                self.auth(home, {"opencode-go": {"key": "file-key"}})
                self.assertEqual(
                    "file-key",
                    accounts.opencode_key({"HOME": str(home)}, home, "opencode-go"),
                )

    def test_the_entry_name_is_honored(self) -> None:
        self.database([("deepseek", json.dumps({"type": "key", "key": "ds-key"}), 1, 1)])
        self.auth(self.home, {"opencode-go": {"key": "file-key"}})
        self.assertEqual("file-key", accounts.opencode_key(self.env, self.home, "opencode-go"))
        self.assertEqual("ds-key", accounts.opencode_key(self.env, self.home, "deepseek"))

    def test_the_database_is_opened_read_only(self) -> None:
        path = self.database([("opencode-go", json.dumps({"type": "key", "key": "db-key"}), 1, 1)])
        before_bytes, before_mtime = path.read_bytes(), path.stat().st_mtime_ns
        before_files = sorted(item.name for item in path.parent.iterdir())
        self.assertEqual("db-key", accounts.opencode_key(self.env, self.home, "opencode-go"))
        self.assertEqual(before_bytes, path.read_bytes())
        self.assertEqual(before_mtime, path.stat().st_mtime_ns)
        self.assertEqual(before_files, sorted(item.name for item in path.parent.iterdir()))

    def test_a_missing_database_is_not_created_by_the_lookup(self) -> None:
        store = self.home / ".local" / "share" / "opencode"
        store.mkdir(parents=True)
        before = sorted(item.name for item in store.iterdir())
        self.assertIsNone(accounts.opencode_key(self.env, self.home, "opencode-go"))
        self.assertFalse((store / "opencode.db").exists())
        self.assertEqual(before, sorted(item.name for item in store.iterdir()))

    def test_a_null_database_value_falls_back_to_auth_json(self) -> None:
        store = self.home / ".local" / "share" / "opencode"
        store.mkdir(parents=True)
        connection = sqlite3.connect(store / "opencode.db")
        try:
            connection.execute(
                "CREATE TABLE credential ("
                "id TEXT PRIMARY KEY, integration_id TEXT NOT NULL, value TEXT, "
                "active INTEGER NOT NULL, time_updated INTEGER)"
            )
            connection.execute(
                "INSERT INTO credential (id, integration_id, value, active, time_updated) "
                "VALUES (?, ?, NULL, 1, 1)",
                ("c0", "opencode-go"),
            )
            connection.commit()
        finally:
            connection.close()
        self.auth(self.home, {"opencode-go": {"key": "file-key"}})
        self.assertEqual("file-key", accounts.opencode_key(self.env, self.home, "opencode-go"))

    def test_api_key_prefers_the_environment_and_falls_to_the_active_database_row(self) -> None:
        self.database([("deepseek", json.dumps({"type": "key", "key": "db-key"}), 1, 1)])
        env = {**self.env, "DEEPSEEK_API_KEY": "env-key"}  # pragma: allowlist secret
        self.assertEqual("env-key", accounts.api_key("deepseek", env, self.home))
        self.assertEqual("db-key", accounts.api_key("deepseek", self.env, self.home))

    def test_plans_without_a_reader_need_their_harness(self) -> None:
        found = self.discover(self.config({}), installed=("kimi", "agy"))
        self.assertEqual(["kimi", "gemini"], [account.plan for account in found])

    def test_model_studio_token_plan_endpoints_make_one_account(self) -> None:
        endpoint = {
            "kind": "model-studio",
            "plan": "token-plan-personal",
            "tier": "pro",
            "apiKeyEnv": "MODEL_STUDIO_API_KEY",  # pragma: allowlist secret
            "renewsOn": "2026-09-21",
        }
        payg = {
            "kind": "model-studio",
            "plan": "pay-as-you-go",
            "region": "ap-southeast-1",
            "workspace": "ws-1",
            "apiKeyEnv": "MODEL_STUDIO_PAYG_KEY",  # pragma: allowlist secret
        }
        config = self.config(
            {"flash": {"model": "qwen3.8-flash", "endpoint": "ms", "harness": "opencode"}},
            endpoints={"ms": endpoint, "payg": payg},
        )
        found = self.discover(config)
        self.assertEqual(1, len(found))
        self.assertEqual(
            ("model-studio", "", ("flash",)), (found[0].plan, found[0].label, found[0].routes)
        )
        self.assertEqual(["ms"], [name for name, _endpoint in found[0].endpoints])


if __name__ == "__main__":
    unittest.main()
