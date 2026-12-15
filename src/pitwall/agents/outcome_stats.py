"""Paired evaluation statistics for fixture suite v1 (evaluation protocol v1).

Every function is a pure function of its arguments: no I/O, no global state. The only
randomness is in :func:`paired_bootstrap`, which draws from its own ``random.Random(seed)``
and never reads or advances the global generator, so the same inputs and seed give
byte-identical results on every platform.

Protocol vocabulary used below:

* An :class:`Outcome` is one policy's result on one case. ``baseline[i]`` and
  ``candidate[i]`` describe the same case.
* A missing or unresolved outcome is not accepted and stays in the denominator. An unknown
  charge is ``cost=None``, which must name ``known_usd`` (known charges plus review cost)
  and one entry of ``unknown_caps`` per unknown attempt charge. Bounds move only those
  unknown charges: low at zero, high at that charge's own declared cap.
* Differences are candidate minus baseline; ratios are candidate divided by baseline.

The module imports nothing outside the standard library, so CLI paths can import it cheaply.
"""

from __future__ import annotations

import math
import random
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import TypedDict

__all__ = [
    "MIN_PAIRS",
    "RESAMPLES",
    "SEED",
    "Z95",
    "CostBounds",
    "Interval",
    "Outcome",
    "ReworkReport",
    "acceptance_difference",
    "bounded_cost_per_accepted",
    "cost_bounds",
    "cost_per_accepted",
    "cost_ratio",
    "fix_round_difference",
    "material_rework",
    "median_time_ratio",
    "p95_time_ratio",
    "paired_bootstrap",
    "percentile",
    "wilson",
]

SEED = 20261214
RESAMPLES = 10_000
MIN_PAIRS = 30
Z95 = 1.959963984540054

# Evaluation protocol v1, "Material rework". Both comparisons are strict: a difference
# equal to a threshold is not material.
_MEAN_FIX_ROUNDS_ABOVE = 0.10
_UPPER_BOUND_ABOVE = 0.25


def wilson(successes: int, n: int, z: float = Z95) -> tuple[float, float] | None:
    """Wilson score interval for the rate ``successes / n``.

    ``z`` is the normal critical value (``Z95`` for the protocol's 95%). Returns ``None``
    for ``n == 0`` and raises ``ValueError`` when the counts are impossible. A rate of
    exactly 0 or 1 has one exact bound (0 and 1), which is returned as such rather than as
    a floating-point neighbour such as ``0.9999999999999999``.
    """
    if n < 0 or successes < 0 or successes > n:
        raise ValueError(f"expected 0 <= successes <= n, got successes={successes}, n={n}")
    if n == 0:
        return None
    z_squared = z * z
    share = successes / n
    denominator = 1.0 + z_squared / n
    center = (share + z_squared / (2.0 * n)) / denominator
    half = z * math.sqrt(share * (1.0 - share) / n + z_squared / (4.0 * n * n)) / denominator
    low = 0.0 if successes == 0 else center - half
    high = 1.0 if successes == n else center + half
    return low, high


def percentile(values: Sequence[float], q: float) -> float | None:
    """Nearest-rank percentile ``q`` of ``values``; ``None`` for empty input.

    The rank is ``ceil(q / 100 * n)``, 1-based, so the median of ten values is the fifth
    and the 95th percentile is the tenth. ``q`` must lie in ``(0, 100]``.
    """
    if not 0 < q <= 100:
        raise ValueError(f"q must be in (0, 100], got {q!r}")
    if not values:
        return None
    ordered = sorted(values)
    # q * n before the division: the protocol's quantiles (2.5, 50, 95, 97.5) on a round
    # resample count then land on whole ranks exactly instead of one ulp beside them.
    rank = math.ceil(q * len(ordered) / 100)
    return ordered[rank - 1]


@dataclass(frozen=True)
class Outcome:
    """One policy's result on one case.

    ``cost`` is every charge the policy incurred on the case. ``None`` means a charge is
    unknown: ``known_usd`` is then required and is the known charges plus review cost, and
    ``unknown_caps`` must list one declared cap per unknown attempt charge (``None`` inside
    it means that route declared no cap). A known ``cost`` may repeat itself as
    ``known_usd`` with an empty ``unknown_caps``; any other parts contradict it.
    ``elapsed_ms`` is the time to acceptance; ``None`` means no acceptance (noncompletion).
    ``fix_rounds`` counts rework and ``reversed`` marks an acceptance that was later undone.
    """

    accepted: bool
    cost: float | None
    elapsed_ms: int | None
    fix_rounds: int = 0
    reversed: bool = False
    known_usd: float | None = None
    unknown_caps: tuple[float | None, ...] = ()

    def __post_init__(self) -> None:
        if self.cost is None:
            if self.known_usd is None or not self.unknown_caps:
                raise ValueError("cost=None requires known_usd and a non-empty unknown_caps")
            return
        if self.unknown_caps:
            raise ValueError("unknown_caps contradicts a known cost")
        if self.known_usd is not None and self.known_usd != self.cost:
            raise ValueError("known_usd contradicts a known cost")


@dataclass(frozen=True)
class Interval:
    """A point estimate with a percentile 95% interval.

    ``n`` is the number of case pairs, ``resamples`` the bootstrap resample count and
    ``undefined`` how many of them had no statistic value. ``status`` is one of
    ``ok``, ``unavailable``, ``inconclusive`` and ``underpowered``.
    """

    point: float | None
    low: float | None
    high: float | None
    n: int
    resamples: int
    undefined: int
    status: str


class CostBounds(TypedDict):
    """Cost ratio with each unknown attempt charge at zero and at its own declared cap.

    When both evaluations exist, ``low`` and ``high`` are the smaller and the larger.
    ``high`` is ``None`` when an unknown charge has no declared cap; ``low`` is then the
    zero-substitution ratio, or ``None`` when that ratio cannot be evaluated.
    ``sameDirection`` is true only when both ratios are strictly below 1 or both are
    strictly above 1. A ratio of 1, a pair that straddles 1, or a missing high bound
    claims no cost win.

    The zero-substitution ratio is also undefined when the baseline's cost per accepted
    task is 0 with every unknown charge at zero, which happens when nothing known was
    charged on any of its cases. The cap ratio can exist in that case, but it is not
    reported on its own: ``low`` and ``high`` are both ``None`` and ``sameDirection`` is
    false.
    """

    low: float | None
    high: float | None
    sameDirection: bool


class ReworkReport(TypedDict):
    """Result of the protocol's material-rework test; one reason per triggered rule."""

    material: bool
    reasons: list[str]
    interval: Interval


def cost_per_accepted(outcomes: Sequence[Outcome]) -> float | None:
    """Sum of every charge divided by the number of accepted outcomes.

    Every attempt is in the numerator, accepted or not. Returns ``None`` when nothing was
    accepted, or when any charge is unknown. No value stands in for an unknown charge, so
    one unknown charge makes the whole measure unknown; :func:`cost_bounds` bounds it
    instead.
    """
    accepted = sum(1 for outcome in outcomes if outcome.accepted)
    if not accepted:
        return None
    total = 0.0
    for outcome in outcomes:
        cost = outcome.cost
        if cost is None:
            return None
        total += cost
    return total / accepted


def paired_bootstrap(
    baseline: Sequence[Outcome],
    candidate: Sequence[Outcome],
    statistic: Callable[[Sequence[Outcome], Sequence[Outcome]], float | None],
    *,
    resamples: int = RESAMPLES,
    seed: int = SEED,
) -> Interval:
    """Paired bootstrap of ``statistic`` over index-aligned case pairs.

    Each of the ``resamples`` draws takes ``n`` case indices with replacement from
    ``random.Random(seed)`` and evaluates ``statistic`` on the paired resample. A resample
    whose statistic is ``None`` counts as undefined. ``low`` and ``high`` are the
    nearest-rank 2.5% and 97.5% percentiles of the defined values; ``point`` is the
    statistic on the full sample.

    ``status`` is the first that applies:

    * ``unavailable``: the full-sample statistic is ``None``.
    * ``inconclusive``: more than 2.5% of the resamples are undefined.
    * ``underpowered``: fewer than ``MIN_PAIRS`` pairs. The interval is still reported.
    * ``ok``: otherwise.

    Raises ``ValueError`` when the two sides have different lengths or no cases.
    """
    if len(baseline) != len(candidate):
        raise ValueError(
            f"baseline and candidate must be index-aligned, "
            f"got {len(baseline)} and {len(candidate)} cases"
        )
    pairs = len(baseline)
    if not pairs:
        raise ValueError("a paired bootstrap needs at least one case pair")

    rng = random.Random(seed)
    point = statistic(baseline, candidate)
    defined: list[float] = []
    undefined = 0
    for _ in range(resamples):
        indices = [rng.randrange(pairs) for _ in range(pairs)]
        value = statistic(
            [baseline[index] for index in indices],
            [candidate[index] for index in indices],
        )
        if value is None:
            undefined += 1
        else:
            defined.append(value)

    status = "ok"
    if point is None:
        status = "unavailable"
    elif undefined * 40 > resamples:  # more than 2.5% undefined, compared exactly
        status = "inconclusive"
    elif pairs < MIN_PAIRS:
        status = "underpowered"
    return Interval(
        point=point,
        low=percentile(defined, 2.5),
        high=percentile(defined, 97.5),
        n=pairs,
        resamples=resamples,
        undefined=undefined,
        status=status,
    )


def acceptance_difference(
    baseline: Sequence[Outcome], candidate: Sequence[Outcome]
) -> float | None:
    """Candidate first-attempt acceptance rate minus baseline's; ``None`` if a side is empty.

    Each ``Outcome`` records one response, so its ``accepted`` flag is a first-attempt
    acceptance. Both rates go through one division, which keeps the difference exact:
    7/10 minus 3/10 is ``0.4``, not ``0.39999999999999997``.
    """
    base_n = len(baseline)
    candidate_n = len(candidate)
    if not base_n or not candidate_n:
        return None
    base_ok = sum(1 for outcome in baseline if outcome.accepted)
    candidate_ok = sum(1 for outcome in candidate if outcome.accepted)
    return (candidate_ok * base_n - base_ok * candidate_n) / (candidate_n * base_n)


def _cost_ratio(baseline: Sequence[Outcome], candidate: Sequence[Outcome]) -> float | None:
    base = cost_per_accepted(baseline)
    cand = cost_per_accepted(candidate)
    if base is None or cand is None or base == 0:
        return None
    return cand / base


def cost_ratio(baseline: Sequence[Outcome], candidate: Sequence[Outcome]) -> float | None:
    """Candidate cost per accepted task divided by baseline's.

    ``None`` when either side has no accepted task or an unknown charge, or when the
    baseline cost is zero.
    """
    return _cost_ratio(baseline, candidate)


def _accepted_times(outcomes: Sequence[Outcome]) -> list[float]:
    times: list[float] = []
    for outcome in outcomes:
        if outcome.accepted and outcome.elapsed_ms is not None:
            times.append(outcome.elapsed_ms)
    return times


def _time_ratio(
    baseline: Sequence[Outcome], candidate: Sequence[Outcome], q: float
) -> float | None:
    base_times = _accepted_times(baseline)
    candidate_times = _accepted_times(candidate)
    if not base_times or not candidate_times:
        return None
    base_quantile = percentile(base_times, q)
    candidate_quantile = percentile(candidate_times, q)
    if base_quantile is None or candidate_quantile is None or base_quantile == 0:
        return None
    return candidate_quantile / base_quantile


def median_time_ratio(baseline: Sequence[Outcome], candidate: Sequence[Outcome]) -> float | None:
    """Candidate median time to acceptance divided by baseline's.

    Computed over accepted outcomes that have an ``elapsed_ms``. ``None`` when either side
    has none, or when the baseline quantile is zero.
    """
    return _time_ratio(baseline, candidate, 50.0)


def p95_time_ratio(baseline: Sequence[Outcome], candidate: Sequence[Outcome]) -> float | None:
    """Candidate 95th-percentile time to acceptance divided by baseline's.

    Computed over accepted outcomes that have an ``elapsed_ms``. ``None`` when either side
    has none, or when the baseline quantile is zero.
    """
    return _time_ratio(baseline, candidate, 95.0)


def _fix_round_totals(outcomes: Sequence[Outcome]) -> tuple[int, int]:
    """(accepted outcomes, fix rounds on those outcomes)."""
    accepted = [outcome for outcome in outcomes if outcome.accepted]
    return len(accepted), sum(outcome.fix_rounds for outcome in accepted)


def fix_round_difference(baseline: Sequence[Outcome], candidate: Sequence[Outcome]) -> float | None:
    """Mean fix rounds per accepted task, candidate minus baseline; ``None`` if a side has none.

    The two means go through one division, which keeps the difference exact: 11/10 minus
    10/10 is ``0.1``, not ``0.10000000000000009``, so the protocol's strict "more than
    0.10" threshold is not crossed by rounding.
    """
    base_n, base_rounds = _fix_round_totals(baseline)
    candidate_n, candidate_rounds = _fix_round_totals(candidate)
    if not base_n or not candidate_n:
        return None
    return (candidate_rounds * base_n - base_rounds * candidate_n) / (candidate_n * base_n)


def _bounded_case_cost(outcome: Outcome, *, high: bool) -> float | None:
    """One case's cost with unknown attempt charges at zero, or at each charge's own cap.

    A known ``cost`` is that case's cost on both bounds. An unknown cost keeps
    ``known_usd`` and, on the high bound, adds each entry of ``unknown_caps``. The high
    bound is unavailable when any of those caps is ``None``.
    """
    if outcome.cost is not None:
        return outcome.cost
    if not high:
        return outcome.known_usd
    if outcome.known_usd is None:
        return None
    extras: list[float] = []
    for item in outcome.unknown_caps:
        if item is None:
            return None
        extras.append(item)
    return math.fsum((outcome.known_usd, *extras))


def bounded_cost_per_accepted(outcomes: Sequence[Outcome], *, high: bool) -> float | None:
    """Cost per accepted task with unknown attempt charges bounded, summed like the point.

    The numerator is every case's bounded cost, accepted or not, and the denominator is the
    accepted count. The low bound leaves each unknown charge at zero. The high bound adds
    that charge's declared cap from ``unknown_caps``. Returns ``None`` when nothing was
    accepted or a high bound is unavailable.
    """
    accepted = sum(1 for outcome in outcomes if outcome.accepted)
    if not accepted:
        return None
    total = 0.0
    for outcome in outcomes:
        part = _bounded_case_cost(outcome, high=high)
        if part is None:
            return None
        total += part
    return total / accepted


def _bound_ratio(
    baseline: Sequence[Outcome],
    candidate: Sequence[Outcome],
    *,
    high: bool,
) -> float | None:
    base = bounded_cost_per_accepted(baseline, high=high)
    cand = bounded_cost_per_accepted(candidate, high=high)
    if base is None or cand is None or base == 0:
        return None
    return cand / base


def cost_bounds(baseline: Sequence[Outcome], candidate: Sequence[Outcome]) -> CostBounds:
    """Cost ratio with unknown attempt charges at zero and at each route's declared cap.

    Known charges and review cost stay in both numerators. The two ratios are aggregated
    the same way as :func:`cost_per_accepted`: the sum of the bounded case costs divided by
    the accepted count, then candidate divided by baseline. ``sameDirection`` is true only
    when both ratios sit strictly on the same side of 1. Otherwise the comparison has no
    cost win. A missing declared cap leaves ``high`` unavailable.

    The zero-substitution ratio is also undefined when the baseline's cost per accepted
    task is 0 with every unknown charge at zero, which happens when nothing known was
    charged on any of its cases. The cap ratio can exist in that case, but it is not
    reported on its own: ``low`` and ``high`` are both ``None`` and there is no cost win.
    """
    at_zero = _bound_ratio(baseline, candidate, high=False)
    at_cap = _bound_ratio(baseline, candidate, high=True)
    if at_zero is None or at_cap is None:
        return {"low": None if at_zero is None else at_zero, "high": None, "sameDirection": False}
    low, high = sorted((at_zero, at_cap))
    same_direction = (low < 1 and high < 1) or (low > 1 and high > 1)
    return {"low": low, "high": high, "sameDirection": same_direction}


def _reversed(outcomes: Sequence[Outcome]) -> int:
    return sum(1 for outcome in outcomes if outcome.reversed)


def material_rework(
    baseline: Sequence[Outcome], candidate: Sequence[Outcome], *, seed: int = SEED
) -> ReworkReport:
    """The protocol's material-rework test, with every rule evaluated.

    A material increase is any of:

    * mean fix rounds per accepted task more than 0.10 above baseline;
    * any increase in reversed acceptances;
    * the upper 95% bound of the paired fix-round difference above 0.25.

    ``reasons`` lists the triggered rules in that order and ``interval`` is the paired
    bootstrap of :func:`fix_round_difference`, whose ``point`` and ``high`` carry the
    numbers behind the first and third rule.
    """
    interval = paired_bootstrap(baseline, candidate, fix_round_difference, seed=seed)
    reasons: list[str] = []
    point = interval.point
    if point is not None and point > _MEAN_FIX_ROUNDS_ABOVE:
        reasons.append("mean fix rounds per accepted task more than 0.10 above baseline")
    if _reversed(candidate) > _reversed(baseline):
        reasons.append("any increase in reversed acceptances")
    if interval.high is not None and interval.high > _UPPER_BOUND_ABOVE:
        reasons.append("upper 95% bound of the paired fix-round difference above 0.25")
    return {"material": bool(reasons), "reasons": reasons, "interval": interval}
