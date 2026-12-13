"""Streaming equivalence, memory bounds, and edge-case tests for session_usage."""

from __future__ import annotations

import json
import random
import subprocess
import tracemalloc
from pathlib import Path
from typing import Any

import pytest

from pitwall.agents import cli
from pitwall.agents.paths import ledger_path
from pitwall.agents.queue_store import QueueStore
from pitwall.agents.session_usage import (
    SessionTotals,
    _public_totals,
    iter_finished,
    load_finished,
    render_text,
    summarize,
)
from pitwall.agents.since import since_report
from pitwall.agents.token_usage import TokenUsage

# --- Frozen copy of the pre-streaming baseline algorithm for equivalence oracle ---


def _old_load_finished(env: dict[str, str]) -> list[dict[str, Any]]:
    path = ledger_path(env)
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    rows: list[dict[str, Any]] = []
    for line in lines:
        if not line.strip():
            continue
        try:
            value = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict) and value.get("event") == "finished":
            rows.append(value)
    return rows


def _old_summarize(
    rows: list[dict[str, Any]], *, session: str | None = None, since: str | None = None
) -> list[SessionTotals]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        if row.get("event") != "finished":
            continue
        key = row.get("session")
        key = key if isinstance(key, str) and key else "unattributed"
        timestamp = row.get("ts")
        timestamp = timestamp if isinstance(timestamp, str) else ""
        if session is not None and key != session:
            continue
        if since is not None and timestamp[:10] < since:
            continue
        grouped.setdefault(key, []).append(row)

    totals: list[SessionTotals] = []
    for key, group in grouped.items():
        usage_total: TokenUsage | None = None
        by_model: dict[tuple[str, str], TokenUsage] = {}
        model_dispatches: dict[tuple[str, str], int] = {}
        with_usage = 0
        cost_known = 0
        timestamps: list[str] = []
        for row in group:
            timestamp = row.get("ts")
            if isinstance(timestamp, str) and timestamp:
                timestamps.append(timestamp)
            raw_usage = row.get("usage")
            try:
                usage = (
                    TokenUsage.from_public_dict(raw_usage) if isinstance(raw_usage, dict) else None
                )
            except ValueError:
                usage = None
            if usage is None:
                continue
            with_usage += 1
            usage_total = usage if usage_total is None else usage_total + usage
            shim = row.get("shim")
            model = row.get("model")
            model_key = (
                shim if isinstance(shim, str) and shim else "unknown",
                model if isinstance(model, str) and model else "unknown",
            )
            by_model[model_key] = (
                usage if model_key not in by_model else by_model[model_key] + usage
            )
            model_dispatches[model_key] = model_dispatches.get(model_key, 0) + 1
            if usage.cost_usd is not None:
                cost_known += 1
        first_ts = min(timestamps, default="")
        last_ts = max(timestamps, default="")
        totals.append(
            SessionTotals(
                session=key,
                dispatches=len(group),
                with_usage=with_usage,
                without_usage=len(group) - with_usage,
                usage=usage_total,
                first_ts=first_ts,
                last_ts=last_ts,
                by_model=by_model,
                model_dispatches=model_dispatches,
                cost_known=cost_known,
            )
        )
    return sorted(totals, key=lambda item: (item.last_ts, item.session), reverse=True)


# --- Helpers ---


def _write_synthetic_ledger(path: Path, count: int) -> None:
    with path.open("w", encoding="utf-8") as handle:
        for i in range(count):
            handle.write(
                json.dumps(
                    {
                        "event": "finished",
                        "session": str(i // 10),
                        "shim": "qwen",
                        "model": "fixture",
                        "ts": "2026-12-13T12:00:00Z",
                        "wall_s": 7,
                        "outcome": "ok",
                        "dispatch_id": str(i),
                    }
                )
                + "\n"
            )


def _measure_session_1_peak(env: dict[str, str]) -> tuple[int, list[SessionTotals]]:
    tracemalloc.start()
    try:
        base = tracemalloc.get_traced_memory()[0]
        totals = summarize(iter_finished(env, session="1"), session="1")
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    return peak - base, totals


def _random_ledger_lines(rng: random.Random, count: int) -> list[str]:
    sessions: list[Any] = ["alpha", "beta", "gamma", "", None, 42]
    shims: list[Any] = ["qwen", "codex", "claude", "", None]
    models: list[Any] = ["fixture-a", "fixture-b", "", None]
    timestamps: list[Any] = [
        "2026-10-01T09:00:00Z",
        "2026-10-10T00:00:00Z",
        "2026-10-15T12:30:00Z",
        "2026-12-01T23:59:59Z",
        "",
        None,
        12345,
    ]
    lines: list[str] = []
    for i in range(count):
        kind = rng.random()
        if kind < 0.08:
            lines.append(rng.choice(["", "   ", "\t  "]))
            continue
        if kind < 0.14:
            lines.append(rng.choice(["{not-json", "[1, 2, 3]", "null", '"just-a-string"', "123"]))
            continue
        event = "finished" if rng.random() < 0.8 else rng.choice(["started", "failed", None])
        row: dict[str, Any] = {
            "shim": rng.choice(shims),
            "model": rng.choice(models),
            "dispatch_id": f"d-{i}",
        }
        if event is not None:
            row["event"] = event
        sess = rng.choice(sessions)
        if sess is not None or rng.random() < 0.5:
            row["session"] = sess
        ts = rng.choice(timestamps)
        if ts is not None or rng.random() < 0.5:
            row["ts"] = ts
        usage_kind = rng.random()
        if usage_kind < 0.55:
            row["usage"] = {
                "inputTokens": rng.randint(0, 1000),
                "outputTokens": rng.randint(0, 500),
                "cacheReadTokens": rng.choice([None, rng.randint(0, 200)]),
                "cacheWriteTokens": rng.choice([None, rng.randint(0, 100)]),
                "reasoningTokens": rng.choice([None, rng.randint(0, 50)]),
                "totalTokens": rng.randint(10, 2000),
                "costUsd": rng.choice([None, round(rng.uniform(0.0, 2.5), 4)]),
                "complete": rng.choice([True, False]),
                "source": rng.choice(["harness-json", "estimated"]),
            }
        elif usage_kind < 0.70:
            row["usage"] = {"inputTokens": 10}  # invalid: missing outputTokens
        lines.append(json.dumps(row))
    return lines


# --- Tests ---


def test_randomized_equivalence_against_baseline(tmp_path: Path) -> None:
    for seed in range(5):
        rng = random.Random(seed)
        ledger = tmp_path / f"ledger_{seed}.jsonl"
        ledger.write_text("\n".join(_random_ledger_lines(rng, 250)) + "\n", encoding="utf-8")
        env = {"PITWALL_AGENTS_LEDGER": str(ledger)}

        old_rows = _old_load_finished(env)
        assert load_finished(env) == old_rows
        assert list(iter_finished(env)) == old_rows

        for session_filter in (None, "alpha", "unattributed", "missing-session"):
            for since_filter in (None, "2026-10-10", "2026-11-01", "2099-01-01"):
                old_totals = _old_summarize(old_rows, session=session_filter, since=since_filter)
                new_stream_totals = summarize(
                    iter_finished(env, session=session_filter, since=since_filter),
                    session=session_filter,
                    since=since_filter,
                )
                new_compat_totals = summarize(
                    load_finished(env), session=session_filter, since=since_filter
                )

                assert new_stream_totals == old_totals
                assert new_compat_totals == old_totals
                assert json.dumps([_public_totals(item) for item in new_stream_totals]) == (
                    json.dumps([_public_totals(item) for item in old_totals])
                )
                assert render_text(new_stream_totals) == render_text(old_totals)


def test_streaming_memory_bounds_and_250k_ratio(tmp_path: Path) -> None:
    five_mib = 5 * 1024 * 1024
    expected_ids = [str(i) for i in range(10, 20)]
    peaks: dict[int, int] = {}

    for count in (1_000, 25_000, 250_000):
        ledger = tmp_path / f"ledger_{count}.jsonl"
        _write_synthetic_ledger(ledger, count)
        env = {"PITWALL_AGENTS_LEDGER": str(ledger)}

        selected_ids = [row["dispatch_id"] for row in iter_finished(env, session="1")]
        assert selected_ids == expected_ids

        inc_peak, totals = _measure_session_1_peak(env)
        peaks[count] = inc_peak
        assert len(totals) == 1
        assert totals[0].session == "1"
        assert totals[0].dispatches == 10
        assert inc_peak < five_mib, f"incremental peak {inc_peak} bytes at N={count} exceeded 5 MiB"

    ratio = peaks[250_000] / peaks[25_000]
    assert ratio < 2.0, f"250k/25k peak ratio {ratio:.3f} >= 2.0"


def test_unicode_multibyte_and_invalid_utf8_line_skipped(tmp_path: Path) -> None:
    ledger = tmp_path / "unicode.jsonl"
    valid_one = json.dumps(
        {
            "event": "finished",
            "session": "café-日本語-🚀",
            "shim": "qwen",
            "model": "qwen-αβγ",
            "ts": "2026-12-13T12:00:00Z",
            "dispatch_id": "u-1",
            "usage": {"inputTokens": 5, "outputTokens": 3, "totalTokens": 8},
        },
        ensure_ascii=False,
    ).encode("utf-8")
    invalid_utf8 = b'{"event":"finished","session":"bad-\xff\xfe","ts":"2026-12-13T12:01:00Z","dispatch_id":"bad"}\n'
    valid_two = json.dumps(
        {
            "event": "finished",
            "session": "after-corrupt",
            "shim": "qwen",
            "model": "fixture",
            "ts": "2026-12-13T12:02:00Z",
            "dispatch_id": "u-2",
        }
    ).encode("utf-8")
    ledger.write_bytes(valid_one + b"\n" + invalid_utf8 + valid_two + b"\n")
    env = {"PITWALL_AGENTS_LEDGER": str(ledger)}

    rows = list(iter_finished(env))
    assert [row["dispatch_id"] for row in rows] == ["u-1", "u-2"]
    assert rows[0]["session"] == "café-日本語-🚀"
    assert rows[0]["model"] == "qwen-αβγ"

    totals = summarize(iter_finished(env))
    assert [item.session for item in totals] == ["after-corrupt", "café-日本語-🚀"]
    assert totals[1].usage is not None
    assert totals[1].usage.total_tokens == 8


def test_missing_and_unreadable_ledger_yield_nothing(tmp_path: Path) -> None:
    missing = tmp_path / "does-not-exist.jsonl"
    assert list(iter_finished({"PITWALL_AGENTS_LEDGER": str(missing)})) == []
    assert load_finished({"PITWALL_AGENTS_LEDGER": str(missing)}) == []
    assert summarize(iter_finished({"PITWALL_AGENTS_LEDGER": str(missing)})) == []

    directory = tmp_path / "dir-as-ledger"
    directory.mkdir()
    assert list(iter_finished({"PITWALL_AGENTS_LEDGER": str(directory)})) == []
    assert load_finished({"PITWALL_AGENTS_LEDGER": str(directory)}) == []


def test_iter_finished_never_calls_read_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ledger = tmp_path / "stream.jsonl"
    _write_synthetic_ledger(ledger, 50)
    env = {"PITWALL_AGENTS_LEDGER": str(ledger)}

    def fail_read_text(*args: Any, **kwargs: Any) -> str:
        raise AssertionError("read_text must not be called")

    monkeypatch.setattr(Path, "read_text", fail_read_text)
    rows = list(iter_finished(env, session="1"))
    assert [row["dispatch_id"] for row in rows] == [str(i) for i in range(10, 20)]


def test_cli_runs_usage_and_since_report_use_streaming(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    ledger = tmp_path / "ledger.jsonl"
    _write_synthetic_ledger(ledger, 40)
    # Add a row with usage for dispatch_id "10" and an unrelated dispatch plus invalid UTF-8
    with ledger.open("ab") as handle:
        handle.write(
            b'{"event":"finished","session":"1","shim":"qwen","model":"fixture",'
            b'"ts":"2026-12-13T13:00:00Z","dispatch_id":"10",'
            b'"usage":{"inputTokens":12,"outputTokens":8,"totalTokens":20,"costUsd":0.25}}\n'
        )
        handle.write(b'{"event":"finished","session":"99","dispatch_id":"unrelated-\xff"}\n')

    monkeypatch.setenv("PITWALL_AGENTS_LEDGER", str(ledger))

    def fail_read_text(self: Path, *args: Any, **kwargs: Any) -> str:
        if self == ledger:
            raise AssertionError("read_text must not be called on ledger")
        return original_read_text(self, *args, **kwargs)

    original_read_text = Path.read_text
    monkeypatch.setattr(Path, "read_text", fail_read_text)

    rc = cli.main(["runs", "usage", "--session", "1", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    [session_entry] = payload["sessions"]
    assert session_entry["session"] == "1"
    assert session_entry["dispatches"] == 11
    assert session_entry["withUsage"] == 1
    assert session_entry["usage"]["totalTokens"] == 20

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
    (repo / "seed.txt").write_text("seed\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "seed.txt"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "seed"], check=True)
    env = {
        "PITWALL_AGENTS_STATE_HOME": str(tmp_path / "state"),
        "PITWALL_AGENTS_LEDGER": str(ledger),
    }
    store = QueueStore(env, repo)
    store.add(
        [
            {
                "title": "task-one",
                "brief": "x",
                "state": "merged",
                "finishedAt": "2026-12-13T13:00:00Z",
                "attempts": [{"attempt": 1, "dispatchId": "10"}],
            }
        ]
    )
    report = since_report(env, repo, now="2026-12-13T14:00:00Z")
    assert report["cost"]["total"]["totalTokens"] == 20
    assert report["cost"]["tasks"]["T-001"]["costUsd"] == 0.25
