"""Away summary and per-task cost for the project queue (plan Task 18, spec 7.3)."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from pitwall.agents.paths import ledger_path
from pitwall.agents.queue_store import QueueError, QueueStore
from pitwall.agents.since import since_report
from pitwall.agents.token_usage import TokenUsage

NOW = "2026-12-05T12:00:00.000Z"


def make_env(tmp_path: Path) -> dict[str, str]:
    return {
        "PITWALL_AGENTS_STATE_HOME": str(tmp_path / "state"),
        "HOME": str(tmp_path / "home"),
        "PATH": os.environ.get("PATH", ""),
    }


def make_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
    (repo / "seed.txt").write_text("seed\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "seed.txt"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "seed"], check=True)
    return repo


@pytest.fixture
def setup(tmp_path: Path) -> tuple[dict[str, str], Path, QueueStore]:
    env = make_env(tmp_path)
    repo = make_repo(tmp_path)
    return env, repo, QueueStore(env, repo)


def ledger_row(env: dict[str, str], dispatch_id: str, usage: dict[str, Any] | None) -> None:
    path = ledger_path(env)
    path.parent.mkdir(parents=True, exist_ok=True)
    row: dict[str, Any] = {
        "event": "finished",
        "dispatch_id": dispatch_id,
        "ts": "2026-12-05T00:00:00.000Z",
    }
    if usage is not None:
        row["usage"] = usage
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row) + "\n")


def usage(input_tokens: int, output_tokens: int, cost: float | None = None) -> dict[str, Any]:
    return TokenUsage(input_tokens, output_tokens, cost_usd=cost).to_public_dict()


def test_report_lists_merged_stuck_waiting(
    setup: tuple[dict[str, str], Path, QueueStore],
) -> None:
    env, repo, store = setup
    store.add(
        [
            {
                "title": "landed",
                "brief": "x",
                "state": "merged",
                "finishedAt": "2026-12-05T10:00:00Z",
            },
            {
                "title": "read only",
                "brief": "x",
                "mode": "read",
                "state": "succeeded",
                "finishedAt": "2026-12-05T09:00:00Z",
            },
            {
                "title": "broke",
                "brief": "x",
                "state": "failed",
                "finishedAt": "2026-12-05T08:00:00Z",
                "error": "gate red",
            },
            {
                "title": "waiting",
                "brief": "x",
                "state": "parked",
                "parkReason": "route_down",
                "parkDetail": "route gone",
                "parkedAt": "2026-12-05T07:00:00Z",
            },
        ]
    )

    report = since_report(env, repo, now=NOW)

    assert [item["id"] for item in report["merged"]] == ["T-001", "T-002"]
    assert report["merged"][0] == {
        "id": "T-001",
        "title": "landed",
        "at": "2026-12-05T10:00:00Z",
    }
    assert [item["id"] for item in report["stuck"]] == ["T-003", "T-004"]
    assert report["stuck"][0]["reason"] == "gate red"
    assert report["stuck"][0]["state"] == "failed"
    assert report["stuck"][1]["reason"] == "route_down"
    assert report["stuck"][1]["at"] == "2026-12-05T07:00:00Z"
    assert report["waiting_on_you"] == [
        {
            "task_id": "T-004",
            "reason": "route_down",
            "unblocks": 0,
            "age_seconds": 5 * 3600.0,
        }
    ]
    assert report["pushed"] is False


def test_window_filters_events(setup: tuple[dict[str, str], Path, QueueStore]) -> None:
    env, repo, store = setup
    store.add(
        [
            {
                "title": "older",
                "brief": "x",
                "state": "merged",
                "finishedAt": "2026-12-01T00:00:00Z",
            },
            {
                "title": "newer",
                "brief": "x",
                "state": "merged",
                "finishedAt": "2026-12-05T06:00:00Z",
            },
        ]
    )

    day = since_report(env, repo, window="24h", now=NOW)
    assert [item["id"] for item in day["merged"]] == ["T-002"]
    assert day["since"] == "2026-12-04T12:00:00.000Z"

    def mark(document: dict[str, Any]) -> None:
        document["lastSeenAt"] = "2026-12-04T12:00:00Z"

    store.edit(mark)
    seen = since_report(env, repo, window="last-seen", now=NOW)
    assert seen["since"] == "2026-12-04T12:00:00Z"
    assert [item["id"] for item in seen["merged"]] == ["T-002"]


def test_mark_moves_seen_time(setup: tuple[dict[str, str], Path, QueueStore]) -> None:
    env, repo, store = setup

    def previous(document: dict[str, Any]) -> None:
        document["lastSeenAt"] = "2026-12-04T00:00:00Z"

    store.edit(previous)

    report = since_report(env, repo, window="last-seen", mark=True, now=NOW)

    assert report["since"] == "2026-12-04T00:00:00Z"
    assert store.read()["lastSeenAt"] == NOW


def test_cost_sums_attempts_and_fix_rounds(
    setup: tuple[dict[str, str], Path, QueueStore],
) -> None:
    env, repo, store = setup
    store.add(
        [
            {
                "title": "spent",
                "brief": "x",
                "state": "merged",
                "finishedAt": "2026-12-05T10:00:00Z",
                "attempts": [
                    {"attempt": 1, "dispatchId": "d-1"},
                    {"attempt": 2, "dispatchId": "d-2", "fixRound": True},
                ],
                # The same dispatch as an attempt and a gate round must count once.
                "gateRounds": [
                    {"round": 0, "dispatchId": "d-1"},
                    {"round": 1, "dispatchId": "d-3"},
                ],
            }
        ]
    )
    ledger_row(env, "d-1", usage(100, 10, cost=1.0))
    ledger_row(env, "d-2", usage(200, 20, cost=2.0))

    report = since_report(env, repo, now=NOW)

    expected = usage(300, 30, cost=3.0)
    assert report["cost"]["tasks"] == {"T-001": expected}
    assert report["cost"]["total"] == expected


def test_missing_usage_is_null_not_zero(
    setup: tuple[dict[str, str], Path, QueueStore],
) -> None:
    env, repo, store = setup
    store.add(
        [
            {
                "title": "measured",
                "brief": "x",
                "state": "merged",
                "finishedAt": "2026-12-05T10:00:00Z",
                "attempts": [{"attempt": 1, "dispatchId": "d-1"}],
            },
            {
                "title": "unmeasured",
                "brief": "x",
                "state": "merged",
                "finishedAt": "2026-12-05T09:00:00Z",
                "attempts": [{"attempt": 1, "dispatchId": "d-2"}],
            },
        ]
    )
    measured = usage(100, 10, cost=1.0)
    ledger_row(env, "d-1", measured)
    ledger_row(env, "d-2", None)

    report = since_report(env, repo, now=NOW)

    assert report["cost"]["tasks"]["T-001"] == measured
    assert report["cost"]["tasks"]["T-002"] is None
    assert report["cost"]["total"] == measured


def test_pushed_is_false(setup: tuple[dict[str, str], Path, QueueStore]) -> None:
    env, repo, store = setup
    store.add([{"title": "landed", "brief": "x", "state": "merged"}])

    report = since_report(env, repo, now=NOW)

    assert report["pushed"] is False


def test_unknown_window_raises_queue_error(
    setup: tuple[dict[str, str], Path, QueueStore],
) -> None:
    env, repo, _ = setup

    with pytest.raises(QueueError):
        since_report(env, repo, window="yesterday", now=NOW)


def test_still_parked_task_listed_even_outside_window(
    setup: tuple[dict[str, str], Path, QueueStore],
) -> None:
    env, repo, store = setup
    store.add(
        [
            {
                "title": "old park",
                "brief": "x",
                "state": "parked",
                "parkReason": "fix_rounds_exhausted",
                "parkDetail": "red",
                "parkedAt": "2026-11-01T00:00:00Z",
            },
            {
                "title": "old failure",
                "brief": "x",
                "state": "failed",
                "finishedAt": "2026-11-01T00:00:00Z",
                "error": "boom",
            },
        ]
    )

    report = since_report(env, repo, window="24h", now=NOW)

    assert [item["id"] for item in report["stuck"]] == ["T-001"]


def test_two_finished_rows_for_one_dispatch_are_summed(
    setup: tuple[dict[str, str], Path, QueueStore],
) -> None:
    env, repo, store = setup
    store.add(
        [
            {
                "title": "retried",
                "brief": "x",
                "state": "merged",
                "finishedAt": "2026-12-05T10:00:00Z",
                "attempts": [{"attempt": 1, "dispatchId": "d-1"}],
            }
        ]
    )
    # A shim-level retry writes a second finished row for the same dispatch.
    ledger_row(env, "d-1", usage(100, 10, cost=1.0))
    ledger_row(env, "d-1", usage(50, 5, cost=0.5))

    report = since_report(env, repo, now=NOW)

    expected = usage(150, 15, cost=1.5)
    assert report["cost"]["tasks"] == {"T-001": expected}
    assert report["cost"]["total"] == expected


def test_dispatch_only_in_gate_rounds_is_counted(
    setup: tuple[dict[str, str], Path, QueueStore],
) -> None:
    env, repo, store = setup
    store.add(
        [
            {
                "title": "gated",
                "brief": "x",
                "state": "merged",
                "finishedAt": "2026-12-05T10:00:00Z",
                "attempts": [{"attempt": 1, "dispatchId": "d-1"}],
                "gateRounds": [{"round": 0, "dispatchId": "d-9"}],
            }
        ]
    )
    ledger_row(env, "d-1", usage(100, 10, cost=1.0))
    ledger_row(env, "d-9", usage(40, 4, cost=0.4))

    report = since_report(env, repo, now=NOW)

    expected = usage(140, 14, cost=1.4)
    assert report["cost"]["tasks"] == {"T-001": expected}
    assert report["cost"]["total"] == expected


def test_unparseable_usage_row_is_skipped_not_fatal(
    setup: tuple[dict[str, str], Path, QueueStore],
) -> None:
    env, repo, store = setup
    store.add(
        [
            {
                "title": "partly bad",
                "brief": "x",
                "state": "merged",
                "finishedAt": "2026-12-05T10:00:00Z",
                "attempts": [{"attempt": 1, "dispatchId": "d-1"}],
            }
        ]
    )
    # Missing outputTokens: TokenUsage.from_public_dict rejects this row.
    ledger_row(env, "d-1", {"inputTokens": 100})
    ledger_row(env, "d-1", usage(50, 5, cost=0.5))

    report = since_report(env, repo, now=NOW)

    expected = usage(50, 5, cost=0.5)
    assert report["cost"]["tasks"] == {"T-001": expected}
    assert report["cost"]["total"] == expected
