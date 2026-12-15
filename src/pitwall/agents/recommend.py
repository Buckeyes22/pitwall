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
clock, no global random state.

Observation mode (R22-B) records what the recommender would have chosen next to what routing
actually did, and never changes routing. :func:`load_observations` reads the outcome label
store, :func:`observe` builds the record on :meth:`ObservationRecommender.explain`, and
:func:`observe_trace` adapts a routing trace for it. Hard eligibility is applied before the
call: only a route in ``eligible`` can be proposed. The record is hypothetical and carries
measured evidence only: it never projects an acceptance or a saving.

Importing the module loads only the standard library and ``outcome_stats``. ``Observation``
and ``RecommendationResult`` are defined here and re-exported by ``evaluation``, which is a
heavy import of this module; nothing here imports ``evaluation``, and the label store is
imported by the two functions that read it.
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from pitwall.agents import outcome_stats

__all__ = [
    "ABSTENTION_REASONS",
    "DEFAULT_TASK_CLASS",
    "MODE",
    "Observation",
    "ObservationRecommender",
    "RecommendationResult",
    "SCHEMA_VERSION",
    "TaskClass",
    "load_observations",
    "observe",
    "observe_trace",
    "task_class_from",
]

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

#: The observation record's mode: it records a hypothetical choice and changes nothing.
MODE = "observe"
#: The task class an observation falls back to when none was named or the name is not a class.
DEFAULT_TASK_CLASS = "other"
#: Where the task class of an observation came from.
TASK_CLASS_SOURCES = ("env", "cli", "default", "invalid")
#: The statuses of a label in the current view that become observations; ``verified`` is the
#: only one that counts as accepted.
COUNTED_STATUSES = ("verified", "rejected", "reversed")
#: The availability reason of a configured route the caller named without a reason.
UNAVAILABLE = "ineligible"


@dataclass(frozen=True)
class Observation:
    """One route's scored attempt on one task of a class: the evidence the recommender ranks.

    ``route`` is the identity the evidence is joined by, ``cost_usd`` is ``None`` when the
    charge is unknown, and ``recorded_at`` is the ISO-8601 time the evidence was recorded.
    """

    task_class: str
    route: str
    harness: str
    model: str
    accepted: bool
    first_attempt: bool
    cost_usd: float | None
    elapsed_ms: int
    recorded_at: str


@dataclass(frozen=True)
class RecommendationResult:
    """A recommender's answer: an order, whether it abstained, and the reasons."""

    order: Sequence[str]
    abstained: bool
    reasons: Sequence[str]

    def __post_init__(self) -> None:
        object.__setattr__(self, "order", tuple(self.order))
        object.__setattr__(self, "reasons", tuple(self.reasons))


@dataclass(frozen=True)
class TaskClass:
    """The task class an observation reads evidence for, and where its name came from."""

    name: str
    source: str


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


# --- Observation mode (R22-B) ----------------------------------------------------------------


def task_class_from(value: str | None, *, argument: str | None = None) -> TaskClass:
    """The task class an observation reads evidence for, and where its name came from.

    ``argument`` is the class named on the command line and ``value`` the one in the
    environment; the command line wins. A name is checked against the task classes of the
    outcome label store: one that is not a class falls back to ``other`` and is recorded as
    ``invalid``. No name at all is ``other`` too, recorded as ``default``.
    """

    from pitwall.agents import outcome_labels  # imported here: this module stays light

    for name, source in ((argument, "cli"), (value, "env")):
        if not name:
            continue
        if name in outcome_labels.TASK_CLASSES:
            return TaskClass(name, source)
        return TaskClass(DEFAULT_TASK_CLASS, "invalid")
    return TaskClass(DEFAULT_TASK_CLASS, "default")


def _clock(now: str | datetime | None) -> str:
    """The ISO-8601 clock every age is measured from: the given one, else the current UTC time.

    A string must be an ISO-8601 time and is refused here, so a bad clock fails before the
    store is read.
    """

    moment = (
        datetime.now(UTC) if now is None else _moment(now, "now") if isinstance(now, str) else now
    )
    utc = moment if moment.tzinfo is not None else moment.replace(tzinfo=UTC)
    return utc.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _run_measures(run: Path) -> tuple[float | None, int]:
    """The bound run's charge and wall-clock milliseconds; an unreadable value stays unknown."""

    try:
        document = json.loads((run / "result.json").read_bytes())
    except OSError, ValueError:
        return None, 0
    if not isinstance(document, dict):
        return None, 0
    usage = document.get("usage")
    cost = usage.get("costUsd") if isinstance(usage, dict) else None
    wall_ms = document.get("wallMs")
    return (
        # An unknown charge is never read as zero.
        (
            float(cost)
            if isinstance(cost, int | float)
            and not isinstance(cost, bool)
            and math.isfinite(cost)
            and cost >= 0
            else None
        ),
        wall_ms if type(wall_ms) is int and wall_ms >= 0 else 0,
    )


def load_observations(
    env: Mapping[str, str], *, now: str | datetime | None = None
) -> list[Observation]:
    """The recommender's evidence from the outcome label store. Nothing is written.

    Each label that counts in the store's current view becomes one observation: a
    ``verified`` label is an accepted attempt; a ``rejected`` or ``reversed`` one is not
    accepted. An ``unresolved``, ``accepted-unaudited`` or ``invalid`` label is no evidence
    and is skipped. An observation joins the charge of the label's bound run (``result.json``
    ``usage.costUsd``; an unknown charge stays unknown) and its wall-clock milliseconds. Its
    route is the label's ``route.spec``, or ``<requestedModel>@<harness>`` when the dispatch
    used no route. ``first_attempt`` is set for an accepted standalone dispatch or first
    attempt.

    A missing store gives an empty list and no directory is created. ``now`` is the clock the
    caller measures age from; it is only validated here, because age is the recommender's
    measure and not a reason to hide evidence.
    """

    _clock(now)
    from pitwall.agents import outcome_labels
    from pitwall.agents.paths import state_root

    runs = state_root(env) / "runs"
    observations: list[Observation] = []
    for entry in outcome_labels.current_view(env)["outcomes"]:
        status = entry["status"]
        if status not in COUNTED_STATUSES:
            continue
        route = entry["route"]
        spec = route.get("spec") if isinstance(route, dict) else None
        harness = str(entry["harness"])
        requested = str(entry["requestedModel"])
        accepted = status == "verified"
        cost_usd, elapsed_ms = _run_measures(runs / str(entry["dispatchId"]))
        observations.append(
            Observation(
                task_class=str(entry["taskClass"]),
                route=str(spec) if spec else f"{requested}@{harness}",
                harness=harness,
                model=str(entry["reportedModel"] or requested),
                accepted=accepted,
                first_attempt=accepted and entry["attempt"] in (None, 1),
                cost_usd=cost_usd,
                elapsed_ms=elapsed_ms,
                recorded_at=str(entry["recordedAt"]),
            )
        )
    return observations


def _name(route: str, names: Mapping[str, str] | None) -> str:
    return names.get(route, route) if names is not None else route


def observe(
    env: Mapping[str, str],
    *,
    configured: Sequence[str],
    eligible: Sequence[str],
    chosen: str | None,
    task_class: TaskClass,
    now: str | datetime | None = None,
    availability: Mapping[str, Sequence[str]] | None = None,
    names: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """The observation record: what the recommender would choose first, beside what was chosen.

    ``configured`` lists every candidate in configured order and ``eligible`` the ones that
    passed hard eligibility. The proposal is therefore a permutation of ``eligible`` and can
    never name another route. ``chosen`` is the route that actually ran, or ``None`` when
    none did; ``wouldDiffer`` is ``True`` when the proposal has a first route and it is not
    ``chosen``, including when the recommender abstained and the configured order stands.

    ``availability`` gives each configured route's skip reasons as the routing trace recorded
    them, so a limit, a rest or a policy refusal is reported as availability and never as
    quality; a route outside ``eligible`` that has no recorded reason is ``ineligible``.
    ``names`` maps a route to the name it is recorded under, which is how the trace redacts
    it: identities are compared, names are recorded.

    The record is :meth:`ObservationRecommender.explain` over the eligible routes, with the
    store's evidence for ``task_class``, plus the mode, the source of the task class, the
    eligible routes, the availability, ``chosen`` and ``wouldDiffer``. It carries measured
    evidence only: it never projects an acceptance, a cost or a saving. An abstention reports
    every reason that applies and leaves ``eligible`` as it is.
    """

    routes = list(dict.fromkeys(configured))
    allowed = set(eligible)
    ordered = [route for route in routes if route in allowed]
    skipped = availability or {}
    explained = ObservationRecommender(now=_clock(now)).explain(
        task_class.name, ordered, load_observations(env, now=now)
    )
    proposal = explained["proposedOrder"]
    available = {
        route: [
            *[str(reason) for reason in skipped.get(route, [])],
            *([] if route in allowed or route in skipped else [UNAVAILABLE]),
        ]
        for route in routes
    }
    return {
        "schemaVersion": explained["schemaVersion"],
        "mode": MODE,
        "hypothetical": True,
        "taskClass": explained["taskClass"],
        "taskClassSource": task_class.source,
        "configuredOrder": [_name(route, names) for route in explained["configuredOrder"]],
        "eligible": [_name(route, names) for route in ordered],
        "proposedOrder": [_name(route, names) for route in proposal],
        "abstained": explained["abstained"],
        "reasons": list(explained["reasons"]),
        "floor": explained["floor"],
        "maxAgeDays": explained["maxAgeDays"],
        "excluded": explained["excluded"],
        "candidates": [
            {**candidate, "route": _name(candidate["route"], names)}
            for candidate in explained["candidates"]
        ],
        "availability": {_name(route, names): reasons for route, reasons in available.items()},
        "chosen": None if chosen is None else _name(chosen, names),
        "wouldDiffer": bool(proposal) and chosen is not None and proposal[0] != chosen,
        "note": explained["note"],
    }


def observe_trace(
    env: Mapping[str, str],
    *,
    trace: Mapping[str, Any],
    specs: Sequence[str],
    chosen: str | None,
    task_class: TaskClass,
    now: str | datetime | None = None,
) -> dict[str, Any]:
    """:func:`observe` for a routing trace. ``specs`` names the trace's candidates, in order.

    A candidate is eligible when the trace did not skip it, and its skip reasons are its
    availability, so what policy, rest or cooldown removed can never be proposed. ``specs``
    and ``chosen`` are the route identities that join the label store; the record names each
    route as the trace does, and so stays exactly as redacted as the rest of the decision
    record. ``chosen`` is the identity of the member that actually ran, or ``None``.
    """

    candidates = [item for item in trace.get("candidates") or () if isinstance(item, Mapping)]
    if len(candidates) != len(specs) or len(set(specs)) != len(specs):
        raise ValueError(
            f"a trace with {len(candidates)} candidates cannot describe {len(specs)} routes"
        )
    names: dict[str, str] = {}
    availability: dict[str, list[str]] = {}
    eligible: list[str] = []
    for position, (spec, candidate) in enumerate(zip(specs, candidates, strict=True), 1):
        if candidate.get("position") != position:
            raise ValueError(f"candidate {position} of the trace is not at position {position}")
        names[spec] = str(candidate.get("route") or spec)
        availability[spec] = [str(reason) for reason in candidate.get("skipReasons") or ()]
        if candidate.get("eligible") is True:
            eligible.append(spec)
    return observe(
        env,
        configured=specs,
        eligible=eligible,
        chosen=chosen,
        task_class=task_class,
        now=now,
        availability=availability,
        names=names,
    )
