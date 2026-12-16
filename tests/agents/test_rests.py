"""Rest store tests: kind-specific rest lengths, the backoff ladder, and subjects."""

from __future__ import annotations

import json
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import pytest

from pitwall.agents.failure import Failure
from pitwall.agents.profiles import EndpointReference
from pitwall.agents.rests import (
    _UNSAFE,
    REST_EXIT,
    Rest,
    account_subjects,
    active_rest,
    clear,
    endpoint_name,
    prune,
    read_rest,
    record_failure,
    record_success,
    rest_path,
    sanitize,
    subject_for,
)
from pitwall.agents.usage.accounts import Account

NOW = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)
KEYS = {
    "schemaVersion",
    "subject",
    "kind",
    "until",
    "untilSource",
    "rung",
    "failures",
    "dispatchId",
    "harness",
    "route",
    "evidence",
    "setAt",
}
HOME = Path("/x/home")


@pytest.fixture
def env(tmp_path: Path) -> dict[str, str]:
    return {"XDG_STATE_HOME": str(tmp_path)}


def record(
    env: dict[str, str],
    subject: str,
    failure: Failure,
    *,
    now: datetime,
    quota_default: datetime | None = None,
) -> Rest | None:
    return record_failure(
        env,
        subject,
        failure,
        now=now,
        dispatch_id="d-1",
        harness="codex",
        route=None,
        quota_default=quota_default,
    )


def write_rest(env: dict[str, str], rest: Rest) -> None:
    path = rest_path(env, rest.subject)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(rest.to_dict()), encoding="utf-8")


def make_rest(subject: str, *, kind: str, until: datetime, rung: int) -> Rest:
    return Rest(
        subject=subject,
        kind=kind,
        until=until,
        until_source="ladder",
        rung=rung,
        failures=rung + 1,
        dispatch_id="d-0",
        harness="codex",
        route=None,
        evidence="e",
        set_at=until - timedelta(minutes=10),
    )


def test_exit_code() -> None:
    assert REST_EXIT == 69


@pytest.mark.parametrize("delay", [timedelta(0), timedelta(minutes=1)])
def test_success_clears_active_rest_set_no_later_than_start(
    env: dict[str, str], delay: timedelta
) -> None:
    subject = "codex-1"
    rest = record(env, subject, Failure("quota", NOW + timedelta(hours=1), "e"), now=NOW)
    started_at = NOW + delay
    assert rest is not None and rest.set_at <= started_at < rest.until

    record_success(env, subject, started_at=started_at)

    assert not rest_path(env, subject).exists()


def test_success_preserves_rest_set_after_start_until_a_later_success(env: dict[str, str]) -> None:
    subject = "codex-1"
    started_at = NOW - timedelta(minutes=1)
    rest = record(env, subject, Failure("quota", NOW + timedelta(hours=1), "e"), now=NOW)
    assert rest is not None and rest.set_at > started_at

    record_success(env, subject, started_at=started_at)
    assert read_rest(env, subject) == rest

    record_success(env, subject, started_at=NOW + timedelta(minutes=1))
    assert not rest_path(env, subject).exists()


def test_quota_with_reported_time_rests_until_it(env: dict[str, str]) -> None:
    rest = record(env, "codex-1", Failure("quota", NOW + timedelta(hours=2), "e"), now=NOW)
    assert rest is not None
    assert rest.until == NOW + timedelta(hours=2)
    assert rest.until_source == "reported"
    path = rest_path(env, "codex-1")
    assert path.is_file()
    document = json.loads(path.read_text(encoding="utf-8"))
    assert set(document) == KEYS
    assert document["rung"] == 0
    assert document["failures"] == 1
    assert document["dispatchId"] == "d-1"
    assert document["harness"] == "codex"
    assert document["route"] is None
    assert document["evidence"] == "e"


def test_quota_without_time_uses_default_or_caller_default(env: dict[str, str]) -> None:
    rest = record(env, "codex-1", Failure("quota", None, "e"), now=NOW)
    assert rest is not None
    assert rest.until == NOW + timedelta(minutes=15)
    assert rest.until_source == "default"

    rest = record(
        env,
        "codex-1",
        Failure("quota", None, "e"),
        now=NOW,
        quota_default=NOW + timedelta(days=3),
    )
    assert rest is not None
    assert rest.until == NOW + timedelta(days=3)
    assert rest.until_source == "default"


def test_rate_ladder_climbs_after_rest_ends_and_holds_while_resting(env: dict[str, str]) -> None:
    failure = Failure("rate", None, "e")
    rest = record(env, "h", failure, now=NOW)
    assert rest is not None
    assert (rest.rung, rest.until) == (0, NOW + timedelta(minutes=1))

    rest = record(env, "h", failure, now=NOW + timedelta(seconds=30))
    assert rest is not None
    assert (rest.rung, rest.until) == (0, NOW + timedelta(minutes=1))

    rest = record(env, "h", failure, now=NOW + timedelta(minutes=2))
    assert rest is not None
    assert (rest.rung, rest.until) == (1, NOW + timedelta(minutes=4))

    rest = record(env, "h", failure, now=NOW + timedelta(minutes=5))
    assert rest is not None
    assert (rest.rung, rest.until) == (2, NOW + timedelta(minutes=10))


def test_rate_ladder_forgets_after_30_minutes(env: dict[str, str]) -> None:
    write_rest(env, make_rest("h", kind="rate", until=NOW, rung=2))
    rest = record(env, "h", Failure("rate", None, "e"), now=NOW + timedelta(minutes=31))
    assert rest is not None
    assert rest.rung == 0
    assert rest.until == NOW + timedelta(minutes=32)


def test_rate_reported_time_is_capped(env: dict[str, str]) -> None:
    rest = record(env, "h", Failure("rate", NOW + timedelta(hours=2), "e"), now=NOW)
    assert rest is not None
    assert rest.until == NOW + timedelta(minutes=30)
    assert rest.until_source == "reported"


def test_credit_ladder_caps_at_seven_days(env: dict[str, str]) -> None:
    moment = NOW
    rungs: list[int] = []
    rest: Rest | None = None
    for _ in range(8):
        rest = record(env, "h", Failure("credit", None, "e"), now=moment)
        assert rest is not None
        rungs.append(rest.rung)
        moment = rest.until + timedelta(seconds=1)
    assert rungs == [0, 1, 2, 3, 4, 5, 5, 5]
    assert rest is not None
    assert rest.until == rest.set_at + timedelta(days=7)


def test_auth_and_other_write_nothing(env: dict[str, str]) -> None:
    assert record(env, "h", Failure("auth", None, "e"), now=NOW) is None
    assert record(env, "h", Failure("other", None, "e"), now=NOW) is None
    assert not rest_path(env, "h").exists()


def test_kind_change_restarts_rung(env: dict[str, str]) -> None:
    moment = NOW
    rest: Rest | None = None
    for _ in range(3):
        rest = record(env, "h", Failure("credit", None, "e"), now=moment)
        assert rest is not None
        moment = rest.until + timedelta(seconds=1)
    assert rest is not None
    assert rest.rung == 2

    rest = record(env, "h", Failure("quota", None, "e"), now=moment)
    assert rest is not None
    assert (rest.rung, rest.failures) == (0, 1)


def test_success_clear_removes_file_and_resets_ladder(env: dict[str, str]) -> None:
    rest = record(env, "h", Failure("rate", None, "e"), now=NOW)
    assert rest is not None
    clear(env, "h")
    assert not rest_path(env, "h").exists()
    rest = record(env, "h", Failure("rate", None, "e"), now=NOW + timedelta(seconds=10))
    assert rest is not None
    assert rest.rung == 0


def test_active_rest_ignores_ended_and_corrupt(env: dict[str, str]) -> None:
    rest = record(env, "h", Failure("rate", None, "e"), now=NOW)
    assert rest is not None
    assert active_rest(env, "h", now=NOW) is not None
    assert active_rest(env, "h", now=NOW + timedelta(minutes=2)) is None
    assert read_rest(env, "h") is not None

    rest_path(env, "h").write_text("{", encoding="utf-8")
    assert read_rest(env, "h") is None
    assert active_rest(env, "h", now=NOW) is None


def test_prune_removes_rests_ended_35_days_ago(env: dict[str, str]) -> None:
    write_rest(env, make_rest("old", kind="quota", until=NOW - timedelta(days=36), rung=0))
    write_rest(env, make_rest("recent", kind="quota", until=NOW - timedelta(days=1), rung=0))
    assert prune(env, now=NOW) == 1
    assert not rest_path(env, "old").exists()
    assert rest_path(env, "recent").exists()


@pytest.mark.parametrize(
    ("harness", "model", "endpoint", "extra_env", "expected"),
    [
        (
            "codex",
            None,
            None,
            {"CODEX_HOME": "/x/codex"},
            "codex-" + sha256(b"/x/codex").hexdigest()[:12],
        ),
        ("opencode", "zai-coding-plan/glm-5", None, {}, "glm"),
        ("opencode", "minimax-coding-plan/MiniMax-M3", None, {}, "minimax"),
        ("opencode", "opencode-go/kimi-k3", None, {}, "opencode-go"),
        ("opencode", "alibaba-token-plan/qwen4", None, {}, "opencode-alibaba-token-plan"),
        ("agy", None, None, {}, "gemini"),
        ("zcode", None, None, {}, "harness-zcode"),
        ("qwen", None, "Local GPU", {}, "endpoint-local-gpu"),
    ],
)
def test_subject_for_table(
    harness: str,
    model: str | None,
    endpoint: str | None,
    extra_env: dict[str, str],
    expected: str,
) -> None:
    env = {"XDG_STATE_HOME": "/tmp/state", **extra_env}
    assert (
        subject_for(harness=harness, model=model, endpoint=endpoint, env=env, home=HOME) == expected
    )


@pytest.mark.parametrize(
    ("account", "harness", "model", "endpoint", "extra_env"),
    [
        (
            Account("claude", "", login_dir=Path("/x/claude")),
            "claude",
            None,
            None,
            {"CLAUDE_CONFIG_DIR": "/x/claude"},
        ),
        (
            Account("codex", "", login_dir=Path("/x/codex")),
            "codex",
            None,
            None,
            {"CODEX_HOME": "/x/codex"},
        ),
        (Account("glm", ""), "opencode", "zai-coding-plan/glm-5", None, {}),
        (Account("minimax", ""), "opencode", "minimax-coding-plan/MiniMax-M3", None, {}),
        (Account("opencode-go", ""), "opencode", "opencode-go/kimi-k3", None, {}),
        (Account("kimi", ""), "kimi", None, None, {}),
        (Account("grok", ""), "grok", None, None, {}),
        (Account("muse", ""), "muse", None, None, {}),
        (Account("gemini", ""), "agy", None, None, {}),
        (
            Account("model-studio", "", endpoints=(("ms1", {}),)),
            "opencode",
            "qwen3.8-flash",
            "ms1",
            {},
        ),
    ],
)
def test_account_subjects_match_dispatch_subjects(
    account: Account,
    harness: str,
    model: str | None,
    endpoint: str | None,
    extra_env: dict[str, str],
) -> None:
    env = {"XDG_STATE_HOME": "/tmp/state", **extra_env}
    expected = subject_for(harness=harness, model=model, endpoint=endpoint, env=env, home=HOME)
    assert expected in account_subjects(account, env, HOME)


def test_endpoint_name() -> None:
    endpoint = {"kind": "model-studio", "plan": "token-plan-personal", "renewsOn": "2026-09-12"}
    route = SimpleNamespace(entry={"endpoint": EndpointReference("ms1", endpoint)}, name="r")
    assert endpoint_name(route) == "ms1"
    assert endpoint_name(SimpleNamespace(entry={"model": "m"}, name="r")) is None
    assert endpoint_name(SimpleNamespace(entry=None, name="r")) is None


def test_module_imports_no_heavy_packages() -> None:
    code = (
        "import sys, pitwall.agents.rests; "
        "bad={'fastapi','uvicorn','asyncpg','redis','arq','textual','runpod','mcp',"
        "'prometheus_client'}; print(sorted(bad & set(sys.modules)))"
    )
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    )
    assert result.stdout.strip() == "[]"


def test_credit_ladder_walks_each_rung_length(env: dict[str, str]) -> None:
    moment = NOW
    lengths: list[timedelta] = []
    for _ in range(7):
        rest = record(env, "h", Failure("credit", None, "e"), now=moment)
        assert rest is not None
        lengths.append(rest.until - moment)
        moment = rest.until + timedelta(seconds=1)
    assert lengths == [
        timedelta(minutes=30),
        timedelta(hours=2),
        timedelta(hours=8),
        timedelta(hours=24),
        timedelta(days=3),
        timedelta(days=7),
        timedelta(days=7),
    ]


def test_rate_ladder_walks_each_rung_length(env: dict[str, str]) -> None:
    moment = NOW
    lengths: list[timedelta] = []
    for _ in range(6):
        rest = record(env, "h", Failure("rate", None, "e"), now=moment)
        assert rest is not None
        lengths.append(rest.until - moment)
        moment = rest.until + timedelta(seconds=1)
    assert lengths == [
        timedelta(minutes=1),
        timedelta(minutes=2),
        timedelta(minutes=5),
        timedelta(minutes=15),
        timedelta(minutes=30),
        timedelta(minutes=30),
    ]


def test_restricted_and_quota_defaults_differ(env: dict[str, str]) -> None:
    restricted = record(env, "r", Failure("restricted", None, "e"), now=NOW)
    assert restricted is not None
    assert restricted.until == NOW + timedelta(hours=2)
    assert restricted.until_source == "default"

    quota = record(env, "q", Failure("quota", None, "e"), now=NOW)
    assert quota is not None
    assert quota.until == NOW + timedelta(minutes=15)
    assert quota.until_source == "default"


def test_active_rest_until_equal_to_now_is_ended(env: dict[str, str]) -> None:
    write_rest(env, make_rest("h", kind="quota", until=NOW, rung=0))
    assert active_rest(env, "h", now=NOW) is None
    assert active_rest(env, "h", now=NOW - timedelta(seconds=1)) is not None


def test_new_failure_never_shortens_a_rest(env: dict[str, str]) -> None:
    first = record(env, "h", Failure("quota", NOW + timedelta(hours=10), "e"), now=NOW)
    assert first is not None
    assert first.until == NOW + timedelta(hours=10)

    shorter = record(
        env,
        "h",
        Failure("quota", NOW + timedelta(hours=1), "e"),
        now=NOW + timedelta(minutes=1),
    )
    assert shorter is not None
    assert shorter.until == NOW + timedelta(hours=10)
    assert shorter.until_source == "reported"

    longer = record(
        env,
        "h",
        Failure("quota", NOW + timedelta(hours=20), "e"),
        now=NOW + timedelta(minutes=2),
    )
    assert longer is not None
    assert longer.until == NOW + timedelta(hours=20)
    assert longer.until_source == "reported"


def test_failures_count_same_kind_and_reset_on_kind_change(env: dict[str, str]) -> None:
    moment = NOW
    rest: Rest | None = None
    for _ in range(3):
        rest = record(env, "h", Failure("credit", None, "e"), now=moment)
        assert rest is not None
        moment = rest.until + timedelta(seconds=1)
    assert rest is not None
    assert rest.failures == 3

    rest = record(env, "h", Failure("quota", None, "e"), now=moment)
    assert rest is not None
    assert (rest.rung, rest.failures) == (0, 1)


def test_record_failure_prunes_old_rests(env: dict[str, str]) -> None:
    old = record(
        env,
        "old",
        Failure("quota", NOW - timedelta(days=40), "e"),
        now=NOW - timedelta(days=41),
    )
    assert old is not None
    assert rest_path(env, "old").exists()

    record(env, "new", Failure("quota", None, "e"), now=NOW)
    assert not rest_path(env, "old").exists()
    assert rest_path(env, "new").exists()


def test_auth_prunes_without_writing(env: dict[str, str]) -> None:
    old = record(
        env,
        "old",
        Failure("quota", NOW - timedelta(days=40), "e"),
        now=NOW - timedelta(days=41),
    )
    assert old is not None
    assert rest_path(env, "old").exists()

    assert record(env, "other", Failure("auth", None, "e"), now=NOW) is None
    assert not rest_path(env, "old").exists()
    assert not rest_path(env, "other").exists()


def test_opencode_without_model_is_the_harness_subject() -> None:
    env = {"XDG_STATE_HOME": "/tmp/state"}
    assert (
        subject_for(harness="opencode", model=None, endpoint=None, env=env, home=HOME)
        == "harness-opencode"
    )
    assert (
        subject_for(harness="opencode", model="gpt-5", endpoint=None, env=env, home=HOME)
        == "harness-opencode"
    )


def test_sanitize_keeps_allowed_characters() -> None:
    assert sanitize("a-B_c.d") == "a-b_c.d"
    assert sanitize("a b/c") == "a-b-c"
    # sanitize rewrites every unsafe character to "-", so a hyphen that is itself
    # safe looks the same in the output; check the pattern keeps it.
    assert _UNSAFE.sub("", "a-b") == "a-b"


@pytest.mark.parametrize("rung", [True, 1.5])
def test_a_non_integer_rung_reads_as_no_rest(env: dict[str, str], rung: bool | float) -> None:
    document = make_rest("h", kind="quota", until=NOW + timedelta(hours=1), rung=0).to_dict()
    document["rung"] = rung
    path = rest_path(env, "h")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document), encoding="utf-8")
    assert read_rest(env, "h") is None
