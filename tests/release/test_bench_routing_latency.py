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
