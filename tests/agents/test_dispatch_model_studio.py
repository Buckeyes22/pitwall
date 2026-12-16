"""dispatch_route gates Token Plan automation, key pairing, rests, and concurrency."""

from __future__ import annotations

import io
import tempfile
import unittest
from contextlib import redirect_stderr
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from pitwall.agents import dispatch, endpoints, profiles, profiles_resolve, rests
from pitwall.agents.failure import Failure
from pitwall.providers.model_studio import catalog as model_studio
from tests.agents.shim_test_support import ShimSandbox
from tests.agents.test_failure import F2_OPENCODE_TOKEN_PLAN

ROOT = Path(__file__).resolve().parents[2]

FIXED_NOW = datetime(2026, 12, 4, 17, 41, 52, tzinfo=UTC)

# F2 without the "reset at" sentence and without retryAfterMs: the harness reported
# exhaustion but no time, so the rest falls back to the Token Plan cycle end.
F2_WITHOUT_RESET = (
    '{"type":"retry","timestamp":1796406112281,"error":{"type":"provider.rate-limit",'
    '"message":"Your token-plan 1-month quota has been exhausted.","status":429}}'
)

ENDPOINT = model_studio.validate_endpoint(
    {
        "kind": "model-studio",
        "plan": "token-plan-personal",
        "tier": "pro",
        "apiKeyEnv": "MODEL_STUDIO_API_KEY",
        "renewsOn": "2026-09-12",
    },
    "e",
)

# A Token Plan endpoint with no renewal date: the quota rest has no cycle end to lean on.
ENDPOINT_WITHOUT_RENEWS_ON = model_studio.validate_endpoint(
    {key: value for key, value in ENDPOINT.items() if key != "renewsOn"}, "e"
)

PAY_AS_YOU_GO_ENDPOINT = model_studio.validate_endpoint(
    {
        "kind": "model-studio",
        "plan": "pay-as-you-go",
        "region": "ap-southeast-1",
        "apiKeyEnv": "MODEL_STUDIO_API_KEY",
    },
    "e",
)

# Not a Model Studio endpoint at all, but it names a Token Plan so a missing kind gate
# would wrongly hand it the Token Plan cycle-end rest.
OTHER_KIND_ENDPOINT = {"kind": "openai-compatible", "plan": "token-plan-personal"}


def resolved(endpoint: dict[str, object]) -> SimpleNamespace:
    entry = {"model": "qwen3.8-flash", "endpoint": profiles.EndpointReference("ms", endpoint)}
    return SimpleNamespace(
        harness="opencode",
        name="flash",
        model="qwen3.8-flash",
        endpoint_host="token-plan",
        notices=(),
        env_updates={},
        argv=("p.md",),
        entry=entry,
    )


def rest_route(endpoint: dict[str, object]) -> profiles_resolve.ResolvedProfile:
    entry = {"model": "qwen3.8-flash", "endpoint": profiles.EndpointReference("ms", endpoint)}
    return profiles_resolve.ResolvedProfile(
        spec="flash",
        name="flash",
        harness="opencode",
        model="qwen3.8-flash",
        model_arg="qwen3.8-flash",
        argv=("qwen3.8-flash", "p.md"),
        env_updates={},
        env_keys=(),
        endpoint_host="token-plan",
        native_to=(),
        sync_status="not-required",
        notices=(),
        entry=entry,
    )


def clock(fixed: datetime) -> type[datetime]:
    """A datetime subclass whose ``now`` is fixed, so a run's rests are deterministic."""

    class Frozen(datetime):
        @classmethod
        def now(cls, tz: object = None) -> datetime:  # type: ignore[override]  # reason: a fixed clock only needs now()
            return fixed if tz is not None else fixed.replace(tzinfo=None)

    return Frozen


def run_legacy(
    sandbox: ShimSandbox,
    env: dict[str, str],
    endpoint: dict[str, object],
    *,
    now: datetime | None = None,
) -> tuple[int, str]:
    """Run one real opencode dispatch in-process, with the fake harness on PATH."""
    argv = ["qwen3.8-flash", str(sandbox.prompt())]
    stderr = io.StringIO()
    with redirect_stderr(stderr):
        if now is None:
            code = dispatch.dispatch_legacy(
                "opencode", argv, environ=env, route=rest_route(endpoint)
            )
        else:
            with mock.patch.object(dispatch, "datetime", clock(now)):
                code = dispatch.dispatch_legacy(
                    "opencode", argv, environ=env, route=rest_route(endpoint)
                )
    return code, stderr.getvalue()


def run_route(
    sandbox: ShimSandbox,
    env: dict[str, str],
    route: profiles_resolve.ResolvedProfile | None,
    *,
    now: datetime,
) -> tuple[int, str]:
    """Run one real opencode dispatch with an explicit route (or none), fixed clock."""
    argv = ["qwen3.8-flash", str(sandbox.prompt())]
    stderr = io.StringIO()
    with redirect_stderr(stderr), mock.patch.object(dispatch, "datetime", clock(now)):
        code = dispatch.dispatch_legacy("opencode", argv, environ=env, route=route)
    return code, stderr.getvalue()


class DispatchGateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def dispatch(
        self, endpoint: dict[str, object], key: str = "sk-sp-x", **extra_env: str
    ) -> tuple[int, str, mock.Mock]:
        env = {
            "HOME": self.tmp.name,
            "PITWALL_AGENTS_STATE_HOME": self.tmp.name,
            "MODEL_STUDIO_API_KEY": key,
            **extra_env,
        }
        stderr = io.StringIO()
        with (
            mock.patch.object(profiles_resolve, "load_registry", return_value={}),
            mock.patch.object(profiles_resolve, "load_profiles", return_value={"models": {}}),
            mock.patch.object(profiles_resolve, "resolve_profile", return_value=resolved(endpoint)),
            mock.patch.object(profiles_resolve, "dispatch_legacy", return_value=0) as legacy,
            redirect_stderr(stderr),
        ):
            code = profiles_resolve.dispatch_profile(["flash", "p.md"], environ=env)
        return code, stderr.getvalue(), legacy

    def test_token_plan_without_acceptance_is_refused(self) -> None:
        code, err, legacy = self.dispatch(ENDPOINT)
        self.assertEqual(profiles_resolve.EX_CONFIG, code)
        self.assertIn("automation_not_accepted", err)
        self.assertIn(model_studio.AUTOMATION_ENV, err)
        legacy.assert_not_called()

    def test_wrong_key_is_refused_without_echoing_it(self) -> None:
        code, err, legacy = self.dispatch(
            {**ENDPOINT, "tokenPlanAutomation": "accept"}, key="sk-secretvalue"
        )
        self.assertEqual(profiles_resolve.EX_CONFIG, code)
        self.assertIn("key_plan_mismatch", err)
        self.assertNotIn("secretvalue", err)
        legacy.assert_not_called()

    def test_accepted_dispatch_runs_inside_a_slot_with_a_dispatch_id(self) -> None:
        code, _err, legacy = self.dispatch({**ENDPOINT, "tokenPlanAutomation": "accept"})
        self.assertEqual(0, code)
        self.assertIn("PITWALL_AGENTS_DISPATCH_ID", legacy.call_args.kwargs["environ"])

    def test_busy_endpoint_is_refused_with_tempfail(self) -> None:
        accepted = {**ENDPOINT, "tokenPlanAutomation": "accept", "concurrency": 1}
        env = {"PITWALL_AGENTS_STATE_HOME": self.tmp.name}
        with endpoints.acquire_slot(env, "ms", 1, wait_seconds=0):
            code, err, legacy = self.dispatch(accepted, PITWALL_AGENTS_TIMEOUT_SECS="0.2")
        self.assertEqual(endpoints.EX_TEMPFAIL, code)
        self.assertIn("endpoint_busy", err)
        legacy.assert_not_called()

    def test_locked_endpoint_still_dispatches_with_a_note(self) -> None:
        sandbox = ShimSandbox()
        try:
            env = sandbox.environment(FAKE_STDOUT="harness ran\n", FAKE_EXIT="0")
            sandbox.install_harness("opencode")
            now = datetime.now(UTC)
            rests.record_failure(
                env,
                rests.sanitize("endpoint-ms"),
                Failure("quota", now + timedelta(days=1), "Credits exhausted"),
                now=now,
                dispatch_id="d",
                harness="opencode",
                route="flash",
            )

            code, err = run_legacy(sandbox, env, ENDPOINT)
        finally:
            sandbox.cleanup()
        self.assertEqual(0, code)
        self.assertNotEqual(rests.REST_EXIT, code)
        self.assertIn("reported running out (quota)", err)
        self.assertIn("Dispatching anyway because this model was requested.", err)
        self.assertIsNone(rests.read_rest(env, rests.sanitize("endpoint-ms")))

    def test_routes_without_an_entry_attribute_still_dispatch(self) -> None:
        plain = SimpleNamespace(
            harness="codex",
            name="c",
            model="m",
            endpoint_host=None,
            notices=(),
            env_updates={},
            argv=("p.md",),
        )
        with (
            mock.patch.object(profiles_resolve, "load_registry", return_value={}),
            mock.patch.object(profiles_resolve, "load_profiles", return_value={"models": {}}),
            mock.patch.object(profiles_resolve, "resolve_profile", return_value=plain),
            mock.patch.object(profiles_resolve, "dispatch_legacy", return_value=0),
            redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(
                0, profiles_resolve.dispatch_profile(["c", "p.md"], environ={"HOME": self.tmp.name})
            )


def test_token_plan_exhaustion_rests_until_cycle_end() -> None:
    sandbox = ShimSandbox()
    try:
        env = sandbox.environment(FAKE_STDOUT=F2_WITHOUT_RESET, FAKE_EXIT="1")
        sandbox.install_harness("opencode")

        code, _err = run_legacy(sandbox, env, ENDPOINT, now=FIXED_NOW)

        assert code == 1
        rest = rests.read_rest(env, rests.sanitize("endpoint-ms"))
        assert rest is not None
        assert rest.until == model_studio.credits_window("2026-09-12", FIXED_NOW)[1]
        assert rest.until_source == "default"

        code, err = run_legacy(sandbox, env, ENDPOINT, now=FIXED_NOW)
        assert code == 1, err
        assert code != rests.REST_EXIT
        assert "reported running out (quota)" in err
        assert "Dispatching anyway because this model was requested." in err
        assert rests.read_rest(env, rests.sanitize("endpoint-ms")) is not None
    finally:
        sandbox.cleanup()


def test_real_token_plan_message_is_detected() -> None:
    sandbox = ShimSandbox()
    try:
        env = sandbox.environment(FAKE_STDOUT=F2_OPENCODE_TOKEN_PLAN, FAKE_EXIT="1")
        sandbox.install_harness("opencode")

        code, _err = run_legacy(sandbox, env, ENDPOINT, now=FIXED_NOW)

        assert code == 1
        rest = rests.read_rest(env, rests.sanitize("endpoint-ms"))
        assert rest is not None
        assert rest.until == datetime(2026, 12, 9, 16, 0, tzinfo=UTC)
        assert rest.until_source == "reported"
    finally:
        sandbox.cleanup()


def test_token_plan_without_renewal_rests_one_day() -> None:
    sandbox = ShimSandbox()
    try:
        env = sandbox.environment(FAKE_STDOUT=F2_WITHOUT_RESET, FAKE_EXIT="1")
        sandbox.install_harness("opencode")

        code, _err = run_legacy(sandbox, env, ENDPOINT_WITHOUT_RENEWS_ON, now=FIXED_NOW)

        assert code == 1
        rest = rests.read_rest(env, rests.sanitize("endpoint-ms"))
        assert rest is not None
        assert rest.until == FIXED_NOW + timedelta(days=1)
        assert rest.until_source == "default"
    finally:
        sandbox.cleanup()


def test_pay_as_you_go_quota_rest_uses_the_generic_default() -> None:
    sandbox = ShimSandbox()
    try:
        env = sandbox.environment(FAKE_STDOUT=F2_WITHOUT_RESET, FAKE_EXIT="1")
        sandbox.install_harness("opencode")

        code, _err = run_legacy(sandbox, env, PAY_AS_YOU_GO_ENDPOINT, now=FIXED_NOW)

        assert code == 1
        rest = rests.read_rest(env, rests.sanitize("endpoint-ms"))
        assert rest is not None
        assert rest.until == FIXED_NOW + rests.QUOTA_DEFAULT
        assert rest.until_source == "default"
    finally:
        sandbox.cleanup()


def test_non_model_studio_endpoint_quota_rest_uses_the_generic_default() -> None:
    sandbox = ShimSandbox()
    try:
        env = sandbox.environment(FAKE_STDOUT=F2_WITHOUT_RESET, FAKE_EXIT="1")
        sandbox.install_harness("opencode")

        code, _err = run_route(sandbox, env, rest_route(OTHER_KIND_ENDPOINT), now=FIXED_NOW)

        assert code == 1
        rest = rests.read_rest(env, rests.sanitize("endpoint-ms"))
        assert rest is not None
        assert rest.until == FIXED_NOW + rests.QUOTA_DEFAULT
        assert rest.until_source == "default"
    finally:
        sandbox.cleanup()


def test_route_without_an_endpoint_quota_rest_uses_the_generic_default() -> None:
    sandbox = ShimSandbox()
    try:
        env = sandbox.environment(FAKE_STDOUT=F2_WITHOUT_RESET, FAKE_EXIT="1")
        sandbox.install_harness("opencode")

        code, _err = run_route(sandbox, env, None, now=FIXED_NOW)

        assert code == 1
        rest = rests.read_rest(env, rests.sanitize("harness-opencode"))
        assert rest is not None
        assert rest.until == FIXED_NOW + rests.QUOTA_DEFAULT
        assert rest.until_source == "default"
    finally:
        sandbox.cleanup()


if __name__ == "__main__":
    unittest.main()
