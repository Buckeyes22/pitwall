"""Failure classifier tests."""

from __future__ import annotations

import ast
import json
import sys
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest

from pitwall.agents.failure import TAIL_BYTES, classify_run, classify_text, failure_text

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
F8_ZAI_WEEKLY = '{"type":"error","timestamp":1796680855965,"sessionID":"ses_TEST","error":{"type":"provider.quota","message":"Weekly/Monthly Limit Exhausted. Your limit will reset at 2026-12-13 00:39:26","status":429,"response":{"body":"{\\"error\\":{\\"code\\":\\"1310\\",\\"message\\":\\"Weekly/Monthly Limit Exhausted. Your limit will reset at 2026-12-13 00:39:26\\"}}"}}}'
F9_CODEX_TURN_FAILED = '{"type":"turn.failed","error":{"message":"You\u2019ve hit your usage limit. Visit https://chatgpt.com/settings/usage to purchase more credits or try again at Dec 10th, 2026 2:27 AM."}}'
F10_GROK = (
    "Error: You\u2019ve reached your free Grok Build usage limit for now. Get SuperGrok for much "
    "higher limits, or try again later."
)
F11_OPENCODE_CONSOLE = "Error from provider (Console): Rate limit exceeded. Please try again later."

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


def test_zai_weekly_limit_is_quota_with_utc_plus_8_reset() -> None:
    failure = classify_text(F8_ZAI_WEEKLY, now=datetime(2026, 12, 7, 12, 0, tzinfo=UTC))

    assert failure.kind == "quota"
    assert failure.resets_at == datetime(2026, 12, 12, 16, 39, 26, tzinfo=UTC)


def test_zai_weekly_message_without_type_or_code_is_still_quota() -> None:
    text = "Weekly/Monthly Limit Exhausted. Your limit will reset at 2026-12-13 00:39:26 429"

    failure = classify_text(text, now=datetime(2026, 12, 7, 12, 0, tzinfo=UTC))

    assert failure.kind == "quota"
    assert failure.resets_at == datetime(2026, 12, 12, 16, 39, 26, tzinfo=UTC)


def test_zai_code_1310_alone_is_quota() -> None:
    failure = classify_text('{"code":"1310","message":"Something went wrong"}', now=NOW)

    assert failure.kind == "quota"


def test_provider_quota_type_alone_is_quota() -> None:
    failure = classify_text('{"type":"provider.quota","message":"nope"}', now=NOW)

    assert failure.kind == "quota"


def test_zai_rate_and_plain_429_stay_rate() -> None:
    zai = classify_text(F4_ZAI, now=NOW)
    plain = classify_text("429 Too Many Requests", now=NOW)

    assert zai.kind == "rate"
    assert plain.kind == "rate"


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


def test_codex_turn_failed_usage_limit_is_quota_with_local_reset() -> None:
    failure = classify_text(
        F9_CODEX_TURN_FAILED,
        now=datetime(2026, 12, 10, tzinfo=UTC),
        local_tz=timezone(timedelta(hours=-5)),
    )

    assert failure.kind == "quota"
    assert failure.resets_at == datetime(2026, 12, 10, 7, 27, tzinfo=UTC)


def test_grok_free_limit_is_quota() -> None:
    failure = classify_text(F10_GROK, now=NOW)

    assert failure.kind == "quota"
    assert failure.resets_at is None


def test_opencode_console_rate_limit_is_rate() -> None:
    failure = classify_text(F11_OPENCODE_CONSOLE, now=NOW)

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


def test_codex_reset_hour_handles_twelve_am_and_pm() -> None:
    now = datetime(2026, 11, 10, tzinfo=UTC)

    midnight = classify_text(
        "usage limit, try again at Nov 11th, 2026 12:30 AM.", now=now, local_tz=UTC
    )
    noon = classify_text(
        "usage limit, try again at Nov 11th, 2026 12:30 PM.", now=now, local_tz=UTC
    )
    evening = classify_text(
        "usage limit, try again at Nov 11th, 2026 11:00 PM.", now=now, local_tz=UTC
    )

    assert midnight.resets_at == datetime(2026, 11, 11, 0, 30, tzinfo=UTC)
    assert noon.resets_at == datetime(2026, 11, 11, 12, 30, tzinfo=UTC)
    assert evening.resets_at == datetime(2026, 11, 11, 23, 0, tzinfo=UTC)


def test_retry_after_zero_reset_equal_to_now_is_kept() -> None:
    now = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)

    failure = classify_text(
        '{"type":"retry","error":{"message":"rate limit"},"retryAfterMs":0}', now=now
    )

    assert failure.kind == "rate"
    assert failure.resets_at == now


def test_relative_resets_use_minutes_seconds_and_hours() -> None:
    now = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)

    minutes = classify_text("usage limit, try again in 5 minutes", now=now)
    seconds = classify_text("try again in 5 seconds", now=now)
    hours = classify_text("rate limit, retry after 2 hours", now=now)

    assert minutes.kind == "quota"
    assert minutes.resets_at == now + timedelta(minutes=5)
    assert seconds.kind == "other"
    assert seconds.resets_at == now + timedelta(seconds=5)
    assert hours.kind == "rate"
    assert hours.resets_at == now + timedelta(hours=2)


def test_failure_text_stdout_tail_is_the_last_twenty_lines(tmp_path: Path) -> None:
    (tmp_path / "stdout.log").write_text(
        "\n".join(f"out {number}" for number in range(30)) + "\n", encoding="utf-8"
    )

    lines = failure_text(tmp_path).split("\n")

    assert len(lines) == 20
    assert lines[0] == "out 10"
    assert lines[-1] == "out 29"
    assert "out 9" not in lines


def test_failure_text_joins_its_parts_with_newlines(tmp_path: Path) -> None:
    (tmp_path / "stderr.log").write_text("E1\n", encoding="utf-8")
    (tmp_path / "harness-output.jsonl").write_text('{"error":"boom"}\n', encoding="utf-8")
    (tmp_path / "stdout.log").write_text("S1\n", encoding="utf-8")

    assert failure_text(tmp_path).split("\n") == ["E1", '{"error": "boom"}', "S1"]


@pytest.mark.parametrize(
    ("event", "expected"),
    [
        ('{"type":"x","error":"boom"}', "boom"),
        ('{"type":"turn.failed","note":"boom"}', "boom"),
        ('{"type":"x","message":"Limit hit"}', "Limit hit"),
    ],
)
def test_error_event_detection_branches(tmp_path: Path, event: str, expected: str) -> None:
    noise = "\n".join(['{"type":"turn.started"}'] * 30)
    (tmp_path / "harness-output.jsonl").write_text(event + "\n" + noise + "\n", encoding="utf-8")
    (tmp_path / "stdout.log").write_text("\n".join(["ok"] * 30) + "\n", encoding="utf-8")

    assert expected in failure_text(tmp_path)


def test_non_error_event_is_not_reported(tmp_path: Path) -> None:
    (tmp_path / "harness-output.jsonl").write_text(
        '{"type":"turn.completed","message":"all fine"}\n', encoding="utf-8"
    )

    assert "all fine" not in failure_text(tmp_path)


def test_failure_text_last_error_event_wins(tmp_path: Path) -> None:
    noise = "\n".join(['{"type":"turn.started"}'] * 30)
    (tmp_path / "harness-output.jsonl").write_text(
        '{"error":"first"}\n{"error":"second"}\n' + noise + "\n", encoding="utf-8"
    )
    (tmp_path / "stdout.log").write_text("\n".join(["ok"] * 30) + "\n", encoding="utf-8")

    text = failure_text(tmp_path)

    assert "second" in text
    assert "first" not in text


def test_claude_json_array_last_error_wins(tmp_path: Path) -> None:
    objects = [
        '{"error":"first"}',
        '{"error":"second"}',
        *['{"type":"turn.started"}'] * 30,
    ]
    (tmp_path / "stdout.log").write_text("[\n" + ",\n".join(objects) + "\n]", encoding="utf-8")

    text = failure_text(tmp_path)

    assert "second" in text
    assert "first" not in text


def test_json_array_branch_requires_a_leading_bracket(tmp_path: Path) -> None:
    (tmp_path / "stdout.log").write_text(
        'noise [{"error":"hidden"}]\n' + "\n".join(["ok"] * 30) + "\n", encoding="utf-8"
    )

    assert "hidden" not in failure_text(tmp_path)


def test_iso_reset_handles_z_suffix_and_numeric_offset() -> None:
    now = datetime(2026, 11, 10, tzinfo=UTC)

    zulu = classify_text("usage limit, resets at 2026-11-12T10:00:00Z", now=now)
    offset = classify_text("usage limit, retry until 2026-11-12T10:00:00+02:00", now=now)

    assert zulu.resets_at == datetime(2026, 11, 12, 10, 0, tzinfo=UTC)
    assert offset.resets_at == datetime(2026, 11, 12, 8, 0, tzinfo=UTC)


def test_iso_reset_requires_a_nearby_preceding_word() -> None:
    now = datetime(2026, 11, 10, tzinfo=UTC)

    bare = classify_text("2026-11-12T10:00:00Z usage limit", now=now)
    far = classify_text("reset" + "x" * 60 + " 2026-11-12T10:00:00Z usage limit", now=now)

    assert bare.resets_at is None
    assert far.resets_at is None


def test_zoneless_reset_does_not_override_z_suffix() -> None:
    now = datetime(2026, 10, 6, tzinfo=UTC)

    zulu = classify_text("quota exhausted, reset at 2026-10-06 10:04:26Z", now=now)
    spaced = classify_text("quota exhausted, reset at 2026-10-06 10:04:26 Z", now=now)

    assert zulu.resets_at == datetime(2026, 10, 6, 10, 4, 26, tzinfo=UTC)
    assert zulu.resets_at != datetime(2026, 10, 6, 2, 4, 26, tzinfo=UTC)
    assert spaced.resets_at != datetime(2026, 10, 6, 2, 4, 26, tzinfo=UTC)


def test_invalid_utf8_stderr_does_not_raise(tmp_path: Path) -> None:
    (tmp_path / "stderr.log").write_bytes(b"\xff usage limit \xfe")

    failure = classify_run(tmp_path, now=NOW)

    assert failure.kind == "quota"


def test_local_timezone_shifts_codex_reset() -> None:
    text = "usage limit, try again at Nov 11th, 2026 3:00 AM."
    now = datetime(2026, 11, 10, tzinfo=UTC)

    utc = classify_text(text, now=now, local_tz=UTC)
    plus_five = classify_text(text, now=now, local_tz=timezone(timedelta(hours=5)))
    host = classify_text(text, now=now, local_tz=None)

    assert utc.resets_at == datetime(2026, 11, 11, 3, 0, tzinfo=UTC)
    assert plus_five.resets_at == datetime(2026, 11, 10, 22, 0, tzinfo=UTC)
    assert utc.resets_at - plus_five.resets_at == timedelta(hours=5)
    assert isinstance(host.resets_at, datetime)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("HTTP 402 error", "credit"),
        ("request was throttled", "rate"),
        ("your 1-month quota is gone", "quota"),
        ("Login required", "auth"),
        ("You are out of credits", "credit"),
        ("access has been restricted", "restricted"),
        ("your account has been banned", "restricted"),
        ("this violates our usage policy", "restricted"),
        ("status 401", "auth"),
        ("unauthorized", "auth"),
        ("invalid_api_key", "auth"),
        ("authentication failed", "auth"),
        ("you are not logged in", "auth"),
        ("please sign in", "auth"),
        ("token has expired", "auth"),
        ("usage limit", "quota"),
        ("hit your limit", "quota"),
        ("quota has been exhausted", "quota"),
        ("insufficient_quota", "quota"),
        ("limit reached for 24 hours", "quota"),
        ("your 1-month quota", "quota"),
        ("insufficient balance", "credit"),
        ("credit balance is too low", "credit"),
        ("payment required", "credit"),
        ("rate limit", "rate"),
        ("too many requests", "rate"),
        ("status 429", "rate"),
    ],
)
def test_every_class_pattern_classifies(text: str, expected: str) -> None:
    failure = classify_text(text, now=NOW)

    assert failure.kind == expected


def test_evidence_scrubs_request_and_opaque_ids() -> None:
    request_id = classify_text("usage limit [0f3c2a9b8d] bad", now=NOW)
    opaque_id = classify_text("usage limit [ZxQpLmNoPqRsTuVwXyZ12] bad", now=NOW)

    assert "[id]" in request_id.evidence
    assert "0f3c2a9b8d" not in request_id.evidence
    assert "[id]" in opaque_id.evidence
    assert "ZxQpLm" not in opaque_id.evidence


def test_limit_exhausted_phrase_is_quota_in_any_case() -> None:
    lower = classify_text("Daily limit exhausted for this key", now=NOW)
    upper = classify_text("DAILY LIMIT EXHAUSTED", now=NOW)

    assert lower.kind == "quota"
    assert upper.kind == "quota"


def test_weekly_monthly_limit_phrase_with_spaced_slash_is_quota() -> None:
    slash = classify_text("Weekly/Monthly limit reached", now=NOW)
    spaced = classify_text("monthly / weekly limit hit", now=NOW)

    assert slash.kind == "quota"
    assert spaced.kind == "quota"


def test_provider_quota_requires_a_literal_dot() -> None:
    lower = classify_text('{"type":"provider.quota"}', now=NOW)
    upper = classify_text("PROVIDER.QUOTA", now=NOW)
    no_dot = classify_text("providerXquota", now=NOW)

    assert lower.kind == "quota"
    assert upper.kind == "quota"
    assert no_dot.kind == "other"


# ---- capped tail regressions ----------------------------------------------

QUOTA_EVENT = json.dumps(
    {
        "type": "error",
        "timestamp": 1797309687000,
        "error": {
            "type": "provider.quota",
            "message": (
                "Usage limit reached for 5 hour. Your limit will reset at 2026-12-15 12:41:27"
            ),
            "status": 429,
        },
    },
    separators=(",", ":"),
)
QUOTA_RESET = datetime(2026, 12, 15, 4, 41, 27, tzinfo=UTC)
FILLER_LENGTH = 64


def _event_line(kind: str, index: int, *, length: int) -> str:
    """An ordinary opencode event line of exactly *length* bytes including its newline."""
    body = json.dumps({"type": kind, "text": f"{index:05d}"}, separators=(",", ":"))
    return body + " " * (length - len(body) - 1) + "\n"


def _capped_stream(
    quota_line: str, *, trailing_newline: bool = True, aligned: bool = False
) -> bytes:
    """A harness stream larger than the tail cap that ends with the quota event.

    The cap boundary lands mid-line unless *aligned*, which puts it on a line
    boundary instead.
    """
    quota_bytes = quota_line.encode() + (b"\n" if trailing_newline else b"")
    tuner_length = (-len(quota_bytes)) % FILLER_LENGTH + FILLER_LENGTH
    if not aligned:
        tuner_length += 1
    tuner = _event_line("text", 999, length=tuner_length)
    filler: list[str] = []
    index = 0
    while True:
        kind = ("step_start", "text", "step_finish")[index % 3]
        filler.append(_event_line(kind, index, length=FILLER_LENGTH))
        index += 1
        body = "".join(filler) + tuner + quota_line + ("\n" if trailing_newline else "")
        data = body.encode()
        if len(data) <= TAIL_BYTES:
            continue
        start = len(data) - TAIL_BYTES
        if (data[start - 1 : start] == b"\n") == aligned:
            return data


def test_capped_tail_keeps_the_terminal_provider_quota_event(tmp_path: Path) -> None:
    data = _capped_stream(QUOTA_EVENT)
    start = len(data) - TAIL_BYTES
    assert len(data) > TAIL_BYTES
    assert data[start - 1 : start] != b"\n"
    (tmp_path / "harness-output.jsonl").write_bytes(data)

    failure = classify_run(tmp_path, now=NOW)

    assert failure.kind == "quota"
    assert failure.resets_at == QUOTA_RESET
    assert failure.source == "harness-output.event"
    assert failure.cooldown_eligible


def test_capped_tail_without_a_trailing_newline_keeps_the_quota_event(tmp_path: Path) -> None:
    data = _capped_stream(QUOTA_EVENT, trailing_newline=False)
    start = len(data) - TAIL_BYTES
    assert data[start - 1 : start] != b"\n"
    (tmp_path / "harness-output.jsonl").write_bytes(data)

    failure = classify_run(tmp_path, now=NOW)

    assert failure.kind == "quota"
    assert failure.resets_at == QUOTA_RESET
    assert failure.source == "harness-output.event"


def test_capped_tail_starting_on_a_line_boundary_still_classifies_quota(tmp_path: Path) -> None:
    data = _capped_stream(QUOTA_EVENT, aligned=True)
    start = len(data) - TAIL_BYTES
    assert data[start - 1 : start] == b"\n"
    (tmp_path / "harness-output.jsonl").write_bytes(data)

    failure = classify_run(tmp_path, now=NOW)

    assert failure.kind == "quota"
    assert failure.resets_at == QUOTA_RESET
    assert failure.source == "harness-output.event"


def test_uncapped_stream_with_a_non_event_first_line_is_not_classified(tmp_path: Path) -> None:
    (tmp_path / "harness-output.jsonl").write_text(
        '{"role":"user","content":"Rate limit exceeded"}\n' + QUOTA_EVENT + "\n",
        encoding="utf-8",
    )

    failure = classify_run(tmp_path, now=NOW)

    assert failure.kind == "other"
    assert failure.source == "hint"
    assert failure.resets_at is None
