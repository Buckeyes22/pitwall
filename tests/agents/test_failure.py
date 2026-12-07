"""Failure classifier tests."""

from __future__ import annotations

import ast
import sys
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

from pitwall.agents.failure import classify_run, classify_text, failure_text

F1_CODEX = '{"type":"error","message":"You\u2019ve hit your usage limit. Visit https://chatgpt.com/settings/usage to purchase more credits or try again at Nov 10th, 2026 11:43 PM."}'
F2_OPENCODE_TOKEN_PLAN = '{"type":"retry","timestamp":1796406112281,"error":{"type":"provider.rate-limit","message":"Your token-plan 1-month quota has been exhausted. The quota will reset at 12-09 16:00:00 UTC.","status":429,"retryAfterMs":425888000}}'
F3_OPENCODE_GO = '{"type":"retry","error":{"message":"Rate limit exceeded. Please try again later.","retryAfterMs":48000}}'
F4_ZAI = '{"type":"retry","error":{"message":"Rate limit reached for requests","code":1302}}'
F5_ZCODE = (
    "ProviderBusinessError: [1308][Usage limit reached for 5 hour. Your limit will reset at "
    "2026-10-06 10:04:26][0f3c2a9b8d7e6f5a4b3c]"
)
F6_MINIMAX = (
    "Error: Token Plan usage limit reached: Upgrade your Token Plan or purchase Credits for more "
    "usage. (2056)"
)
F7_DSH = (
    'RATE_LIMIT: 429: {"message":"Too many requests","type":"rate_limit_error",'
    '"code":"concurrency_limit"}'
)
F8_GROK = (
    "Error: You\u2019ve reached your free Grok Build usage limit for now. Get SuperGrok for much "
    "higher limits, or try again later."
)
F9_OPENCODE_CONSOLE = "Error from provider (Console): Rate limit exceeded. Please try again later."

NOW = datetime(2026, 12, 1, tzinfo=UTC)


def test_codex_usage_limit_is_quota_with_local_reset() -> None:
    failure = classify_text(
        F1_CODEX,
        now=datetime(2026, 11, 10, 21, 0, tzinfo=UTC),
        local_tz=timezone(timedelta(hours=-5)),
    )

    assert failure.kind == "quota"
    assert failure.resets_at == datetime(2026, 11, 11, 4, 43, tzinfo=UTC)
    assert "usage limit" in failure.evidence


def test_token_plan_exhaustion_is_quota_with_utc_reset() -> None:
    failure = classify_text(
        F2_OPENCODE_TOKEN_PLAN, now=datetime(2026, 12, 4, 17, 41, 52, tzinfo=UTC)
    )

    assert failure.kind == "quota"
    assert failure.resets_at == datetime(2026, 12, 9, 16, 0, tzinfo=UTC)


def test_retry_after_ms_uses_event_timestamp() -> None:
    text = F2_OPENCODE_TOKEN_PLAN.replace(" The quota will reset at 12-09 16:00:00 UTC.", "")

    failure = classify_text(text, now=datetime(2026, 12, 4, 17, 41, 52, tzinfo=UTC))

    assert failure.kind == "quota"
    assert failure.resets_at == datetime(2026, 12, 9, 16, 0, 0, 281000, tzinfo=UTC)


def test_opencode_go_rate_limit_is_rate() -> None:
    failure = classify_text(F3_OPENCODE_GO, now=NOW)

    assert failure.kind == "rate"
    assert failure.resets_at == NOW + timedelta(seconds=48)


def test_zai_rate_limit_is_rate() -> None:
    failure = classify_text(F4_ZAI, now=NOW)

    assert failure.kind == "rate"
    assert failure.resets_at is None


def test_zcode_usage_limit_is_quota_in_utc_plus_8() -> None:
    failure = classify_text(F5_ZCODE, now=datetime(2026, 10, 6, 0, 0, tzinfo=UTC))

    assert failure.kind == "quota"
    assert failure.resets_at == datetime(2026, 10, 6, 2, 4, 26, tzinfo=UTC)
    assert "[id]" in failure.evidence
    assert "0f3c2a9b" not in failure.evidence


def test_minimax_usage_limit_beats_credit_words() -> None:
    failure = classify_text(F6_MINIMAX, now=NOW)

    assert failure.kind == "quota"
    assert failure.resets_at is None

    precedence = classify_text("usage limit reached. insufficient balance", now=NOW)
    assert precedence.kind == "quota"


def test_dsh_concurrency_is_rate() -> None:
    failure = classify_text(F7_DSH, now=NOW)

    assert failure.kind == "rate"


def test_per_minute_guard_turns_quota_into_rate() -> None:
    failure = classify_text("quota exceeded for requests per minute", now=NOW)

    assert failure.kind == "rate"


def test_credit() -> None:
    failure = classify_text("Your credit balance is too low to access the API", now=NOW)

    assert failure.kind == "credit"


def test_auth() -> None:
    failure = classify_text("Error: 401 Unauthorized: invalid api key", now=NOW)

    assert failure.kind == "auth"


def test_restricted_beats_everything() -> None:
    failure = classify_text("Your account has been suspended. usage limit", now=NOW)

    assert failure.kind == "restricted"


def test_other() -> None:
    failure = classify_text("segmentation fault", now=NOW)

    assert failure.kind == "other"
    assert failure.evidence == "segmentation fault"


def test_reset_in_past_or_too_far_is_dropped() -> None:
    beyond = classify_text("usage limit, try again in 900 hours", now=NOW)
    past = classify_text("resets at 2020-01-01T00:00:00Z usage limit", now=NOW)

    assert beyond.resets_at is None
    assert past.resets_at is None


def test_month_day_rolls_year() -> None:
    failure = classify_text(
        "quota exhausted. will reset at 01-02 00:00:00 UTC",
        now=datetime(2026, 12, 30, tzinfo=UTC),
    )

    assert failure.resets_at == datetime(2027, 1, 2, tzinfo=UTC)


def test_evidence_is_redacted_and_capped() -> None:
    failure = classify_text(
        "usage limit reached Authorization: Bearer sk-" + "a" * 40 + " " + "x" * 400,
        now=NOW,
    )

    assert "sk-aaaa" not in failure.evidence
    assert len(failure.evidence) <= 200


def test_failure_text_reads_tails_and_last_error_event(tmp_path: Path) -> None:
    (tmp_path / "stderr.log").write_text(
        "\n".join(f"line {number}" for number in range(100)) + "\n", encoding="utf-8"
    )
    (tmp_path / "harness-output.jsonl").write_text(
        "\n".join(['{"type":"turn.started"}', F1_CODEX, '{"type":"turn.completed"}']) + "\n",
        encoding="utf-8",
    )
    (tmp_path / "stdout.log").write_text("done\n", encoding="utf-8")

    text = failure_text(tmp_path)

    assert "line 99" in text
    assert "line 10\n" not in text
    assert "usage limit" in text
    assert text.endswith("done")


def test_failure_text_reads_claude_json_array(tmp_path: Path) -> None:
    (tmp_path / "stdout.log").write_text(
        '[{"type":"system"},{"type":"result","is_error":true,"error":"rate limit"}]',
        encoding="utf-8",
    )

    assert "rate limit" in failure_text(tmp_path)


def test_classify_run_missing_files_is_other(tmp_path: Path) -> None:
    failure = classify_run(tmp_path, now=NOW)

    assert failure.kind == "other"
    assert failure.evidence == ""


def test_grok_free_limit_is_quota() -> None:
    failure = classify_text(F8_GROK, now=NOW)

    assert failure.kind == "quota"
    assert failure.resets_at is None


def test_opencode_console_rate_limit_is_rate() -> None:
    failure = classify_text(F9_OPENCODE_CONSOLE, now=NOW)

    assert failure.kind == "rate"
    assert failure.resets_at is None


def test_codex_session_start_hook_error_is_quota() -> None:
    failure = classify_text(
        "SessionStart Completed ERROR: You\u2019ve hit your usage limit. Visit "
        "https://chatgpt.com/codex/settings/usage to purchase more credits or try again at "
        "Oct 5th, 2026 3:52 AM.",
        now=datetime(2026, 10, 4, tzinfo=UTC),
        local_tz=UTC,
    )

    assert failure.kind == "quota"
    assert failure.resets_at == datetime(2026, 10, 5, 3, 52, tzinfo=UTC)


def test_module_is_stdlib_only() -> None:
    source_path = Path(__file__).resolve().parents[2] / "src" / "pitwall" / "agents" / "failure.py"
    tree = ast.parse(source_path.read_text(encoding="utf-8"))

    targets: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            targets.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                continue
            assert node.module is not None
            targets.append(node.module)

    assert targets
    for target in targets:
        assert target.split(".")[0] in sys.stdlib_module_names or target.startswith(
            "pitwall.security"
        ), target
