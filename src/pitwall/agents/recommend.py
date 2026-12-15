"""Observation-mode route recommendation over scored attempts (R22).

:class:`ObservationRecommender` compares the routes that are eligible for one task class and
ranks them by their measured cost per accepted attempt. It only proposes: :meth:`order
<ObservationRecommender.order>` returns an order with the reasons behind it, and
:meth:`explain <ObservationRecommender.explain>` returns the comparison that order came from.
Nothing here dispatches, rewrites a profile or changes which route is selected. In the fixture
evaluation the proposal is replayed as a hypothetical policy and never observed.

Hard eligibility comes first and belongs to the caller. ``eligible`` holds the routes that
already passed policy, an explicit model choice, host boundaries, privacy, hard caps and
cooldown. The recommender takes no usage or quota input at all, because account pressure is
availability and not quality: a route the caller considers limited is removed from ``eligible``
by that hard-eligibility step before the call, and is then ignored and counted like any other
ineligible route. A route outside ``eligible`` is never ranked, returned or named.

The evidence for one route is its observations of the same task class whose harness and model
are those of its most recent observation. A model or harness change starts a new sample, and
the older rows are reported as ``identityChanged``. A row is fresh when it was recorded within
``max_age_days`` of ``now`` (a row recorded exactly ``max_age_days`` ago is fresh) and stale
otherwise. The recommender abstains, and leaves ``eligible`` as it is, when any of these
applies to an eligible route:

* ``single-candidate``: fewer than two eligible routes.
* ``sparse-evidence``: fewer than ``floor`` fresh rows.
* ``stale-evidence``: rows of the current identity, none of them fresh.
* ``unknown-price``: a fresh row whose charge is unknown. An unknown charge is never read as
  zero.
* ``no-acceptance``: no accepted fresh row, so there is no cost per accepted attempt.

Otherwise the order is ``eligible`` sorted by cost per accepted attempt, ascending, with ties
keeping the configured order, which is the order of ``eligible``.

Everything is a pure function of the constructor arguments and the call arguments: no I/O, no
clock, no global random state. Importing the module loads only the standard library and
``outcome_stats``; the ``evaluation`` types are imported where they are used, because
``evaluation`` is a heavy import.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from pitwall.agents import outcome_stats

if TYPE_CHECKING:
    from pitwall.agents.evaluation import Observation, RecommendationResult

__all__ = ["ABSTENTION_REASONS", "ObservationRecommender", "SCHEMA_VERSION"]

SCHEMA_VERSION = 1
ROUNDED_DP = 6
#: Every abstention reason, in the order ``order`` and ``explain`` report the applicable ones.
ABSTENTION_REASONS = (
    "no-acceptance",
    "single-candidate",
    "sparse-evidence",
    "stale-evidence",
    "unknown-price",
)
RANKED = "ranked-by-cost-per-accepted"
UNCHANGED = "order-unchanged"
NOTE = "observation only: routing is unchanged"


def _moment(value: str, where: str) -> datetime:
    """Parse an ISO-8601 time, reading a missing offset as UTC."""
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"{where} must be an ISO-8601 time, got {value!r}") from exc
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)


def _round(value: float) -> float:
    """A float rounded to six places, never a negative zero; an integer stays an integer."""
    return round(value, ROUNDED_DP) + 0.0 if isinstance(value, float) else value


@dataclass(frozen=True)
class _Sample:
    """One route's observations of the class: its fresh rows, and the rows left out."""

    fresh: tuple[Observation, ...]
    stale: int
    identity_changed: int


@dataclass(frozen=True)
class _Candidate:
    """One eligible route's evidence, as ``explain`` reports it."""

    route: str
    n: int
    stale: int
    identity_changed: int
    accepted: int
    first_attempt_accepted: int
    first_attempt_rate: float | None
    first_attempt_wilson: tuple[float, float] | None
    cost_per_accepted_usd: float | None
    unknown_price: bool
    median_elapsed_ms: float | None

    def reported(self) -> dict[str, Any]:
        """The candidate as a JSON-ready mapping, in a fixed key order."""
        bounds = self.first_attempt_wilson
        return {
            "route": self.route,
            "n": self.n,
            "stale": self.stale,
            "identityChanged": self.identity_changed,
            "accepted": self.accepted,
            "firstAttemptAccepted": self.first_attempt_accepted,
            "firstAttemptRate": self.first_attempt_rate,
            "firstAttemptWilson": None if bounds is None else list(bounds),
            "costPerAcceptedUsd": self.cost_per_accepted_usd,
            "unknownPrice": self.unknown_price,
            "medianElapsedMs": self.median_elapsed_ms,
        }


@dataclass(frozen=True)
class _Comparison:
    """What one call concluded: the order, why, and the evidence behind it."""

    order: list[str]
    abstained: bool
    reasons: list[str]
    excluded: int
    candidates: tuple[_Candidate, ...]


def _candidate(route: str, sample: _Sample) -> _Candidate:
    """Measure one route's fresh rows: acceptance, first-attempt rate, cost and time."""
    fresh = sample.fresh
    accepted = [row for row in fresh if row.accepted]
    first = sum(1 for row in fresh if row.first_attempt)
    bounds = outcome_stats.wilson(first, len(fresh))
    unknown_price = any(row.cost_usd is None for row in fresh)
    # An unknown charge is never read as zero: the cost per accepted stays unknown.
    cost = (
        None
        if unknown_price
        else outcome_stats.cost_per_accepted(
            [
                outcome_stats.Outcome(
                    accepted=row.accepted, cost=row.cost_usd, elapsed_ms=row.elapsed_ms
                )
                for row in fresh
            ]
        )
    )
    median = outcome_stats.percentile([row.elapsed_ms for row in accepted], 50)
    return _Candidate(
        route=route,
        n=len(fresh),
        stale=sample.stale,
        identity_changed=sample.identity_changed,
        accepted=len(accepted),
        first_attempt_accepted=first,
        first_attempt_rate=None if not fresh else _round(first / len(fresh)),
        first_attempt_wilson=None if bounds is None else (_round(bounds[0]), _round(bounds[1])),
        cost_per_accepted_usd=None if cost is None else _round(cost),
        unknown_price=unknown_price,
        median_elapsed_ms=None if median is None else _round(median),
    )


def _reasons_of(candidate: _Candidate, floor: int) -> set[str]:
    """The abstention reasons one eligible route triggers on its own."""
    triggered: set[str] = set()
    if candidate.n < floor:
        triggered.add("sparse-evidence")
    # The most recent row always carries the current identity, so a route with rows and no
    # fresh one has a stale latest row: its current evidence is all stale.
    if candidate.stale and not candidate.n:
        triggered.add("stale-evidence")
    if candidate.unknown_price:
        triggered.add("unknown-price")
    if not candidate.accepted:
        triggered.add("no-acceptance")
    return triggered


class ObservationRecommender:
    """Ranks the eligible routes of a task class by cost per accepted attempt, or abstains.

    ``floor`` is the fewest fresh rows an eligible route needs before its evidence counts.
    ``max_age_days`` is how old a row may be and still be fresh; ``None`` sets no age limit.
    ``now`` is the ISO-8601 clock every age is measured from, so nothing reads the real time.
    """

    def __init__(
        self,
        floor: int = 10,
        max_age_days: int | None = 30,
        now: str = "2026-12-14T00:00:00Z",
    ) -> None:
        self.floor = floor
        self.max_age_days = max_age_days
        self.now = now
        self._clock = _moment(now, "now")
        self._window = None if max_age_days is None else timedelta(days=max_age_days)

    def _fresh(self, recorded: datetime) -> bool:
        """Whether a row recorded at *recorded* lies inside the age window."""
        return self._window is None or self._clock - recorded <= self._window

    def _samples(
        self, task_class: str, routes: Sequence[str], observations: Sequence[Observation]
    ) -> tuple[dict[str, _Sample], int]:
        """The sample of each route in *routes*, and how many observations were excluded."""
        history: dict[str, list[tuple[datetime, int, Observation]]] = {
            route: [] for route in routes
        }
        excluded = 0
        for index, row in enumerate(observations):
            if row.task_class != task_class or row.route not in history:
                excluded += 1
                continue
            recorded = _moment(
                row.recorded_at, f"recorded_at of observation {index} (route {row.route!r})"
            )
            history[row.route].append((recorded, index, row))
        samples: dict[str, _Sample] = {}
        for route, rows in history.items():
            if not rows:
                samples[route] = _Sample((), 0, 0)
                continue
            # The most recent row fixes the route's identity; a tie keeps the later row.
            latest = max(rows, key=lambda entry: (entry[0], entry[1]))[2]
            identity = (latest.harness, latest.model)
            fresh: list[Observation] = []
            stale = 0
            identity_changed = 0
            for recorded, _index, row in rows:
                if (row.harness, row.model) != identity:
                    identity_changed += 1
                elif self._fresh(recorded):
                    fresh.append(row)
                else:
                    stale += 1
            samples[route] = _Sample(tuple(fresh), stale, identity_changed)
        return samples, excluded

    def _compare(
        self, task_class: str, eligible: Sequence[str], observations: Sequence[Observation]
    ) -> _Comparison:
        """Rank or abstain for one class: the one comparison ``order`` and ``explain`` share."""
        routes = list(eligible)
        samples, excluded = self._samples(task_class, routes, observations)
        candidates = tuple(_candidate(route, samples[route]) for route in routes)
        triggered: set[str] = set()
        if len(routes) < 2:
            triggered.add("single-candidate")
        for candidate in candidates:
            triggered |= _reasons_of(candidate, self.floor)
        if triggered:
            return _Comparison(
                order=routes,
                abstained=True,
                reasons=[code for code in ABSTENTION_REASONS if code in triggered],
                excluded=excluded,
                candidates=candidates,
            )
        # No reason applies, so every route has an accepted row and a known charge. The sort
        # is stable: routes with the same cost keep the configured order.
        cost = {
            candidate.route: candidate.cost_per_accepted_usd
            for candidate in candidates
            if candidate.cost_per_accepted_usd is not None
        }
        ranked = sorted(routes, key=cost.__getitem__)
        reasons = [RANKED]
        if ranked == routes:
            reasons.append(UNCHANGED)
        return _Comparison(
            order=ranked, abstained=False, reasons=reasons, excluded=excluded, candidates=candidates
        )

    def order(
        self, task_class: str, eligible: Sequence[str], observations: Sequence[Observation]
    ) -> RecommendationResult:
        """Rank *eligible* by cost per accepted attempt, or abstain and return it unchanged.

        The returned order is always a permutation of *eligible*. An abstention reports every
        applicable reason from :data:`ABSTENTION_REASONS`, sorted; a proposal reports
        ``ranked-by-cost-per-accepted``, plus ``order-unchanged`` when it equals *eligible*.
        """
        # Imported here rather than at module level: evaluation is a heavy import.
        from pitwall.agents.evaluation import RecommendationResult

        comparison = self._compare(task_class, eligible, observations)
        return RecommendationResult(
            order=comparison.order, abstained=comparison.abstained, reasons=comparison.reasons
        )

    def explain(
        self, task_class: str, eligible: Sequence[str], observations: Sequence[Observation]
    ) -> dict[str, Any]:
        """The comparison behind :meth:`order`, as a JSON-ready mapping in a fixed key order.

        Every float is rounded to six places. ``configuredOrder`` and ``candidates`` follow
        *eligible*. ``excluded`` counts the observations that are no evidence for any eligible
        route: another task class, or a route outside *eligible*. A route outside *eligible*
        is counted there, but never ranked, returned or named.
        """
        comparison = self._compare(task_class, eligible, observations)
        return {
            "schemaVersion": SCHEMA_VERSION,
            "taskClass": task_class,
            "configuredOrder": list(eligible),
            "proposedOrder": comparison.order,
            "abstained": comparison.abstained,
            "reasons": comparison.reasons,
            "floor": self.floor,
            "maxAgeDays": self.max_age_days,
            "excluded": comparison.excluded,
            "candidates": [candidate.reported() for candidate in comparison.candidates],
            "note": NOTE,
        }
