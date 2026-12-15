"""Paired evaluation statistics for fixture suite v1 (evaluation protocol v1).

Every expectation is a known value. The only randomness is the seeded bootstrap, which is
checked for repeatability, for following its seed and for leaving the global generator alone.
"""

from __future__ import annotations

import ast
import json
import random
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

import pytest

from pitwall.agents import outcome_stats
from pitwall.agents.outcome_stats import (
    MIN_PAIRS,
    RESAMPLES,
    SEED,
    Z95,
    Interval,
    Outcome,
    acceptance_difference,
    cost_bounds,
    cost_per_accepted,
    cost_ratio,
    fix_round_difference,
    material_rework,
    median_time_ratio,
    p95_time_ratio,
    paired_bootstrap,
    percentile,
    wilson,
)

MEAN_FIX_ROUNDS_REASON = "mean fix rounds per accepted task more than 0.10 above baseline"
REVERSED_REASON = "any increase in reversed acceptances"
UPPER_BOUND_REASON = "upper 95% bound of the paired fix-round difference above 0.25"


def case(
    cost: float | None = 1.0,
    *,
    accepted: bool = True,
    elapsed_ms: int | None = 100,
    fix_rounds: int = 0,
    reversed_acceptance: bool = False,
    known_usd: float | None = None,
    unknown_caps: tuple[float | None, ...] = (),
) -> Outcome:
    return Outcome(
        accepted=accepted,
        cost=cost,
        elapsed_ms=elapsed_ms,
        fix_rounds=fix_rounds,
        reversed=reversed_acceptance,
        known_usd=known_usd,
        unknown_caps=unknown_caps,
    )


def wholly_unknown(
    cap: float | None, *, accepted: bool = True, elapsed_ms: int | None = 100
) -> Outcome:
    """One case whose only charge is unknown, bounded by that charge's own cap."""
    return case(None, accepted=accepted, elapsed_ms=elapsed_ms, known_usd=0.0, unknown_caps=(cap,))


def varying_costs(count: int) -> tuple[list[Outcome], list[Outcome]]:
    """Two accepted policies whose per-resample cost ratio takes many distinct values."""
    baseline = [case(cost=1.0 + index % 5) for index in range(count)]
    candidate = [case(cost=2.0 + index % 3) for index in range(count)]
    return baseline, candidate


# --- Wilson and nearest-rank percentiles ---------------------------------------------------


def test_wilson_known_values() -> None:
    assert wilson(0, 0) is None

    middle = wilson(5, 10)
    assert middle is not None
    assert (round(middle[0], 4), round(middle[1], 4)) == (0.2366, 0.7634)

    # A 100% rate has the exact upper bound 1, not a floating-point neighbour of it.
    full = wilson(10, 10)
    assert full is not None
    assert full[1] == 1.0

    none = wilson(0, 10)
    assert none is not None
    assert none[0] == 0.0
    assert none == pytest.approx((1.0 - full[1], 1.0 - full[0]))

    assert Z95 == 1.959963984540054
    narrower = wilson(5, 10, z=1.0)
    assert narrower is not None
    assert middle[0] < narrower[0] < narrower[1] < middle[1]


@pytest.mark.parametrize(("successes", "n"), [(-1, 10), (5, -1), (11, 10), (1, 0)])
def test_wilson_rejects_impossible_counts(successes: int, n: int) -> None:
    with pytest.raises(ValueError):
        wilson(successes, n)


@pytest.mark.parametrize("n", [1, 3, 7, 10, 16, 21, 27, 40, 96])
def test_wilson_boundary_rates_have_exact_bounds_for_every_sample_size(n: int) -> None:
    # Evaluated plainly, the closed form lands a unit in the last place off for many sample
    # sizes: 5.6e-17 as the lower bound of a 0% rate (n = 3), 1.0000000000000002 as the upper
    # bound of a 100% rate (n = 16). The exact rates have exact bounds.
    zero = wilson(0, n)
    full = wilson(n, n)
    assert zero is not None and full is not None
    assert zero[0] == 0.0
    assert full[1] == 1.0


def test_percentile_is_nearest_rank() -> None:
    values = list(range(1, 11))
    assert percentile(values, 50) == 5
    assert percentile(values, 95) == 10
    assert percentile(values, 2.5) == 1
    assert percentile(values, 100) == 10
    assert percentile([], 50) is None
    assert percentile([3.0, 1.0, 2.0], 50) == 2


@pytest.mark.parametrize("q", [0, -1, 100.5])
def test_percentile_rejects_q_outside_the_unit_percent_range(q: float) -> None:
    with pytest.raises(ValueError):
        percentile([1.0, 2.0], q)


# --- Paired bootstrap ----------------------------------------------------------------------


def test_paired_bootstrap_of_identical_policies_is_exactly_zero() -> None:
    baseline = [case() for _ in range(40)]
    interval = paired_bootstrap(baseline, baseline, acceptance_difference)
    assert interval == Interval(
        point=0.0,
        low=0.0,
        high=0.0,
        n=40,
        resamples=RESAMPLES,
        undefined=0,
        status="ok",
    )


def test_paired_bootstrap_repeats_byte_for_byte_and_follows_its_seed() -> None:
    baseline, candidate = varying_costs(40)
    first = paired_bootstrap(baseline, candidate, cost_ratio)
    assert repr(first) == repr(paired_bootstrap(baseline, candidate, cost_ratio))

    assert SEED == 20261214
    assert RESAMPLES == 10_000
    assert (first.n, first.resamples, first.undefined, first.status) == (40, RESAMPLES, 0, "ok")
    assert first.point == pytest.approx(119 / 120)
    assert first.low is not None and first.high is not None
    assert first.low < first.point < first.high

    reseeded = paired_bootstrap(baseline, candidate, cost_ratio, seed=SEED + 1)
    assert reseeded.point == first.point
    assert (reseeded.low, reseeded.high) != (first.low, first.high)


def test_paired_bootstrap_never_touches_the_global_random_generator() -> None:
    baseline, candidate = varying_costs(40)
    random.seed(11)
    state = random.getstate()
    seeded = paired_bootstrap(baseline, candidate, cost_ratio)
    assert random.getstate() == state

    random.seed(12)
    assert paired_bootstrap(baseline, candidate, cost_ratio) == seeded


def test_paired_bootstrap_resamples_whole_case_pairs() -> None:
    baseline = [case(fix_rounds=index) for index in range(40)]
    candidate = [case(elapsed_ms=index) for index in range(40)]
    sizes: list[int] = []

    def aligned(base: Sequence[Outcome], cand: Sequence[Outcome]) -> float:
        assert [outcome.fix_rounds for outcome in base] == [outcome.elapsed_ms for outcome in cand]
        sizes.append(len(base))
        return 0.0

    paired_bootstrap(baseline, candidate, aligned, resamples=200)
    assert sizes == [40] * 201


def test_paired_bootstrap_requires_index_aligned_non_empty_sides() -> None:
    baseline, candidate = varying_costs(40)
    with pytest.raises(ValueError):
        paired_bootstrap(baseline[:-1], candidate, cost_ratio)
    with pytest.raises(ValueError):
        paired_bootstrap([], [], cost_ratio)


def test_paired_bootstrap_reports_underpowered_below_thirty_pairs() -> None:
    assert MIN_PAIRS == 30
    few = [case() for _ in range(MIN_PAIRS - 1)]
    interval = paired_bootstrap(few, few, acceptance_difference)
    assert (interval.n, interval.status) == (MIN_PAIRS - 1, "underpowered")
    assert (interval.low, interval.high) == (0.0, 0.0)  # still reported

    enough = [case() for _ in range(MIN_PAIRS)]
    assert paired_bootstrap(enough, enough, acceptance_difference).status == "ok"


def test_paired_bootstrap_is_unavailable_when_the_full_sample_has_no_statistic() -> None:
    baseline = [case(accepted=False) for _ in range(40)]
    candidate = [case() for _ in range(40)]
    interval = paired_bootstrap(baseline, candidate, cost_ratio)
    assert interval.status == "unavailable"
    assert (interval.point, interval.low, interval.high) == (None, None, None)
    assert interval.undefined == RESAMPLES


def test_paired_bootstrap_is_inconclusive_when_one_case_decides_every_resample() -> None:
    # Only case 0 is accepted on the baseline, so a resample that omits it has no cost per
    # accepted task. That happens in about 37% of resamples, far above the 2.5% allowance.
    baseline = [case(cost=1.0, accepted=False) for _ in range(40)]
    baseline[0] = case(cost=10.0)
    candidate = [case(cost=2.0) for _ in range(40)]
    interval = paired_bootstrap(baseline, candidate, cost_ratio)
    assert interval.point == pytest.approx(2 / 49)
    assert interval.undefined > RESAMPLES * 0.025
    assert interval.status == "inconclusive"


def test_exactly_2_5_percent_undefined_resamples_is_not_inconclusive() -> None:
    baseline = [case() for _ in range(40)]
    calls = 0

    def flaky(base: Sequence[Outcome], cand: Sequence[Outcome]) -> float | None:
        nonlocal calls
        calls += 1
        return None if calls == 2 else 0.5  # call 1 is the full sample, call 2 resample 1

    interval = paired_bootstrap(baseline, baseline, flaky, resamples=40)
    assert (interval.undefined, interval.status) == (1, "ok")
    assert calls == 1 + 40  # the full sample once, then one call per resample

    calls = 0
    interval = paired_bootstrap(baseline, baseline, flaky, resamples=39)
    assert (interval.undefined, interval.status) == (1, "inconclusive")


def test_inconclusive_outranks_underpowered_when_both_apply() -> None:
    # Ten pairs is underpowered, and the single accepted baseline case is absent from
    # about 35% of resamples, which is inconclusive. The rules apply in protocol order.
    baseline = [case(cost=1.0, accepted=False) for _ in range(10)]
    baseline[0] = case(cost=10.0)
    candidate = [case(cost=2.0) for _ in range(10)]
    interval = paired_bootstrap(baseline, candidate, cost_ratio)
    assert interval.undefined > RESAMPLES * 0.025
    assert interval.status == "inconclusive"


# --- Ready-made statistics -----------------------------------------------------------------


def test_cost_per_accepted_counts_every_attempt_in_the_numerator() -> None:
    outcomes = [
        case(cost=4.0),
        case(cost=1.0, accepted=False),
        case(None, accepted=False, known_usd=0.0, unknown_caps=(None,)),
        case(cost=1.0, accepted=False),
    ]
    assert cost_per_accepted(outcomes) is None
    # Nothing stands in for an unknown charge, neither zero nor its declared cap, whether
    # the case was accepted or not: one unknown charge leaves the measure unknown.
    assert cost_per_accepted([case(cost=4.0), wholly_unknown(5.0)]) is None
    assert cost_per_accepted([case(cost=4.0), wholly_unknown(5.0, accepted=False)]) is None
    assert cost_per_accepted([case(accepted=False)]) is None
    assert cost_per_accepted([case(cost=2.0), case(cost=6.0, accepted=False)]) == 8.0


def test_cost_ratio_is_candidate_over_baseline_per_accepted_task() -> None:
    baseline = [case(cost=2.0) for _ in range(10)]
    candidate = [case(cost=3.0) for _ in range(5)]
    candidate += [case(cost=3.0, accepted=False) for _ in range(5)]
    assert cost_ratio(baseline, candidate) == pytest.approx(3.0)

    assert cost_ratio(baseline, [case(accepted=False)]) is None
    assert cost_ratio([case(accepted=False)], candidate) is None
    assert cost_ratio([case(cost=0.0)], candidate) is None
    assert cost_ratio(baseline, [wholly_unknown(None)]) is None


def test_acceptance_difference_is_candidate_minus_baseline() -> None:
    baseline = [case(accepted=index < 3) for index in range(10)]
    candidate = [case(accepted=index < 7) for index in range(10)]
    assert acceptance_difference(baseline, candidate) == 0.4
    assert acceptance_difference(candidate, baseline) == -0.4
    assert acceptance_difference(baseline, []) is None


def test_time_ratios_use_accepted_outcomes_that_have_an_acceptance_time() -> None:
    baseline = [case(elapsed_ms=ms) for ms in (400, 100, 300, 200)]
    candidate = [case(elapsed_ms=ms) for ms in (120, 60, 110, 100)]
    baseline.append(case(elapsed_ms=9999, accepted=False))
    candidate.append(case(elapsed_ms=None))
    # Median 100 / 200; the nearest-rank 95th percentile of four values is the largest.
    assert median_time_ratio(baseline, candidate) == 0.5
    assert p95_time_ratio(baseline, candidate) == 0.3

    assert median_time_ratio(baseline, [case(elapsed_ms=None)]) is None
    assert p95_time_ratio([case(elapsed_ms=None)], candidate) is None
    assert median_time_ratio([case(elapsed_ms=0)], candidate) is None


def test_fix_round_difference_is_the_mean_over_accepted_tasks_and_is_exact() -> None:
    baseline = [case(fix_rounds=1) for _ in range(10)]
    candidate = [case(fix_rounds=1) for _ in range(9)] + [case(fix_rounds=2)]
    assert fix_round_difference(baseline, candidate) == 0.1
    assert fix_round_difference(baseline, candidate) != 1.1 - 1.0

    # Fix rounds on a task that was never accepted do not enter the mean.
    baseline = [case(fix_rounds=1), case(fix_rounds=1), case(fix_rounds=9, accepted=False)]
    candidate = [case(fix_rounds=2), case(fix_rounds=2)]
    assert fix_round_difference(baseline, candidate) == 1.0
    assert fix_round_difference(baseline, [case(accepted=False)]) is None


def test_outcome_rejects_an_unknown_cost_that_does_not_name_its_parts() -> None:
    with pytest.raises(ValueError, match="known_usd"):
        Outcome(accepted=True, cost=None, elapsed_ms=100)
    with pytest.raises(ValueError, match="known_usd"):
        Outcome(accepted=True, cost=None, elapsed_ms=100, known_usd=0.0)
    with pytest.raises(ValueError, match="known_usd"):
        Outcome(accepted=True, cost=None, elapsed_ms=100, unknown_caps=(1.0,))
    with pytest.raises(ValueError, match="known_usd"):
        Outcome(accepted=True, cost=None, elapsed_ms=100, known_usd=None, unknown_caps=(1.0,))
    built = Outcome(accepted=True, cost=None, elapsed_ms=100, known_usd=0.0, unknown_caps=(1.0,))
    assert built.known_usd == 0.0
    assert cost_per_accepted([built]) is None


def test_outcome_rejects_parts_that_contradict_a_known_cost() -> None:
    with pytest.raises(ValueError, match="known_usd"):
        Outcome(accepted=True, cost=1.0, elapsed_ms=100, known_usd=0.5)
    with pytest.raises(ValueError, match="unknown_caps"):
        Outcome(accepted=True, cost=1.0, elapsed_ms=100, unknown_caps=(0.2,))
    with pytest.raises(ValueError, match="unknown_caps"):
        Outcome(accepted=True, cost=1.0, elapsed_ms=100, known_usd=1.0, unknown_caps=(0.2,))
    restated = Outcome(accepted=True, cost=1.0, elapsed_ms=100, known_usd=1.0, unknown_caps=())
    assert restated.cost == 1.0
    omitted = Outcome(accepted=True, cost=1.0, elapsed_ms=100)
    assert omitted.known_usd is None
    assert omitted.unknown_caps == ()


def test_cost_bounds_agree_below_one_while_the_unknown_charge_stays_cheap() -> None:
    baseline = [case(cost=10.0) for _ in range(10)]
    candidate = [case(cost=1.0) for _ in range(9)] + [wholly_unknown(5.0)]
    bounds = cost_bounds(baseline, candidate)
    assert set(bounds) == {"low", "high", "sameDirection"}
    assert isinstance(bounds, dict)
    assert bounds["low"] == pytest.approx(0.09)
    assert bounds["high"] == pytest.approx(0.14)
    assert bounds["sameDirection"] is True


def test_cost_bounds_disagree_once_the_cap_could_exceed_the_baseline() -> None:
    baseline = [case(cost=10.0) for _ in range(10)]
    candidate = [case(cost=1.0) for _ in range(9)] + [wholly_unknown(100.0)]
    bounds = cost_bounds(baseline, candidate)
    assert bounds["low"] == pytest.approx(0.09)
    assert bounds["high"] == pytest.approx(1.09)
    assert bounds["sameDirection"] is False


def test_cost_bounds_agree_above_one_and_never_cross_over_a_known_ratio() -> None:
    baseline = [case(cost=10.0) for _ in range(10)]
    expensive = [case(cost=20.0) for _ in range(9)] + [wholly_unknown(5.0)]
    bounds = cost_bounds(baseline, expensive)
    assert bounds["low"] == pytest.approx(1.8)
    assert bounds["high"] == pytest.approx(1.85)
    assert bounds["sameDirection"] is True

    known = cost_bounds(baseline, [case(cost=10.0) for _ in range(10)])
    assert (known["low"], known["high"]) == (1.0, 1.0)
    assert known["sameDirection"] is False


def test_cost_bounds_keep_low_at_or_below_high_when_the_baseline_holds_the_unknown() -> None:
    # Here the at-zero evaluation (10 / 0.9) is the larger one.
    baseline = [case(cost=1.0) for _ in range(9)] + [wholly_unknown(5.0)]
    candidate = [case(cost=10.0) for _ in range(10)]
    bounds = cost_bounds(baseline, candidate)
    assert bounds["low"] == pytest.approx(10 / 1.4)
    assert bounds["high"] == pytest.approx(10 / 0.9)
    assert bounds["sameDirection"] is True


def test_cost_bounds_keep_known_charges_and_bound_each_unknown_at_its_own_cap() -> None:
    baseline = [Outcome(accepted=True, cost=0.10, elapsed_ms=100, known_usd=0.10, unknown_caps=())]
    candidate = [
        Outcome(accepted=True, cost=None, elapsed_ms=100, known_usd=0.02, unknown_caps=(0.09,))
    ]
    bounds = cost_bounds(baseline, candidate)
    assert bounds["low"] == pytest.approx(0.2)
    assert bounds["high"] == pytest.approx(1.1)
    assert bounds["sameDirection"] is False

    agreed = [
        Outcome(accepted=True, cost=None, elapsed_ms=100, known_usd=0.002, unknown_caps=(0.05,))
    ]
    below = cost_bounds(baseline, agreed)
    assert below["low"] == pytest.approx(0.02)
    assert below["high"] == pytest.approx(0.52)
    assert below["sameDirection"] is True

    # Two unknown charges on one case: the high bound adds each charge's own cap.
    both = [
        Outcome(accepted=True, cost=None, elapsed_ms=100, known_usd=0.02, unknown_caps=(0.03, 0.04))
    ]
    added = cost_bounds(baseline, both)
    assert added["low"] == pytest.approx(0.2)
    assert added["high"] == pytest.approx(0.9)
    assert added["sameDirection"] is True


def test_cost_bounds_are_unavailable_when_an_unknown_charge_has_no_declared_cap() -> None:
    baseline = [Outcome(accepted=True, cost=0.10, elapsed_ms=100, known_usd=0.10)]
    candidate = [
        Outcome(accepted=True, cost=None, elapsed_ms=100, known_usd=0.02, unknown_caps=(None,))
    ]
    bounds = cost_bounds(baseline, candidate)
    assert bounds["low"] == pytest.approx(0.2)
    assert bounds["high"] is None
    assert bounds["sameDirection"] is False

    # One missing cap among several makes the high bound unavailable.
    mixed = [
        Outcome(accepted=True, cost=None, elapsed_ms=100, known_usd=0.02, unknown_caps=(0.09, None))
    ]
    missing = cost_bounds(baseline, mixed)
    assert missing["low"] == pytest.approx(0.2)
    assert missing["high"] is None
    assert missing["sameDirection"] is False


def test_cost_bounds_aggregate_per_case_bounds_the_way_the_point_measure_does() -> None:
    # One accepted known case and one unaccepted case whose only unknown charge is capped.
    # The unaccepted charge stays in the numerator; one acceptance is the denominator.
    baseline = [
        Outcome(accepted=True, cost=0.10, elapsed_ms=100, known_usd=0.10),
        Outcome(accepted=False, cost=0.0, elapsed_ms=None, known_usd=0.0),
    ]
    candidate = [
        Outcome(accepted=True, cost=0.04, elapsed_ms=100, known_usd=0.04),
        Outcome(accepted=False, cost=None, elapsed_ms=None, known_usd=0.01, unknown_caps=(0.03,)),
    ]
    bounds = cost_bounds(baseline, candidate)
    assert bounds["low"] == pytest.approx(0.05 / 0.10)
    assert bounds["high"] == pytest.approx(0.08 / 0.10)
    assert bounds["sameDirection"] is True


def test_cost_bounds_are_unavailable_without_an_accepted_task() -> None:
    candidate = [case(cost=1.0) for _ in range(10)]
    assert cost_bounds([case(accepted=False) for _ in range(10)], candidate) == {
        "low": None,
        "high": None,
        "sameDirection": False,
    }
    assert cost_bounds(candidate, [case(accepted=False)]) == {
        "low": None,
        "high": None,
        "sameDirection": False,
    }


# --- Material rework -----------------------------------------------------------------------


def test_material_rework_fires_on_mean_fix_rounds_more_than_0_10_above_baseline() -> None:
    baseline = [case() for _ in range(60)]
    candidate = [case(fix_rounds=1) if index < 7 else case() for index in range(60)]
    report = material_rework(baseline, candidate)
    assert report["material"] is True
    assert report["reasons"] == [MEAN_FIX_ROUNDS_REASON]
    interval = report["interval"]
    assert isinstance(interval, Interval)
    assert interval.point == pytest.approx(7 / 60)
    assert interval.high is not None and interval.high < 0.25


def test_material_rework_fires_on_any_increase_in_reversed_acceptances() -> None:
    baseline = [case() for _ in range(40)]
    candidate = [case() for _ in range(39)] + [case(reversed_acceptance=True)]
    report = material_rework(baseline, candidate)
    assert report["material"] is True
    assert report["reasons"] == [REVERSED_REASON]
    assert report["interval"] == Interval(
        point=0.0, low=0.0, high=0.0, n=40, resamples=RESAMPLES, undefined=0, status="ok"
    )


def test_material_rework_fires_on_an_upper_bound_above_0_25_with_an_unchanged_mean() -> None:
    baseline = [case(fix_rounds=5) for _ in range(40)]
    candidate = [case(fix_rounds=5) for _ in range(40)]
    candidate[:8] = [case(fix_rounds=10) for _ in range(8)]
    candidate[8:16] = [case(fix_rounds=0) for _ in range(8)]
    report = material_rework(baseline, candidate)
    assert report["material"] is True
    assert report["reasons"] == [UPPER_BOUND_REASON]
    interval = report["interval"]
    assert interval.point == 0.0
    assert interval.high is not None and interval.high > 0.25


def test_material_rework_finds_nothing_on_identical_inputs() -> None:
    baseline = [case(fix_rounds=2) for _ in range(40)]
    report = material_rework(baseline, baseline)
    assert report["material"] is False
    assert report["reasons"] == []
    assert report["interval"].point == 0.0
    assert report["interval"].high == 0.0


def test_material_rework_treats_exactly_0_10_above_baseline_as_not_material() -> None:
    baseline = [case(fix_rounds=1) for _ in range(80)]
    candidate = [case(fix_rounds=1) for _ in range(80)]
    candidate[:8] = [case(fix_rounds=2) for _ in range(8)]
    report = material_rework(baseline, candidate)
    assert report["interval"].point == 0.1
    assert report["interval"].high is not None and report["interval"].high < 0.25
    assert report["material"] is False
    assert report["reasons"] == []


def test_material_rework_upper_bound_rule_is_strictly_above_0_25(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # No integer fix-round sample gives an upper bound of exactly 0.25 under every seed,
    # so the bootstrap is replaced to hold the bound on the threshold.
    baseline = [case() for _ in range(40)]
    bounds = iter((0.25, 0.2500001))

    def fixed(*args: object, **kwargs: object) -> Interval:
        high = next(bounds)
        return Interval(0.0, -0.5, high, 40, RESAMPLES, 0, "ok")

    monkeypatch.setattr(outcome_stats, "paired_bootstrap", fixed)
    on_threshold = material_rework(baseline, baseline)
    assert on_threshold["material"] is False
    assert on_threshold["reasons"] == []

    above = material_rework(baseline, baseline)
    assert above["material"] is True
    assert above["reasons"] == [UPPER_BOUND_REASON]


def test_material_rework_passes_its_seed_to_the_bootstrap() -> None:
    baseline = [case(fix_rounds=index % 4) for index in range(40)]
    candidate = [case(fix_rounds=(index * 3) % 7) for index in range(40)]
    default = material_rework(baseline, candidate)
    reseeded = material_rework(baseline, candidate, seed=SEED + 1)
    expected = paired_bootstrap(baseline, candidate, fix_round_difference, seed=SEED + 1)
    assert reseeded["interval"] == expected
    assert reseeded["interval"] != default["interval"]


# --- Import weight -------------------------------------------------------------------------


def test_import_pulls_in_no_non_stdlib_module() -> None:
    code = (
        "import json, sys\n"
        "before = set(sys.modules)\n"
        "import pitwall.agents.outcome_stats\n"
        "stdlib = sys.stdlib_module_names\n"
        "new = sorted(\n"
        "    name for name in set(sys.modules) - before\n"
        "    if name.partition('.')[0] not in stdlib\n"
        "    and name != 'pitwall' and not name.startswith('pitwall.')\n"
        ")\n"
        "print(json.dumps(new))\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    )
    assert json.loads(result.stdout) == []


def test_module_itself_imports_only_the_standard_library() -> None:
    source = Path(outcome_stats.__file__).read_text(encoding="utf-8")
    imported: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            imported.update(alias.name.partition(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, f"relative import: {ast.unparse(node)}"
            imported.add(node.module.partition(".")[0])
    assert imported <= sys.stdlib_module_names
