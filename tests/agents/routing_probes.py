"""Offline observations only. Run as tests.agents.routing_probes [trusted comparison CLI]."""

import json
import subprocess as sp
import sys
import time
from pathlib import Path

from tests.agents.shim_test_support import ShimSandbox
from tests.agents.test_route_groups import F1_CODEX, GROUP, routes

root = Path(__file__).resolve().parents[2]
registry = json.loads(
    (root / "src/pitwall/agents/resources/config/harness-registry.json").read_text()
)
configs = {"main": Path(sys.executable).with_name("pitwall")}
if __name__ == "__main__" and len(sys.argv) == 2:
    configs["comparison"] = Path(sys.argv[1]).resolve(strict=True)


def run(argv, env, base):
    t = time.perf_counter()
    assert env["PATH"] == str(
        base.parent / "bin" if base.name in ("repo", "repository") else base / "bin"
    )
    r = sp.run(argv, cwd=base, env=env, stdin=sp.DEVNULL, capture_output=True, timeout=30)  # noqa: S603  # reason: isolated fixture commands
    return r, round((time.perf_counter() - t) * 1000, 1)


def record(s):
    return [json.loads(f.read_text()) for f in s.root.rglob("result.json") if f.is_file()]


def prep(s, exe):
    (s.bin / "pitwall").unlink()
    (s.bin / "pitwall").symlink_to(exe)
    env = s.environment(ROUTE_A_KEY="inert-a", ROUTE_B_KEY="inert-b")
    env.pop("PYTHONPYCACHEPREFIX")
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    fake = s.bin / "fake"
    fake.write_text("""#!/bin/sh
printf '%s\\n' "$*" >> "$HOME/launches"
if [ "$TOUCH" = yes ]; then printf 'changed' > first-edit; fi
if [ -e first-edit ]; then printf 'observed edit\\n'; fi
printf '%s' "$OUT"
exit "${RC:-0}"
""")
    fake.chmod(0o700)
    for key, spec in registry["harnesses"].items():
        env[spec["binaryOverrideEnv"]] = str(fake)
        (s.bin / key).symlink_to(fake)
    return env, fake, str(s.prompt("Return the word PASS."))


def show(case, data):
    print(json.dumps({"case": case, **data}, sort_keys=True), flush=True)


def one(ver, exe, kind, out="", h="qwen", flags=(), rc="0"):
    s = ShimSandbox()
    try:
        env, fake, p = prep(s, exe)
        env.update(OUT=out, RC=rc)
        if h in ("kimi", "dsh"):
            env["PITWALL_AGENTS_UNRESTRICTED"] = "1"
        args = ([h, "provider/model", p] if h == "opencode" else [h, p]) + list(flags)
        r, ms = run([exe, "agents", "_shim", *args], env, s.root)
        docs = record(s)
        ledger = (
            [json.loads(line) for line in s.ledger.read_text().splitlines()]
            if s.ledger.exists()
            else []
        )
        last = ledger[-1] if ledger else {}
        show(
            kind,
            {
                "build": ver,
                "harness": h,
                "exit": r.returncode,
                "out": r.stdout.decode()[:110],
                "err": r.stderr.decode()[:100],
                "status": [d.get("status") for d in docs],
                "events": len(ledger),
                "model": last.get("model"),
                "outcome": last.get("outcome"),
                "ms": ms,
                "launched": (s.home / "launches").is_file(),
            },
        )
    finally:
        s.cleanup()


def group(mode, change):
    s = ShimSandbox()
    try:
        env, fake, p = prep(s, configs["main"])
        s.write_routes(
            routes(a_env={"OUT": F1_CODEX, "RC": "1", "TOUCH": change}, b_env={"OUT": "PASS"})
        )
        r, ms = run(
            [
                s.bin / "pitwall",
                "agents",
                "_shim",
                "route",
                GROUP,
                p,
                "--routing-task-mode=" + mode,
            ],
            env,
            s.root,
        )
        show(
            "group",
            {
                "mode": mode,
                "change": change,
                "exit": r.returncode,
                "output": r.stdout.decode()[:380],
                "err": r.stderr.decode()[:250],
                "attempts": [
                    (
                        x["group"]["member"],
                        x["status"],
                        (x.get("failure") or {}).get("failoverSafe"),
                    )
                    for x in record(s)
                ],
                "ms": ms,
            },
        )
    finally:
        s.cleanup()


if __name__ == "__main__":
    for ver, exe in configs.items():
        for h in registry["harnesses"]:
            one(ver, exe, "blank", h=h)
        one(ver, exe, "malformed", '{"type":"error","message":"No answer"}')
        one(
            ver,
            exe,
            "mismatch",
            '[{"type":"result","result":"PASS","model":"different"}]',
            flags=("--model", "requested"),
        )
        one(ver, exe, "explicit-error", '[{"type":"result","result":"failure","is_error":true}]')
        one(ver, exe, "nonzero", "failure", rc="3")
        one(
            ver,
            exe,
            "astra",
            h="codex",
            flags=("--model", "gpt-6.3-astra", "-c", "model_reasoning_effort=persistent"),
        )

    for mode, change in [("read", "yes"), ("write", "yes"), ("read", "no")]:
        group(mode, change)

    for ver, exe in configs.items():
        for check in ["none", "fail", "pass"]:
            s = ShimSandbox()
            try:
                env, _, p = prep(s, exe)
                env["OUT"] = ""
                repo = s.root / "repo"
                repo.mkdir()
                for c in [
                    ["init", "-q"],
                    [
                        "-c",
                        "user.name=Test",
                        "-c",
                        "user.email=test@example.invalid",
                        "commit",
                        "--allow-empty",
                        "-qm",
                        "empty",
                    ],
                ]:
                    sp.run(["/usr/bin/git", *c], cwd=repo, env=env, check=True)  # noqa: S603  # reason: static fixture setup

                def task():
                    return {
                        "mode": "read",
                        "route": {"provider": "qwen", "model": "fake"},
                        "prompt": {"text": "Produce an answer."},
                    }

                first = task()
                if check != "none":
                    first["verify"] = [["/bin/false" if check == "fail" else "/bin/true"]]
                body = {
                    "schemaVersion": 1,
                    "name": "audit",
                    "tasks": {
                        "first": first,
                        "second": {
                            **task(),
                            "dependsOn": ["first"],
                            "contextFrom": [
                                {"task": "first", "artifact": "stdout", "maxBytes": 800}
                            ],
                        },
                    },
                }
                path = s.root / "w.json"
                path.write_text(json.dumps(body))
                r, ms = run([exe, "agents", "workflow", "run", path, "--host", "codex"], env, repo)
                calls = s.home / "launches"
                show(
                    "workflow",
                    {
                        "build": ver,
                        "check": check,
                        "exit": r.returncode,
                        "ms": ms,
                        "runs": len(record(s)),
                        "err": r.stderr.decode()[:160],
                        "out": r.stdout.decode()[:230],
                        "handoff": calls.exists() and "dependency context" in calls.read_text(),
                    },
                )
            finally:
                s.cleanup()
        s = ShimSandbox()
        try:
            env, _, p = prep(s, exe)
            env.update(
                OUT='[{"type":"result","result":"PASS"}]',
                SHIM_RESULT="1",
                PITWALL_AGENTS_LEDGER=str(s.root / "blocked" / "x"),
            )
            (s.root / "blocked").write_text("fixture")
            r, ms = run([exe, "agents", "_shim", "qwen", p], env, s.root)
            show(
                "ledger-unwritable",
                {
                    "build": ver,
                    "exit": r.returncode,
                    "receipt": b"SHIM-RESULT" in r.stdout,
                    "err": r.stderr.decode()[:120],
                    "ledger": Path(env["PITWALL_AGENTS_LEDGER"]).is_file(),
                },
            )
        finally:
            s.cleanup()

    for line in (
        'Test failed: expected the string "Rate limit exceeded" in README.',
        'Test failed: expected the string "PASS" in README.',
        "Rate limit exceeded. Please try again later.",
    ):
        s = ShimSandbox()
        try:
            env, _, p = prep(s, configs["main"])
            s.write_routes(routes(a_env={"OUT": line, "RC": "1"}, b_env={"OUT": "PASS"}))
            for i in (1, 2):
                r, ms = run(
                    [
                        s.bin / "pitwall",
                        "agents",
                        "_shim",
                        "route",
                        GROUP,
                        p,
                        "--routing-task-mode=read",
                    ],
                    env,
                    s.root,
                )
                show(
                    "quota-control",
                    {
                        "message": line,
                        "round": i,
                        "exit": r.returncode,
                        "output": r.stdout.decode(),
                        "stderr": r.stderr.decode(),
                        "count": len(record(s)),
                    },
                )
        finally:
            s.cleanup()

    for ver, exe in configs.items():
        for group_present in [True, False]:
            s = ShimSandbox()
            try:
                env, _, p = prep(s, exe)
                env["OUT"] = '[{"type":"result","result":"PASS"}]'
                config = routes()
                if not group_present:
                    config.pop("groups")
                s.write_routes(config)
                r, ms = run([exe, "agents", "_shim", "route", "a", p], env, s.root)
                show(
                    "route-compat",
                    {
                        "build": ver,
                        "group_present": group_present,
                        "exit": r.returncode,
                        "err": r.stderr.decode()[:280],
                        "runs": len(record(s)),
                    },
                )
            finally:
                s.cleanup()
