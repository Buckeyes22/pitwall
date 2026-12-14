"""Unit tests for pure statistics, gating, pairing, and Markdown rendering in bench_routing_latency."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Any

import pytest

_SCRIPT_PATH = (
    Path(__file__).resolve().parents[2] / "scripts" / "release" / "bench_routing_latency.py"
)


def _load_bench_module() -> Any:
    spec = importlib.util.spec_from_file_location("bench_routing_latency", _SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["bench_routing_latency"] = module
    spec.loader.exec_module(module)
    return module


bench = _load_bench_module()


def test_median_odd_even_single_all_equal_and_empty() -> None:
    assert bench.median([]) is None
    assert bench.median([42.0]) == 42.0
    assert bench.median([30.0, 10.0, 20.0]) == 20.0
    assert bench.median([40.0, 10.0, 30.0, 20.0]) == 25.0
    assert bench.median([7.5, 7.5, 7.5, 7.5]) == 7.5


def test_p95_nearest_rank_odd_even_single_and_all_equal() -> None:
    assert bench.p95([]) is None
    assert bench.p95([42.0]) == 42.0
    assert bench.p95([5.0, 5.0, 5.0, 5.0, 5.0]) == 5.0
    # 19 items -> ceil(0.95 * 19) = 19 (1-based) -> index 18 (max element)
    odd_list = [float(i) for i in range(19, 0, -1)]
    assert bench.p95(odd_list) == 19.0
    # 20 items -> ceil(0.95 * 20) = 19 (1-based) -> index 18 -> 19.0
    even_20 = [float(i) for i in range(20, 0, -1)]
    assert bench.p95(even_20) == 19.0
    # 21 items -> ceil(0.95 * 21) = 20 (1-based) -> index 19 -> 20.0
    odd_21 = [float(i) for i in range(1, 22)]
    assert bench.p95(odd_21) == 20.0
    # 40 items -> ceil(0.95 * 40) = 38 (1-based) -> index 37 -> 38.0
    even_40 = [float(i) for i in range(1, 41)]
    assert bench.p95(even_40) == 38.0


def test_outliers_flagged_not_removed() -> None:
    values = [10.0, 11.0, 10.0, 500.0, 12.0, 10.0, 11.0, 10.0]
    original = list(values)
    flagged = bench.outliers(values)
    assert flagged == [3]
    assert values == original
    assert bench.outliers([5.0, 5.0, 5.0, 5.0]) == []
    assert bench.outliers([42.0]) == []


def test_summarize_counts_failures_separately_and_excludes_from_percentiles() -> None:
    samples = [
        {"status": "completed", "exitCode": 0, "externalMs": 10.0},
        {"status": "timeout", "exitCode": None, "externalMs": 60000.0},
        {"status": "completed", "exitCode": 0, "externalMs": 11.0},
        {"status": "noncompletion", "exitCode": 1, "externalMs": 5.0},
        {"status": "completed", "exitCode": 0, "externalMs": 10.0},
        {"status": "completed", "exitCode": 0, "externalMs": 12.0},
        {"status": "completed", "exitCode": 0, "externalMs": 10.0},
        {"status": "completed", "exitCode": 0, "externalMs": 11.0},
        {"status": "completed", "exitCode": 0, "externalMs": 900.0},
    ]
    summary = bench.summarize(samples)
    assert summary["n"] == 9
    assert summary["completed"] == 7
    assert summary["timeouts"] == 1
    assert summary["noncompletion"] == 1
    assert summary["min"] == 10.0
    assert summary["max"] == 900.0
    assert summary["median"] == 11.0
    # 7 completed values: ceil(0.95 * 7) = 7 -> 900.0 (not 60000.0 from timeout)
    assert summary["p95"] == 900.0
    # Outlier index points to original sample index 8, and value stays in min/max/p95
    assert summary["outliers"] == [8]


def test_summarize_all_failed_returns_none_percentiles() -> None:
    samples = [
        {"status": "timeout", "exitCode": None, "externalMs": 60000.0},
        {"status": "noncompletion", "exitCode": 2, "externalMs": 20.0},
    ]
    summary = bench.summarize(samples)
    assert summary == {
        "n": 2,
        "completed": 0,
        "timeouts": 1,
        "noncompletion": 1,
        "median": None,
        "p95": None,
        "min": None,
        "max": None,
        "outliers": [],
    }


@pytest.mark.parametrize(
    ("median_ratio", "p95_ratio", "controlled", "expected"),
    [
        (1.09, 1.14, True, "pass"),
        (1.10, 1.15, True, "pass"),
        (1.11, 1.14, True, "regression"),
        (1.09, 1.16, True, "regression"),
        (1.11, 1.16, False, "diagnostic-only"),
        (1.09, 1.14, False, "diagnostic-only"),
        (None, None, True, "diagnostic-only"),
    ],
)
def test_gate_verdicts(
    median_ratio: float | None,
    p95_ratio: float | None,
    controlled: bool,
    expected: str,
) -> None:
    assert bench.gate(median_ratio, p95_ratio, controlled=controlled) == expected


def test_pair_order_alternates() -> None:
    assert bench.pair_order(0) == ("baseline", "candidate")
    assert bench.pair_order(1) == ("candidate", "baseline")
    assert bench.pair_order(2) == ("baseline", "candidate")
    assert bench.pair_order(3) == ("candidate", "baseline")
    with pytest.raises(ValueError):
        bench.pair_order(-1)


def test_evaluate_control_threshold() -> None:
    ok, reason = bench.evaluate_control([1.0, 0.8, 0.7], [2.0, 1.5, 1.0], 8)
    assert ok is True
    assert reason is None

    ok_bad_before, reason_before = bench.evaluate_control([2.1, 1.0, 1.0], [1.0, 1.0, 1.0], 8)
    assert ok_bad_before is False
    assert reason_before is not None and "25%" in reason_before

    ok_bad_after, reason_after = bench.evaluate_control([1.0, 1.0, 1.0], [2.1, 1.0, 1.0], 8)
    assert ok_bad_after is False
    assert reason_after is not None and "25%" in reason_after


def test_summarize_condition_computes_ratios_paired_diff_and_candidate_timing() -> None:
    pairs = [
        {
            "pairIndex": 0,
            "order": ["baseline", "candidate"],
            "baseline": {"status": "completed", "exitCode": 0, "externalMs": 100.0},
            "candidate": {
                "status": "completed",
                "exitCode": 0,
                "externalMs": 105.0,
                "timing": {
                    "runId": "r1",
                    "endToEndMs": 55.0,
                    "cliStartup": 40.0,
                    "uncapturedMs": 10.0,
                },
            },
        },
        {
            "pairIndex": 1,
            "order": ["candidate", "baseline"],
            "baseline": {"status": "completed", "exitCode": 0, "externalMs": 100.0},
            "candidate": {
                "status": "completed",
                "exitCode": 0,
                "externalMs": 103.0,
                "timing": {
                    "runId": "r2",
                    "endToEndMs": 53.0,
                    "cliStartup": 40.0,
                    "uncapturedMs": 10.0,
                },
            },
        },
    ]
    summary = bench.summarize_condition(pairs, controlled=True)
    assert summary["medianRatio"] == pytest.approx(1.04)
    assert summary["p95Ratio"] == pytest.approx(1.05)
    assert summary["pairedDiffMedian"] == pytest.approx(4.0)
    assert summary["gate"] == "pass"
    assert summary["candidateTiming"] == {
        "n": 2,
        "endToEndMedianMs": 54.0,
        "endToEndP95Ms": 55.0,
        "cliStartupMedianMs": 40.0,
        "uncapturedMedianMs": 10.0,
        "uncapturedP95Ms": 10.0,
    }


def test_render_markdown_contains_every_path_and_not_applicable_reason() -> None:
    report = {
        "schemaVersion": 1,
        "generatedAt": "2026-12-13T18:00:00Z",
        "config": {
            "pairs": 2,
            "paths": ["direct", "group", "workflow"],
            "conditions": ["warm", "cold"],
            "timeoutSeconds": 60.0,
        },
        "environment": {
            "hostname": "bench-host",
            "platform": "Linux-6.8.0-x86_64",
            "kernel": "6.8.0",
            "cpuModel": "Test CPU",
            "logicalCpus": 16,
            "totalMemoryBytes": 32 * 1024**3,
            "loadAvgBefore": [0.5, 0.4, 0.3],
            "loadAvgAfter": [0.6, 0.5, 0.4],
            "controlled": True,
            "controlReason": None,
            "pythonVersion": "3.14.10",
            "uvVersion": "uv 0.12.2",
            "baseline": {
                "wheel": "/tmp/pitwall-0.3.0a2-base.whl",
                "sha256": "a" * 64,
                "version": "0.3.0a2",
                "buildRevision": "16931f0f",
            },
            "candidate": {
                "wheel": "/tmp/pitwall-0.3.0a2-cand.whl",
                "sha256": "b" * 64,
                "version": "0.3.0a2",
                "buildRevision": "deadbeef",
            },
        },
        "paths": [
            {
                "path": "direct",
                "applicable": True,
                "reason": None,
                "conditions": {
                    "warm": {
                        "baseline": {
                            "n": 2,
                            "completed": 2,
                            "timeouts": 0,
                            "noncompletion": 0,
                            "median": 100.0,
                            "p95": 105.0,
                            "min": 95.0,
                            "max": 105.0,
                            "outliers": [],
                        },
                        "candidate": {
                            "n": 2,
                            "completed": 2,
                            "timeouts": 0,
                            "noncompletion": 0,
                            "median": 102.0,
                            "p95": 106.0,
                            "min": 98.0,
                            "max": 106.0,
                            "outliers": [],
                        },
                        "medianRatio": 1.02,
                        "p95Ratio": 1.0095,
                        "pairedDiffMedian": 2.0,
                        "gate": "pass",
                    },
                    "cold": {
                        "baseline": {
                            "n": 2,
                            "completed": 2,
                            "timeouts": 0,
                            "noncompletion": 0,
                            "median": 150.0,
                            "p95": 155.0,
                            "min": 145.0,
                            "max": 155.0,
                            "outliers": [],
                        },
                        "candidate": {
                            "n": 2,
                            "completed": 2,
                            "timeouts": 0,
                            "noncompletion": 0,
                            "median": 152.0,
                            "p95": 158.0,
                            "min": 146.0,
                            "max": 158.0,
                            "outliers": [],
                        },
                        "medianRatio": 1.0133,
                        "p95Ratio": 1.0193,
                        "pairedDiffMedian": 2.0,
                        "gate": "pass",
                    },
                },
            },
            {
                "path": "group",
                "applicable": False,
                "reason": "baseline exited 64: unknown route group",
            },
            {
                "path": "workflow",
                "applicable": True,
                "reason": None,
                "conditions": {
                    "warm": {
                        "baseline": {
                            "n": 2,
                            "completed": 2,
                            "timeouts": 0,
                            "noncompletion": 0,
                            "median": 200.0,
                            "p95": 210.0,
                            "min": 190.0,
                            "max": 210.0,
                            "outliers": [],
                        },
                        "candidate": {
                            "n": 2,
                            "completed": 2,
                            "timeouts": 0,
                            "noncompletion": 0,
                            "median": 205.0,
                            "p95": 212.0,
                            "min": 198.0,
                            "max": 212.0,
                            "outliers": [],
                        },
                        "medianRatio": 1.025,
                        "p95Ratio": 1.0095,
                        "pairedDiffMedian": 5.0,
                        "gate": "pass",
                    },
                    "cold": {
                        "baseline": {
                            "n": 2,
                            "completed": 2,
                            "timeouts": 0,
                            "noncompletion": 0,
                            "median": 250.0,
                            "p95": 260.0,
                            "min": 240.0,
                            "max": 260.0,
                            "outliers": [],
                        },
                        "candidate": {
                            "n": 2,
                            "completed": 2,
                            "timeouts": 0,
                            "noncompletion": 0,
                            "median": 255.0,
                            "p95": 262.0,
                            "min": 248.0,
                            "max": 262.0,
                            "outliers": [],
                        },
                        "medianRatio": 1.02,
                        "p95Ratio": 1.0076,
                        "pairedDiffMedian": 5.0,
                        "gate": "pass",
                    },
                },
            },
        ],
    }
    rendered = bench.render_markdown(report)
    assert "## Condition: warm" in rendered
    assert "## Condition: cold" in rendered
    assert "| direct |" in rendered
    assert "| group |" in rendered
    assert "| workflow |" in rendered
    assert "baseline exited 64: unknown route group" in rendered
    assert "not applicable" in rendered


def test_default_paths_include_managed_and_queue_in_order() -> None:
    assert bench.VALID_PATHS == ("direct", "group", "managed", "workflow", "queue")
    args = bench._build_parser().parse_args(
        ["--baseline", "base.whl", "--candidate", "cand.whl", "--out", "out"]
    )
    assert args.paths == "direct,group,managed,workflow,queue"
    assert bench._parse_csv(args.paths, bench.VALID_PATHS, "--paths") == [
        "direct",
        "group",
        "managed",
        "workflow",
        "queue",
    ]


@pytest.mark.parametrize(
    ("stdout", "expected"),
    [
        ("1 task(s); 0 failed; 0 parked; 0 held\n", True),
        ("1 task(s); 0 failed; 1 parked; 0 held\nrun 'pitwall agents queue decide'\n", False),
        ("1 task(s); 1 failed; 0 parked; 0 held\n", False),
        ("1 task(s); 0 failed; 0 parked; 1 held\n", False),
        ("2 task(s); 0 failed; 0 parked; 0 held\n", False),
        ("", False),
    ],
)
def test_queue_run_clean(stdout: str, expected: bool) -> None:
    assert bench._queue_run_clean(stdout) is expected


def _write_fake_mcp_cli(path: Path, mode: str) -> None:
    script = f"""#!{sys.executable}
import json
import sys
import time

mode = {mode!r}
for raw in sys.stdin:
    line = raw.strip()
    if not line:
        continue
    msg = json.loads(line)
    method = msg.get("method")
    req_id = msg.get("id")
    if method == "initialize":
        sys.stdout.write(json.dumps({{"jsonrpc": "2.0", "id": req_id, "result": {{"protocolVersion": "2025-06-18", "capabilities": {{}}, "serverInfo": {{"name": "fake", "version": "0"}}}}}}) + "\\n")
        sys.stdout.flush()
    elif method == "tools/call":
        name = msg["params"]["name"]
        if mode == "timeout":
            time.sleep(2.0)
            sys.exit(0)
        if mode == "error":
            sys.stdout.write(json.dumps({{"jsonrpc": "2.0", "id": req_id, "result": {{"content": [{{"type": "text", "text": "no channel"}}], "isError": True}}}}) + "\\n")
            sys.stdout.flush()
            continue
        if mode == "still_running" and name == "dispatch_and_wait":
            sys.stdout.write(json.dumps({{"jsonrpc": "2.0", "id": req_id, "result": {{"structuredContent": {{"event": "still_running", "dispatch_id": "00000000-0000-4000-8000-000000000001"}}, "isError": False}}}}) + "\\n")
            sys.stdout.flush()
            continue
        sys.stdout.write(json.dumps({{"jsonrpc": "2.0", "method": "notifications/progress", "params": {{"progressToken": 1, "progress": 1}}}}) + "\\n")
        sys.stdout.write(json.dumps({{"jsonrpc": "2.0", "id": req_id, "result": {{"structuredContent": {{"event": "terminal", "status": "succeeded"}}, "isError": False}}}}) + "\\n")
        sys.stdout.flush()
"""
    path.write_text(script, encoding="utf-8")
    path.chmod(0o755)


def test_call_managed_mcp_happy_still_running_error_and_timeout(tmp_path: Path) -> None:
    cli_ok = tmp_path / "pitwall-ok"
    _write_fake_mcp_cli(cli_ok, "ok")
    status, code, detail = bench._call_managed_mcp(
        cli_ok, tmp_path, {}, 5.0, label="candidate", capture_error=True
    )
    assert (status, code, detail) == ("completed", 0, None)

    cli_wait = tmp_path / "pitwall-wait"
    _write_fake_mcp_cli(cli_wait, "still_running")
    status, code, detail = bench._call_managed_mcp(
        cli_wait, tmp_path, {}, 5.0, label="candidate", capture_error=True
    )
    assert (status, code, detail) == ("completed", 0, None)

    cli_err = tmp_path / "pitwall-err"
    _write_fake_mcp_cli(cli_err, "error")
    status, code, detail = bench._call_managed_mcp(
        cli_err, tmp_path, {}, 5.0, label="baseline", capture_error=True
    )
    assert status == "noncompletion"
    assert detail is not None and "no channel" in detail

    cli_slow = tmp_path / "pitwall-slow"
    _write_fake_mcp_cli(cli_slow, "timeout")
    status, code, detail = bench._call_managed_mcp(
        cli_slow, tmp_path, {}, 0.2, label="baseline", capture_error=True
    )
    assert status == "timeout"
    assert code is None
    assert detail is not None and "timed out" in detail


def _fake_build_env(tmp_path: Path, cli_path: Path, *, label: str = "candidate") -> Any:
    root = tmp_path / label
    home = root / "home"
    venv = root / "venv"
    fake_bin = root / "bin"
    workdir = root / "workdir"
    repo = root / "repo"
    queue_repo = root / "queue_repo"
    pkg_dir = root / "pkg"
    runs_dir = home / ".local" / "state" / "pitwall" / "agents" / "runs"
    queues_dir = home / ".local" / "state" / "pitwall" / "agents" / "queues"
    for directory in (
        home,
        venv,
        fake_bin,
        workdir,
        repo,
        queue_repo,
        pkg_dir,
        runs_dir,
        queues_dir,
    ):
        directory.mkdir(parents=True, exist_ok=True)
    prompt_file = root / "prompt.md"
    prompt_file.write_text("bench prompt\n", encoding="utf-8")
    workflow_file = root / "workflow.json"
    workflow_file.write_text("{}", encoding="utf-8")
    queue_file = root / "queue_tasks.json"
    queue_file.write_text("[]", encoding="utf-8")
    return bench.BuildEnv(
        label=label,
        wheel=tmp_path / f"{label}.whl",
        sha256="a" * 64,
        root=root,
        home=home,
        venv=venv,
        fake_bin=fake_bin,
        workdir=workdir,
        repo=repo,
        queue_repo=queue_repo,
        prompt_file=prompt_file,
        workflow_file=workflow_file,
        queue_file=queue_file,
        pitwall_pkg_dir=pkg_dir,
        cli=cli_path,
        python=Path(sys.executable),
        env={"HOME": str(home), "PATH": ""},
        runs_dir=runs_dir,
        queues_dir=queues_dir,
        version="0.3.0a2",
        build_revision="deadbeef",
    )


def test_queue_probe_and_sample_reset_queue_and_read_timing(tmp_path: Path) -> None:
    cli = tmp_path / "pitwall-queue"
    cli.write_text(
        f"""#!{sys.executable}
import json
import os
import sys
from pathlib import Path

args = sys.argv[1:]
state_agents = Path(os.environ["HOME"]) / ".local" / "state" / "pitwall" / "agents"
qdir = state_agents / "queues" / "repo1"
qdir.mkdir(parents=True, exist_ok=True)
if args[:3] == ["agents", "queue", "add"]:
    assert not (qdir / "stale.marker").exists()
    print("T-001")
elif args[:3] == ["agents", "queue", "run"]:
    import uuid
    run_dir = state_agents / "runs" / f"run-q-{{uuid.uuid4().hex[:8]}}"
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "timing.json").write_text(json.dumps({{"endToEndMs": 12.5, "phasesMs": {{"cliStartup": 3.5}}}}))
    print("1 task(s); 0 failed; 0 parked; 0 held")
elif args[:3] == ["agents", "queue", "show"]:
    print(json.dumps({{"tasks": [{{"id": "T-001", "state": "succeeded"}}]}}))
""",
        encoding="utf-8",
    )
    cli.chmod(0o755)
    build = _fake_build_env(tmp_path, cli, label="candidate")
    stale_dir = build.queues_dir / "repo1"
    stale_dir.mkdir(parents=True, exist_ok=True)
    (stale_dir / "stale.marker").write_text("stale", encoding="utf-8")

    assert bench._run_probe(build, "queue", 5.0) is None
    (stale_dir / "stale.marker").write_text("stale-again", encoding="utf-8")
    sample = bench._run_sample(build, "queue", "warm", 5.0)
    assert sample["status"] == "completed"
    assert sample["exitCode"] == 0
    assert sample["timing"] is not None
    assert sample["timing"] is not None
    assert sample["timing"]["runId"].startswith("run-q-")
    assert sample["timing"]["endToEndMs"] == 12.5
    assert sample["timing"]["cliStartup"] == 3.5


_MAX_EXIT_LAG_MS = 25.0
# Phase-swept sleeps spanning a full 50 ms polling cycle in 10 ms increments
# (including the original 0.071 s and 0.123 s durations) so any 50 ms step
# quantization produces an exit-observation lag above _MAX_EXIT_LAG_MS
# regardless of process startup offset.
_WAIT_RESOLUTION_SLEEPS = (0.071, 0.081, 0.091, 0.101, 0.111, 0.123)
# Child uses the same time.perf_counter_ns clock as bench._await_child_exit
# (CLOCK_MONOTONIC on Linux / mach_absolute_time on macOS, shared with
# time.monotonic_ns on Python 3.13+) and os._exit(0) so interpreter teardown
# does not inflate the post-exit observation lag.
_EXIT_STAMP_CHILD = (
    "import os, sys, time; "
    "time.sleep(float(sys.argv[1])); "
    "os.write(1, f'{time.perf_counter_ns()}\\n'.encode()); "
    "os._exit(0)"
)


def _pidfd_supported() -> bool:
    import os

    pidfd_open = getattr(os, "pidfd_open", None)
    if pidfd_open is None:
        return False
    try:
        fd = pidfd_open(os.getpid())
    except OSError:
        return False
    os.close(fd)
    return True


def _elapsed_wait_ms(seconds: float) -> tuple[float, float]:
    """Run a child that stamps ``perf_counter_ns`` before exiting and wait via ``_await_child_exit``.

    Returns ``(elapsed_ms, exit_lag_ms)`` where ``elapsed_ms`` is the total
    observed wait duration from spawn and ``exit_lag_ms`` is
    ``(observed.end_ns - child_exit_ns) / 1e6``, isolating exit-wait resolution
    from process spawn and scheduling latency.
    """
    import os
    import signal
    import subprocess
    import time

    start_ns = time.perf_counter_ns()
    process = subprocess.Popen(
        [sys.executable, "-c", _EXIT_STAMP_CHILD, f"{seconds}"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        observed = bench._await_child_exit(process, 5.0)
        assert observed.timed_out is False
        assert observed.returncode == 0
        assert process.stdout is not None
        raw_stamp = process.stdout.read().decode("ascii").strip()
    finally:
        if process.stdout is not None and not process.stdout.closed:
            process.stdout.close()
        if process.poll() is None and process.pid is not None:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait()
    child_exit_ns = int(raw_stamp)
    elapsed_ms = float(observed.end_ns - start_ns) / 1_000_000.0
    exit_lag_ms = float(observed.end_ns - child_exit_ns) / 1_000_000.0
    return elapsed_ms, exit_lag_ms


def test_wait_helper_resolves_short_sleeps_without_50ms_steps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exit observation lag stays below 25 ms across a full 50 ms phase sweep."""
    pidfd_calls = 0
    real_pidfd_ready = bench._pidfd_ready

    def _counting_pidfd_ready(pidfd: int, timeout: float) -> bool:
        nonlocal pidfd_calls
        pidfd_calls += 1
        return bool(real_pidfd_ready(pidfd, timeout))

    use_pidfd = _pidfd_supported()
    if use_pidfd:
        monkeypatch.setattr(bench, "_pidfd_ready", _counting_pidfd_ready)

    for seconds in _WAIT_RESOLUTION_SLEEPS:
        elapsed_ms, exit_lag_ms = _elapsed_wait_ms(seconds)
        assert elapsed_ms >= seconds * 1000.0, (seconds, elapsed_ms)
        assert 0.0 <= exit_lag_ms < _MAX_EXIT_LAG_MS, (seconds, exit_lag_ms)

    if use_pidfd:
        assert pidfd_calls == len(_WAIT_RESOLUTION_SLEEPS)


def test_blocking_wait_fallback_resolves_short_sleep(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os

    def _no_pidfd(_pid: int, _flags: int = 0) -> int:
        raise OSError("pidfd unavailable")

    blocking_calls = 0
    real_blocking = bench._await_child_exit_blocking

    def _counting_blocking(process: Any, timeout: float) -> Any:
        nonlocal blocking_calls
        blocking_calls += 1
        return real_blocking(process, timeout)

    monkeypatch.setattr(os, "pidfd_open", _no_pidfd, raising=False)
    monkeypatch.setattr(bench, "_await_child_exit_blocking", _counting_blocking)

    sleeps = (0.071, 0.088, 0.105)
    for seconds in sleeps:
        elapsed_ms, exit_lag_ms = _elapsed_wait_ms(seconds)
        assert elapsed_ms >= seconds * 1000.0, (seconds, elapsed_ms)
        assert 0.0 <= exit_lag_ms < _MAX_EXIT_LAG_MS, (seconds, exit_lag_ms)
    assert blocking_calls == len(sleeps)


def test_polling_wait_exceeds_exit_lag_threshold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Prove the exit-lag check catches a regression to ``Popen.wait(timeout=...)`` polling."""
    import subprocess
    import time

    def _polling_wait(process: subprocess.Popen[bytes], timeout: float) -> Any:
        try:
            returncode = process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            bench._kill_process_group(process)
            returncode = process.wait()
            end_ns = time.perf_counter_ns()
            bench._mark_child_exit(end_ns)
            return bench._ChildExit(True, returncode, end_ns)
        end_ns = time.perf_counter_ns()
        bench._mark_child_exit(end_ns)
        return bench._ChildExit(False, returncode, end_ns)

    monkeypatch.setattr(bench, "_await_child_exit", _polling_wait)
    lags = [_elapsed_wait_ms(seconds)[1] for seconds in _WAIT_RESOLUTION_SLEEPS]
    assert max(lags) >= _MAX_EXIT_LAG_MS, lags


def test_await_child_exit_never_uses_timed_popen_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Deterministically verify neither wait path calls ``Popen.wait(timeout=...)``."""
    import os
    import signal
    import subprocess

    def _timeout_arg(args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
        return args[0] if args else kwargs.get("timeout")

    def _run_and_record_wait_calls() -> list[tuple[tuple[Any, ...], dict[str, Any]]]:
        process = subprocess.Popen(
            [sys.executable, "-c", "import os; os._exit(0)"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        recorded: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
        real_wait = process.wait

        def _spy_wait(*args: Any, **kwargs: Any) -> int:
            recorded.append((args, kwargs))
            return real_wait(*args, **kwargs)

        try:
            monkeypatch.setattr(process, "wait", _spy_wait)
            observed = bench._await_child_exit(process, 5.0)
        finally:
            if process.poll() is None and process.pid is not None:
                os.killpg(process.pid, signal.SIGKILL)
                real_wait()
        assert observed.timed_out is False
        assert observed.returncode == 0
        return recorded

    if _pidfd_supported():
        pidfd_wait_calls = _run_and_record_wait_calls()
        assert len(pidfd_wait_calls) == 1
        assert all(_timeout_arg(args, kwargs) is None for args, kwargs in pidfd_wait_calls), (
            pidfd_wait_calls
        )

    def _no_pidfd(_pid: int, _flags: int = 0) -> int:
        raise OSError("pidfd unavailable")

    monkeypatch.setattr(os, "pidfd_open", _no_pidfd, raising=False)
    blocking_wait_calls = _run_and_record_wait_calls()
    assert len(blocking_wait_calls) == 1
    assert all(_timeout_arg(args, kwargs) is None for args, kwargs in blocking_wait_calls), (
        blocking_wait_calls
    )


def test_invoke_path_timeout_kills_child(tmp_path: Path) -> None:
    import os

    pid_file = tmp_path / "child.pid"
    cli = tmp_path / "sleeper"
    cli.write_text(
        f"#!{sys.executable}\n"
        "import os\n"
        "import time\n"
        "from pathlib import Path\n"
        f"Path({str(pid_file)!r}).write_text(str(os.getpid()))\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )
    cli.chmod(0o755)
    build = _fake_build_env(tmp_path, cli, label="baseline")
    status, code, detail = bench._invoke_path(build, "direct", 1.0, capture_error=True)
    assert status == "timeout"
    assert code is None
    assert detail is not None and "timed out" in detail
    pid = int(pid_file.read_text(encoding="utf-8"))
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


def test_captured_pipes_do_not_stall_a_large_write(tmp_path: Path) -> None:
    import time

    cli = tmp_path / "writer"
    cli.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        "sys.stdout.write('x' * 200_000)\n"
        "sys.stdout.flush()\n"
        "sys.stderr.write('err-line\\n')\n"
        "sys.stderr.flush()\n",
        encoding="utf-8",
    )
    cli.chmod(0o755)
    build = _fake_build_env(tmp_path, cli, label="baseline")
    started = time.perf_counter()
    status, code, detail = bench._invoke_path(build, "direct", 5.0, capture_error=True)
    elapsed = time.perf_counter() - started
    assert (status, code, detail) == ("completed", 0, None)
    assert elapsed < 2.0


def test_cli_noncompletion_keeps_stderr_snippet(tmp_path: Path) -> None:
    cli = tmp_path / "fail"
    cli.write_text(
        f"#!{sys.executable}\nimport sys\nsys.stderr.write('boom-detail\\n')\nsys.exit(3)\n",
        encoding="utf-8",
    )
    cli.chmod(0o755)
    build = _fake_build_env(tmp_path, cli, label="candidate")
    status, code, detail = bench._invoke_path(build, "workflow", 5.0, capture_error=True)
    assert status == "noncompletion"
    assert code == 3
    assert detail is not None and "boom-detail" in detail
    assert "exited 3" in detail


def test_exit_timestamp_precedes_output_bookkeeping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cli = tmp_path / "instant"
    cli.write_text(f"#!{sys.executable}\nraise SystemExit(0)\n", encoding="utf-8")
    cli.chmod(0o755)
    build = _fake_build_env(tmp_path, cli, label="baseline")
    import time

    real_decode = bench._decode_output

    def slow_decode(data: bytes) -> str:
        time.sleep(0.2)
        return real_decode(data)

    monkeypatch.setattr(bench, "_decode_output", slow_decode)
    bench._child_exit_ns.set(None)
    start_ns = time.perf_counter_ns()
    status, code, _detail = bench._invoke_path(build, "group", 5.0, capture_error=True)
    end_ns = bench._child_exit_ns.get()
    assert (status, code) == ("completed", 0)
    assert end_ns is not None
    # Two decodes sleep 0.2s each after the child is gone. The stamp must not include them.
    assert (end_ns - start_ns) / 1_000_000.0 < 150


def _latency_pair(
    baseline_status: str,
    candidate_status: str,
    *,
    baseline_ms: float = 200.0,
    candidate_ms: float = 200.0,
) -> dict[str, Any]:
    def sample(status: str, external_ms: float) -> dict[str, Any]:
        return {
            "status": status,
            "exitCode": 0 if status == "completed" else None,
            "externalMs": external_ms,
        }

    return {
        "baseline": sample(baseline_status, baseline_ms),
        "candidate": sample(candidate_status, candidate_ms),
    }


def test_more_timeouts_than_baseline_is_regression_when_controlled() -> None:
    pairs = [_latency_pair("completed", "timeout") for _ in range(29)]
    pairs.append(_latency_pair("completed", "completed"))
    summary = bench.summarize_condition(pairs, controlled=True)
    assert summary["candidate"]["timeouts"] == 29
    assert summary["candidate"]["completed"] == 1
    assert summary["medianRatio"] == pytest.approx(1.0)
    assert summary["p95Ratio"] == pytest.approx(1.0)
    assert summary["gate"] == "regression"


def test_more_noncompletions_than_baseline_is_regression_when_controlled() -> None:
    pairs = [_latency_pair("completed", "noncompletion") for _ in range(2)]
    pairs.extend(_latency_pair("completed", "completed") for _ in range(4))
    summary = bench.summarize_condition(pairs, controlled=True)
    assert summary["candidate"]["noncompletion"] == 2
    assert summary["medianRatio"] == pytest.approx(1.0)
    assert summary["gate"] == "regression"


def test_all_failed_candidate_is_regression_when_controlled() -> None:
    pairs = [_latency_pair("completed", "timeout") for _ in range(3)]
    controlled = bench.summarize_condition(pairs, controlled=True)
    assert controlled["candidate"]["completed"] == 0
    assert controlled["medianRatio"] is None
    assert controlled["gate"] == "regression"
    uncontrolled = bench.summarize_condition(pairs, controlled=False)
    assert uncontrolled["gate"] == "diagnostic-only"


def test_equal_timeout_counts_and_latency_still_pass() -> None:
    pairs = [
        _latency_pair("timeout", "timeout"),
        _latency_pair("completed", "completed", baseline_ms=100.0, candidate_ms=100.0),
    ]
    summary = bench.summarize_condition(pairs, controlled=True)
    assert summary["gate"] == "pass"


def test_markdown_header_states_timeout_noncompletion_gate() -> None:
    report = {
        "generatedAt": "2026-12-13T00:00:00Z",
        "environment": {
            "hostname": "host",
            "platform": "linux",
            "cpuModel": "cpu",
            "logicalCpus": 8,
            "totalMemoryBytes": 1024,
            "loadAvgBefore": [0.1, 0.1, 0.1],
            "loadAvgAfter": [0.1, 0.1, 0.1],
            "controlled": True,
            "controlReason": None,
            "pythonVersion": "3.12",
            "uvVersion": "0.0",
            "baseline": {
                "wheel": "base.whl",
                "version": "0",
                "buildRevision": "a",
                "sha256": "ab" * 32,
            },
            "candidate": {
                "wheel": "cand.whl",
                "version": "1",
                "buildRevision": "b",
                "sha256": "cd" * 32,
            },
        },
        "config": {"conditions": []},
        "paths": [],
    }
    rendered = bench.render_markdown(report)
    assert "more candidate timeouts or noncompletions" in rendered
    assert "no completed candidate samples" in rendered
    assert "diagnostic-only" in rendered


def test_main_exits_nonzero_only_for_controlled_regression(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    reports: list[dict[str, Any]] = []

    def fake_run(**_kwargs: Any) -> dict[str, Any]:
        return reports[0]

    monkeypatch.setattr(bench, "run_benchmark", fake_run)
    argv = ["--baseline", "base.whl", "--candidate", "cand.whl", "--out", "out"]

    reports.append(
        {
            "environment": {"controlled": True},
            "paths": [
                {
                    "applicable": True,
                    "conditions": {"warm": {"gate": "pass"}, "cold": {"gate": "regression"}},
                }
            ],
        }
    )
    assert bench.main(argv) == 1
    assert "regression" in capsys.readouterr().err

    reports[0] = {
        "environment": {"controlled": True},
        "paths": [{"applicable": True, "conditions": {"warm": {"gate": "pass"}}}],
    }
    assert bench.main(argv) == 0

    reports[0] = {
        "environment": {"controlled": True},
        "paths": [{"applicable": True, "conditions": {"warm": {"gate": "diagnostic-only"}}}],
    }
    assert bench.main(argv) == 0

    reports[0] = {
        "environment": {"controlled": False},
        "paths": [{"applicable": True, "conditions": {"warm": {"gate": "regression"}}}],
    }
    assert bench.main(argv) == 0

    def boom(**_kwargs: Any) -> dict[str, Any]:
        raise bench.SetupError("wheel missing")

    monkeypatch.setattr(bench, "run_benchmark", boom)
    assert bench.main(argv) == 2


def test_managed_probe_reports_setup_mcp_failure_as_not_applicable_reason(tmp_path: Path) -> None:
    cli = tmp_path / "pitwall-setup-fail"
    cli.write_text(
        f"""#!{sys.executable}
import sys
sys.stderr.write("pitwall is not on PATH\\n")
sys.exit(2)
""",
        encoding="utf-8",
    )
    cli.chmod(0o755)
    build = _fake_build_env(tmp_path, cli, label="baseline")
    reason = bench._run_probe(build, "managed", 5.0)
    assert reason is not None
    assert "baseline setup mcp exited 2" in reason
    assert "pitwall is not on PATH" in reason
