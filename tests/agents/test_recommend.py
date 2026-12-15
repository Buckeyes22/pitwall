"""Observation-mode route recommendation (R22).

Every expectation is a known value. The only randomness is a seeded generator of permuted
inputs, which is checked for the contract that must hold on any input.
"""

from __future__ import annotations

import ast
import builtins
import dataclasses
import inspect
import io
import json
import os
import random
import socket
import subprocess
import sys
from collections.abc import Sequence
from datetime import datetime
from itertools import pairwise
from pathlib import Path
from typing import Any

import pytest

from pitwall.agents import recommend
from pitwall.agents.evaluation import Observation, RecommendationResult
from pitwall.agents.recommend import ABSTENTION_REASONS, ObservationRecommender

NOW = "2026-12-14T00:00:00Z"
THIRTY_DAYS_AGO = "2026-11-14T00:00:00Z"
THIRTY_DAYS_AND_ONE_MS_AGO = "2026-11-13T23:59:59.999Z"
FIVE_DAYS_AGO = "2026-12-09T00:00:00Z"
ONE_DAY_AGO = "2026-12-13T00:00:00Z"
SIX_WEEKS_AGO = "2026-11-01T00:00:00Z"
RANKED = "ranked-by-cost-per-accepted"
UNCHANGED = "order-unchanged"

EXPLAIN_KEYS = [
    "schemaVersion",
    "taskClass",
    "configuredOrder",
    "proposedOrder",
    "abstained",
    "reasons",
    "floor",
    "maxAgeDays",
    "excluded",
    "candidates",
    "note",
]
CANDIDATE_KEYS = [
    "route",
    "n",
    "stale",
    "identityChanged",
    "accepted",
    "firstAttemptAccepted",
    "firstAttemptRate",
    "firstAttemptWilson",
    "costPerAcceptedUsd",
    "unknownPrice",
    "medianElapsedMs",
]


# --- Builders -------------------------------------------------------------------------------


def seen(
    route: str,
    index: int = 0,
    *,
    task_class: str = "extraction",
    harness: str = "opencode",
    model: str = "fixture/a",
    accepted: bool = True,
    first_attempt: bool | None = None,
    cost: float | None = 0.01,
    recorded_at: str = NOW,
) -> Observation:
    """One observation with known defaults: fresh, accepted, one cent, ``100`` ms per index."""
    return Observation(
        task_class=task_class,
        route=route,
        harness=harness,
        model=model,
        accepted=accepted,
        first_attempt=accepted if first_attempt is None else first_attempt,
        cost_usd=cost,
        elapsed_ms=100 * (index + 1),
        recorded_at=recorded_at,
    )


def rows(
    route: str,
    count: int = 10,
    *,
    accepted: int | None = None,
    cost: float | None = 0.01,
    model: str = "fixture/a",
    harness: str = "opencode",
    recorded_at: str = NOW,
) -> list[Observation]:
    """``count`` rows of one route; the first ``accepted`` of them are accepted (default: all)."""
    passing = count if accepted is None else accepted
    return [
        seen(
            route,
            index,
            accepted=index < passing,
            cost=cost,
            model=model,
            harness=harness,
            recorded_at=recorded_at,
        )
        for index in range(count)
    ]


def reasons(
    recommender: ObservationRecommender,
    eligible: Sequence[str],
    observations: Sequence[Observation],
) -> list[str]:
    return list(recommender.order("extraction", eligible, observations).reasons)


def candidate(explained: dict[str, Any], route: str) -> dict[str, Any]:
    return next(item for item in explained["candidates"] if item["route"] == route)


def counts(explained: dict[str, Any], route: str) -> tuple[int, int, int]:
    """``(n, stale, identityChanged)`` of one candidate."""
    item = candidate(explained, route)
    return item["n"], item["stale"], item["identityChanged"]


# --- Eligibility and the proposal -----------------------------------------------------------


def test_order_ranks_eligible_routes_by_cost_per_accepted_attempt() -> None:
    observations = [
        *rows("a", accepted=5, cost=0.02),  # 0.2 over 5 accepted: 0.04 each
        *rows("b", cost=0.01),  # 0.1 over 10 accepted: 0.01 each
        *rows("c", accepted=2, cost=0.001),  # 0.01 over 2 accepted: 0.005 each
    ]
    recommender = ObservationRecommender()
    result = recommender.order("extraction", ["a", "b", "c"], observations)
    assert result == RecommendationResult(order=("c", "b", "a"), abstained=False, reasons=[RANKED])
    explained = recommender.explain("extraction", ["a", "b", "c"], observations)
    assert (explained["configuredOrder"], explained["proposedOrder"]) == (
        ["a", "b", "c"],
        ["c", "b", "a"],
    )
    assert [item["costPerAcceptedUsd"] for item in explained["candidates"]] == [
        0.04,
        0.01,
        0.005,
    ]


def test_a_candidate_reports_acceptance_first_attempt_rate_cost_and_time() -> None:
    observations = [
        seen("a", index, accepted=index < 5, first_attempt=index < 3, cost=0.02)
        for index in range(10)
    ]
    explained = ObservationRecommender().explain("extraction", ["a", "b"], observations)
    # The median is the nearest rank over the accepted rows only: 100 to 500 ms, the third.
    assert explained["candidates"][0] == {
        "route": "a",
        "n": 10,
        "stale": 0,
        "identityChanged": 0,
        "accepted": 5,
        "firstAttemptAccepted": 3,
        "firstAttemptRate": 0.3,
        "firstAttemptWilson": [0.107791, 0.603222],  # wilson(3, 10)
        "costPerAcceptedUsd": 0.04,  # every row's charge, 0.2, over 5 accepted
        "unknownPrice": False,
        "medianElapsedMs": 300,
    }
    # A route without observations has no evidence: no rate, no interval, no cost, no time.
    assert explained["candidates"][1] == {
        "route": "b",
        "n": 0,
        "stale": 0,
        "identityChanged": 0,
        "accepted": 0,
        "firstAttemptAccepted": 0,
        "firstAttemptRate": None,
        "firstAttemptWilson": None,
        "costPerAcceptedUsd": None,
        "unknownPrice": False,
        "medianElapsedMs": None,
    }


def test_a_route_outside_eligible_is_ignored_counted_and_never_named() -> None:
    # ``limited`` is the cheapest route by far. Account pressure is not quality: the caller's
    # hard-eligibility step removed it, so it is never a choice here.
    eligible = ["b", "c"]
    observations = [*rows("limited", cost=0.0001), *rows("b"), *rows("c", cost=0.02)]
    recommender = ObservationRecommender()
    result = recommender.order("extraction", eligible, observations)
    assert result == RecommendationResult(
        order=("b", "c"), abstained=False, reasons=[RANKED, UNCHANGED]
    )
    explained = recommender.explain("extraction", eligible, observations)
    assert explained["excluded"] == 10
    assert [item["route"] for item in explained["candidates"]] == ["b", "c"]
    assert "limited" not in json.dumps(explained)


def test_an_abstention_also_leaves_the_eligible_order_and_names_no_other_route() -> None:
    eligible = ["b"]
    observations = [*rows("limited"), *rows("b", count=3)]
    explained = ObservationRecommender().explain("extraction", eligible, observations)
    assert (explained["proposedOrder"], explained["reasons"], explained["excluded"]) == (
        ["b"],
        ["single-candidate", "sparse-evidence"],
        10,
    )
    assert "limited" not in json.dumps(explained)


def test_only_observations_of_the_same_task_class_are_evidence() -> None:
    observations = [seen("a", index, task_class="code-repair") for index in range(10)]
    recommender = ObservationRecommender()
    result = recommender.order("extraction", ["a", "b"], observations)
    assert result == RecommendationResult(
        order=("a", "b"), abstained=True, reasons=["no-acceptance", "sparse-evidence"]
    )
    explained = recommender.explain("extraction", ["a", "b"], observations)
    assert explained["excluded"] == 10
    assert counts(explained, "a") == (0, 0, 0)


def test_the_hypothetical_slot_drops_the_floor_and_the_age_limit() -> None:
    observations = [
        *rows("a", count=1, cost=0.05, recorded_at=FIVE_DAYS_AGO),
        *rows("b", count=1, cost=0.01, recorded_at=THIRTY_DAYS_AND_ONE_MS_AGO),
    ]
    # With the floor and the age limit the evidence is too thin and too old.
    assert reasons(ObservationRecommender(), ["a", "b"], observations) == [
        "no-acceptance",
        "sparse-evidence",
        "stale-evidence",
    ]
    # Without them one row of any age is enough to rank.
    hypothetical = ObservationRecommender(floor=0, max_age_days=None)
    assert hypothetical.order("extraction", ["a", "b"], observations) == RecommendationResult(
        order=("b", "a"), abstained=False, reasons=[RANKED]
    )
    explained = hypothetical.explain("extraction", ["a", "b"], observations)
    assert (explained["floor"], explained["maxAgeDays"]) == (0, None)
    assert [counts(explained, route) for route in ("a", "b")] == [(1, 0, 0), (1, 0, 0)]
    # Without the floor a route that has no evidence at all is still never ranked.
    assert reasons(hypothetical, ["a", "b", "c"], observations) == ["no-acceptance"]


# --- Abstention ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("reason", "eligible", "observations"),
    [
        ("single-candidate", ["a"], rows("a")),
        ("sparse-evidence", ["a", "b"], [*rows("a"), *rows("b", count=9)]),
        ("unknown-price", ["a", "b"], [*rows("a"), *rows("b", cost=None)]),
        ("no-acceptance", ["a", "b"], [*rows("a"), *rows("b", accepted=0)]),
    ],
)
def test_each_abstention_reason_on_its_own_leaves_the_eligible_order_as_it_is(
    reason: str, eligible: list[str], observations: list[Observation]
) -> None:
    recommender = ObservationRecommender()
    result = recommender.order("extraction", eligible, observations)
    assert result == RecommendationResult(order=tuple(eligible), abstained=True, reasons=[reason])
    explained = recommender.explain("extraction", eligible, observations)
    assert (explained["proposedOrder"], explained["abstained"], explained["reasons"]) == (
        eligible,
        True,
        [reason],
    )


def test_stale_evidence_is_reported_with_the_reason_it_always_brings_along() -> None:
    # A route whose rows are all stale has no fresh row either, so stale-evidence never comes
    # alone: with the floor the same route is also sparse, and without it nothing of it was
    # accepted.
    observations = [*rows("a", recorded_at=THIRTY_DAYS_AND_ONE_MS_AGO), *rows("b", cost=0.02)]
    assert reasons(ObservationRecommender(), ["a", "b"], observations) == [
        "no-acceptance",
        "sparse-evidence",
        "stale-evidence",
    ]
    without_floor = ObservationRecommender(floor=0, max_age_days=30)
    explained = without_floor.explain("extraction", ["a", "b"], observations)
    assert (explained["reasons"], counts(explained, "a")) == (
        ["no-acceptance", "stale-evidence"],
        (0, 10, 0),
    )


@pytest.mark.parametrize(
    ("eligible", "observations", "expected"),
    [
        (
            ["a"],
            [
                *rows("a", count=3, recorded_at=THIRTY_DAYS_AND_ONE_MS_AGO),
                *rows("a", count=9, accepted=0, cost=None),
            ],
            ["no-acceptance", "single-candidate", "sparse-evidence", "unknown-price"],
        ),
        (
            ["a", "b"],
            [
                *rows("a", count=3, recorded_at=THIRTY_DAYS_AND_ONE_MS_AGO),
                *rows("b"),
                seen("b", 10, cost=None),
            ],
            ["no-acceptance", "sparse-evidence", "stale-evidence", "unknown-price"],
        ),
        (
            ["a"],
            [*rows("a", count=3, recorded_at=THIRTY_DAYS_AND_ONE_MS_AGO)],
            ["no-acceptance", "single-candidate", "sparse-evidence", "stale-evidence"],
        ),
    ],
)
def test_every_applicable_reason_is_reported_once_in_order(
    eligible: list[str], observations: list[Observation], expected: list[str]
) -> None:
    # A route cannot have only stale rows and a fresh row of unknown charge at once, so at
    # most four of the five reasons apply together.
    recommender = ObservationRecommender()
    result = recommender.order("extraction", eligible, observations)
    assert result == RecommendationResult(
        order=tuple(eligible), abstained=True, reasons=tuple(expected)
    )
    assert recommender.explain("extraction", eligible, observations)["reasons"] == expected


def test_a_single_eligible_route_abstains_however_good_its_evidence() -> None:
    observations = [*rows("limited", cost=0.0001), *rows("a", cost=0.0001)]
    result = ObservationRecommender().order("extraction", ["a"], observations)
    assert result == RecommendationResult(
        order=("a",), abstained=True, reasons=["single-candidate"]
    )


def test_no_eligible_route_and_no_observations_abstain_without_inventing_an_order() -> None:
    recommender = ObservationRecommender()
    empty = recommender.order("extraction", [], rows("a"))
    assert empty == RecommendationResult(order=(), abstained=True, reasons=["single-candidate"])
    assert recommender.explain("extraction", [], rows("a"))["excluded"] == 10
    assert recommender.order("extraction", ["a", "b"], []) == RecommendationResult(
        order=("a", "b"), abstained=True, reasons=["no-acceptance", "sparse-evidence"]
    )


def test_the_floor_is_ten_fresh_rows_nine_abstain() -> None:
    other = rows("b", cost=0.02)
    ranked = ObservationRecommender().order("extraction", ["a", "b"], [*rows("a"), *other])
    assert (ranked.abstained, ranked.order) == (False, ("a", "b"))
    nine = rows("a")[:9]
    recommender = ObservationRecommender()
    abstained = recommender.order("extraction", ["a", "b"], [*nine, *other])
    assert abstained == RecommendationResult(
        order=("a", "b"), abstained=True, reasons=("sparse-evidence",)
    )
    assert counts(recommender.explain("extraction", ["a", "b"], [*nine, *other]), "a") == (
        9,
        0,
        0,
    )


def test_a_row_recorded_exactly_thirty_days_ago_is_fresh_one_ms_older_is_stale() -> None:
    other = rows("b", cost=0.02)

    def sample(last_recorded_at: str) -> list[Observation]:
        return [*rows("a")[:9], seen("a", 9, recorded_at=last_recorded_at), *other]

    recommender = ObservationRecommender()
    on_the_boundary = recommender.explain("extraction", ["a", "b"], sample(THIRTY_DAYS_AGO))
    assert (on_the_boundary["abstained"], on_the_boundary["proposedOrder"]) == (
        False,
        ["a", "b"],
    )
    assert counts(on_the_boundary, "a") == (10, 0, 0)
    past_it = recommender.explain("extraction", ["a", "b"], sample(THIRTY_DAYS_AND_ONE_MS_AGO))
    # Nine fresh rows are under the floor. The route still has fresh rows, so its evidence
    # is sparse but not all stale.
    assert (past_it["abstained"], past_it["reasons"]) == (True, ["sparse-evidence"])
    assert counts(past_it, "a") == (9, 1, 0)
    # With no age limit the row is fresh whenever it was recorded.
    no_limit = ObservationRecommender(max_age_days=None).explain(
        "extraction", ["a", "b"], sample(THIRTY_DAYS_AND_ONE_MS_AGO)
    )
    assert (no_limit["abstained"], no_limit["maxAgeDays"]) == (False, None)
    assert counts(no_limit, "a") == (10, 0, 0)


def test_an_age_window_is_measured_from_the_clock_the_recommender_was_given() -> None:
    observations = rows("a")  # recorded on the 14th of December
    # Twenty days later the rows are still fresh.
    later = ObservationRecommender(now="2027-01-03T00:00:00Z")
    assert reasons(later, ["a", "b"], observations) == ["no-acceptance", "sparse-evidence"]
    # Thirty-one days later they are stale. The second route has no rows at all, so it is
    # sparse but not stale.
    much_later = ObservationRecommender(now="2027-01-14T00:00:00Z")
    explained = much_later.explain("extraction", ["a", "b"], observations)
    assert explained["reasons"] == ["no-acceptance", "sparse-evidence", "stale-evidence"]
    assert [counts(explained, route) for route in ("a", "b")] == [(0, 10, 0), (0, 0, 0)]


def test_a_model_or_harness_change_starts_a_new_sample() -> None:
    old = rows("a", model="fixture/old", recorded_at=FIVE_DAYS_AGO, cost=0.001)
    new = rows("a", count=3, accepted=0, model="fixture/new", recorded_at=ONE_DAY_AGO, cost=0.02)
    recommender = ObservationRecommender()
    for observations in ([*old, *new], [*new, *old]):  # the input order is not the clock
        explained = recommender.explain("extraction", ["a", "b"], observations)
        assert explained["candidates"][0] == {
            "route": "a",
            "n": 3,
            "stale": 0,
            "identityChanged": 10,
            "accepted": 0,
            "firstAttemptAccepted": 0,
            "firstAttemptRate": 0.0,
            "firstAttemptWilson": [0.0, 0.561497],  # wilson(0, 3)
            "costPerAcceptedUsd": None,
            "unknownPrice": False,
            "medianElapsedMs": None,
        }
        assert (explained["abstained"], explained["reasons"]) == (
            True,
            ["no-acceptance", "sparse-evidence"],
        )
    # A harness change is the same kind of change.
    reharnessed = rows("a", count=3, accepted=0, harness="codex", recorded_at=ONE_DAY_AGO)
    explained = recommender.explain("extraction", ["a", "b"], [*old, *reharnessed])
    assert counts(explained, "a") == (3, 0, 10)


def test_the_identity_is_that_of_the_most_recent_row_and_a_tie_keeps_the_later_one() -> None:
    old = rows("a", model="fixture/old", cost=0.001)
    new = rows("a", count=3, accepted=0, model="fixture/new", cost=0.02)
    recommender = ObservationRecommender()
    # Every row carries the same time, so the later row in the input is the most recent.
    later_is_new = recommender.explain("extraction", ["a"], [*old, *new])
    assert (counts(later_is_new, "a"), later_is_new["reasons"]) == (
        (3, 0, 10),
        ["no-acceptance", "single-candidate", "sparse-evidence"],
    )
    later_is_old = recommender.explain("extraction", ["a"], [*new, *old])
    assert counts(later_is_old, "a") == (10, 0, 3)


def test_an_unknown_charge_abstains_and_is_never_read_as_zero() -> None:
    priced = rows("a", cost=0.5)  # expensive, but known
    unknown = [*rows("b", cost=0.001)[:9], seen("b", 9, cost=None)]
    for recommender in (ObservationRecommender(), ObservationRecommender(0, None)):
        assert recommender.order("extraction", ["a", "b"], [*priced, *unknown]) == (
            RecommendationResult(order=("a", "b"), abstained=True, reasons=("unknown-price",))
        )
    explained = ObservationRecommender().explain("extraction", ["a", "b"], [*priced, *unknown])
    assert (candidate(explained, "b")["costPerAcceptedUsd"], explained["proposedOrder"]) == (
        None,
        ["a", "b"],
    )
    assert [
        (item["route"], item["costPerAcceptedUsd"], item["unknownPrice"])
        for item in explained["candidates"]
    ] == [("a", 0.5, False), ("b", None, True)]
    # An unknown charge outside the fresh sample is no reason: not in a stale row, not in a
    # row of a previous identity, and not in a row of a route outside ``eligible``.
    outside = [
        seen("b", cost=None, recorded_at=SIX_WEEKS_AGO),
        seen("b", cost=None, model="fixture/old", recorded_at=ONE_DAY_AGO),
        seen("limited", cost=None),
    ]
    fresh = rows("b", cost=0.001)
    assert ObservationRecommender().order(
        "extraction", ["a", "b"], [*priced, *fresh, *outside]
    ) == (RecommendationResult(order=("b", "a"), abstained=False, reasons=(RANKED,)))
    # A free route is a known price, not an unknown one.
    free = rows("b", cost=0.0)
    explained = ObservationRecommender().explain("extraction", ["a", "b"], [*priced, *free])
    assert (explained["proposedOrder"], candidate(explained, "b")["costPerAcceptedUsd"]) == (
        ["b", "a"],
        0.0,
    )


# --- Ties ----------------------------------------------------------------------------------


def test_equal_cost_per_accepted_keeps_the_configured_order() -> None:
    by_route = {
        "a": rows("a", accepted=5, cost=0.01),  # 0.02 per accepted
        "b": rows("b", cost=0.02),  # 0.02 per accepted
        "c": rows("c", cost=0.01),  # 0.01 per accepted
    }
    for configured, expected in (
        (["a", "b", "c"], ["c", "a", "b"]),
        (["b", "a", "c"], ["c", "b", "a"]),
        (["c", "a", "b"], ["c", "a", "b"]),
        (["c", "b", "a"], ["c", "b", "a"]),
    ):
        observations = [row for route in configured for row in by_route[route]]
        result = ObservationRecommender().order("extraction", configured, observations)
        expected_reasons = [RANKED, *([UNCHANGED] if expected == configured else [])]
        assert result == RecommendationResult(
            order=tuple(expected), abstained=False, reasons=tuple(expected_reasons)
        ), configured


def test_a_cost_difference_below_a_micro_dollar_is_a_tie_the_report_can_explain() -> None:
    # 0.0123451 and 0.0123452 both report as 0.012345, so they rank as equal and the
    # configured order stands: the report never shows an order its numbers cannot explain.
    observations = [
        *rows("a", accepted=1, cost=0.00123451),
        *rows("b", accepted=1, cost=0.00123452),
    ]
    explained = ObservationRecommender().explain("extraction", ["b", "a"], observations)
    assert (explained["proposedOrder"], explained["reasons"]) == (
        ["b", "a"],
        [RANKED, UNCHANGED],
    )
    assert [item["costPerAcceptedUsd"] for item in explained["candidates"]] == [
        0.012345,
        0.012345,
    ]


def test_equal_evidence_ranks_nothing_and_says_so() -> None:
    observations = [*rows("a"), *rows("b"), *rows("c")]
    result = ObservationRecommender().order("extraction", ["a", "b", "c"], observations)
    assert result == RecommendationResult(
        order=("a", "b", "c"), abstained=False, reasons=(RANKED, UNCHANGED)
    )


# --- explain -------------------------------------------------------------------------------


def test_explain_is_json_serializable_stable_and_has_a_fixed_key_order() -> None:
    # Route a: 7 rows, 5 accepted, 1 accepted on the first attempt. Its rate (1/7), cost
    # (7 x 1/3 over 5) and Wilson bounds all need rounding to six places.
    observations = [
        *(
            seen("a", index, accepted=index < 5, first_attempt=index < 1, cost=1 / 3)
            for index in range(7)
        ),
        seen("b", 0, recorded_at=THIRTY_DAYS_AND_ONE_MS_AGO),  # stale
        seen("limited"),  # not eligible
        seen("b", 1, task_class="code-repair"),  # another class
    ]
    recommender = ObservationRecommender(floor=4, max_age_days=30)
    first = recommender.explain("extraction", ["b", "a"], observations)
    second = recommender.explain("extraction", ["b", "a"], observations)
    assert json.dumps(first, allow_nan=False) == json.dumps(second, allow_nan=False)
    assert list(first) == EXPLAIN_KEYS
    assert [list(item) for item in first["candidates"]] == [CANDIDATE_KEYS, CANDIDATE_KEYS]
    assert (first["schemaVersion"], first["taskClass"], first["note"]) == (
        1,
        "extraction",
        "observation only: routing is unchanged",
    )
    assert (first["floor"], first["maxAgeDays"], first["excluded"]) == (4, 30, 2)
    assert (first["configuredOrder"], first["proposedOrder"], first["reasons"]) == (
        ["b", "a"],
        ["b", "a"],
        ["no-acceptance", "sparse-evidence", "stale-evidence"],
    )
    assert candidate(first, "a") == {
        "route": "a",
        "n": 7,
        "stale": 0,
        "identityChanged": 0,
        "accepted": 5,
        "firstAttemptAccepted": 1,
        "firstAttemptRate": 0.142857,  # 1/7
        "firstAttemptWilson": [0.02568, 0.513128],  # wilson(1, 7)
        "costPerAcceptedUsd": 0.466667,  # 2 1/3 over 5 accepted
        "unknownPrice": False,
        "medianElapsedMs": 300,
    }
    rounded = [0.142857, 0.02568, 0.513128, 0.466667]

    def walk(value: Any) -> None:
        # Every float is rounded to six places and none is a negative zero.
        if isinstance(value, float):
            assert value == round(value, 6) and str(value)[0] != "-"
            assert value in rounded, value
        elif isinstance(value, dict):
            for item in value.values():
                walk(item)
        elif isinstance(value, list):
            for item in value:
                walk(item)

    walk(first)
    # Each call builds its own mapping: what the caller does with one does not touch the next.
    first["reasons"].append("edited")
    first["candidates"].clear()
    first["proposedOrder"].reverse()
    assert recommender.explain("extraction", ["b", "a"], observations) == second


def test_explain_is_the_comparison_order_used() -> None:
    observations = [*rows("a", accepted=5, cost=0.02), *rows("b"), *rows("c", accepted=2)]
    recommender = ObservationRecommender()
    result = recommender.order("extraction", ["a", "b", "c"], observations)
    explained = recommender.explain("extraction", ["a", "b", "c"], observations)
    assert (explained["proposedOrder"], explained["abstained"], explained["reasons"]) == (
        list(result.order),
        result.abstained,
        list(result.reasons),
    )
    # The order follows the reported costs, ascending.
    by_route = {item["route"]: item["costPerAcceptedUsd"] for item in explained["candidates"]}
    assert by_route == {"a": 0.04, "b": 0.01, "c": 0.05}
    assert [by_route[route] for route in explained["proposedOrder"]] == [0.01, 0.04, 0.05]


def test_the_result_does_not_depend_on_the_order_of_the_observations() -> None:
    observations = [
        *rows("a", accepted=5, cost=0.02),
        *rows("b", recorded_at=FIVE_DAYS_AGO),
        seen("c", 0, recorded_at=THIRTY_DAYS_AND_ONE_MS_AGO),
        seen("c", 1, cost=None, model="fixture/new", recorded_at=ONE_DAY_AGO),
        seen("limited", 2),
        seen("a", 3, task_class="code-repair"),
    ]
    shuffled = list(observations)
    random.Random(7).shuffle(shuffled)
    assert shuffled != observations
    recommender = ObservationRecommender()
    for eligible in (["a", "b", "c"], ["c", "b", "a", "limited"]):
        assert recommender.explain("extraction", eligible, shuffled) == recommender.explain(
            "extraction", eligible, observations
        )
        assert recommender.order("extraction", eligible, shuffled) == recommender.order(
            "extraction", eligible, observations
        )


# --- The contract on any input -------------------------------------------------------------


ROUTES = ("route-a", "route-b", "route-c", "route-d", "route-e", "route-f")
HARNESSES = ("opencode", "codex")
MODELS = ("fixture/a", "fixture/b")
CLASSES = ("extraction", "code-repair")
STAMPS = (
    NOW,
    "2026-11-15T00:00:00Z",  # 29 days before the clock
    THIRTY_DAYS_AGO,
    THIRTY_DAYS_AND_ONE_MS_AGO,
    "2026-10-01T00:00:00Z",
    "2026-12-01T00:00:00",  # no offset: read as UTC
    "2026-12-01T01:00:00+01:00",  # the same moment with an offset
)
PRICES = (0.0, 0.001, 0.01, 0.25, 0.3333333333)
COSTS: tuple[float | None, ...] = (None, *PRICES)


def random_input(rng: random.Random) -> tuple[list[str], list[Observation]]:
    """A random eligible list in a random order, and random observations around it.

    Each route of the pool draws one profile (an identity, a time, an outcome and whether its
    charges are known) and a history of up to 26 rows from it, with a tenth of the rows
    drifting to another class, identity, time, outcome or price. Some routes then gather
    rankable evidence and others stale, superseded or unknown rows.
    """
    pool = list(ROUTES)
    rng.shuffle(pool)
    eligible = pool[: rng.randint(0, 4)]
    observations: list[Observation] = []
    for route in pool:
        harness, model = rng.choice(HARNESSES), rng.choice(MODELS)
        stamp = rng.choice(STAMPS)
        accepted, known_price = rng.random() < 0.85, rng.random() < 0.85
        for _ in range(rng.randint(0, 26)):
            drifted = rng.random() < 0.1
            observations.append(
                Observation(
                    task_class=rng.choice(CLASSES) if drifted else "extraction",
                    route=route,
                    harness=rng.choice(HARNESSES) if drifted else harness,
                    model=rng.choice(MODELS) if drifted else model,
                    accepted=rng.random() < 0.5 if drifted else accepted,
                    first_attempt=rng.random() < 0.7,
                    cost_usd=rng.choice(COSTS)
                    if drifted or not known_price
                    else rng.choice(PRICES),
                    elapsed_ms=rng.randint(0, 5000),
                    recorded_at=rng.choice(STAMPS) if drifted else stamp,
                )
            )
    return eligible, observations


SLOTS = {
    "recommendation": ObservationRecommender(),
    "floor-3": ObservationRecommender(floor=3),
    "hypothetical": ObservationRecommender(floor=0, max_age_days=None),
}


def test_on_any_input_the_recommender_only_permutes_the_eligible_routes() -> None:
    rng = random.Random(20261214)
    cases = proposals = abstentions = 0
    while cases < 200:
        eligible, observations = random_input(rng)
        outside = [route for route in ROUTES if route not in eligible]
        position = {route: index for index, route in enumerate(eligible)}
        for name, recommender in SLOTS.items():
            result = recommender.order("extraction", eligible, observations)
            explained = recommender.explain("extraction", eligible, observations)
            text = json.dumps(explained, allow_nan=False)
            # The order is a permutation of ``eligible``, and of nothing else.
            assert sorted(result.order) == sorted(eligible), (name, eligible, result)
            assert explained["configuredOrder"] == eligible
            assert explained["proposedOrder"] == list(result.order)
            assert (explained["abstained"], explained["reasons"]) == (
                result.abstained,
                list(result.reasons),
            )
            assert [item["route"] for item in explained["candidates"]] == eligible
            for route in outside:
                assert route not in text, (name, route, text)
            # The same input gives the same answer again.
            assert recommender.order("extraction", eligible, observations) == result
            # Every observation is accounted for exactly once.
            counted = explained["excluded"] + sum(
                item["n"] + item["stale"] + item["identityChanged"]
                for item in explained["candidates"]
            )
            assert counted == len(observations)
            if result.abstained:
                abstentions += 1
                assert list(result.order) == eligible
                assert result.reasons
                assert list(result.reasons) == sorted(set(result.reasons))
                assert set(result.reasons) <= set(ABSTENTION_REASONS)
                continue
            proposals += 1
            assert result.reasons[0] == RANKED
            changed = list(result.order) != eligible
            assert list(result.reasons[1:]) == ([UNCHANGED] if not changed else [])
            by_route = {
                item["route"]: item["costPerAcceptedUsd"] for item in explained["candidates"]
            }
            assert all(cost is not None for cost in by_route.values())
            # Costs ascend, and equal costs keep the configured order.
            for earlier, later in pairwise(result.order):
                assert by_route[earlier] < by_route[later] or position[earlier] < position[later]
        cases += 1
    # Both outcomes were reached under the seeded inputs, so both were held to the contract.
    assert (cases, proposals, abstentions) == (200, 57, 543)


def test_every_reason_code_was_reached_by_the_random_inputs() -> None:
    rng = random.Random(20261214)
    reached: set[str] = set()
    for _ in range(200):
        eligible, observations = random_input(rng)
        for recommender in SLOTS.values():
            reached |= set(recommender.order("extraction", eligible, observations).reasons)
    assert reached == {*ABSTENTION_REASONS, RANKED, UNCHANGED}


# --- Refusals, purity and weight -----------------------------------------------------------


@pytest.mark.parametrize("value", ["yesterday", "", "2026-13-01T00:00:00Z"])
def test_an_unreadable_time_is_refused_and_never_guessed(value: str) -> None:
    with pytest.raises(ValueError, match="now must be an ISO-8601 time"):
        ObservationRecommender(now=value)
    observations = [*rows("a"), *rows("b"), seen("c", recorded_at=value)]
    with pytest.raises(ValueError, match="recorded_at of observation 20"):
        ObservationRecommender().order("extraction", ["a", "b", "c"], observations)
    with pytest.raises(ValueError, match="recorded_at"):
        ObservationRecommender().explain("extraction", ["a", "b", "c"], observations)
    # A row that is ignored anyway, because its route is not eligible, need not be readable.
    assert ObservationRecommender().order("extraction", ["a", "b"], observations).abstained is False


def test_the_constructor_takes_evidence_and_a_clock_and_no_usage_or_quota_input() -> None:
    parameters = inspect.signature(ObservationRecommender).parameters
    assert [(name, parameter.default) for name, parameter in parameters.items()] == [
        ("floor", 10),
        ("max_age_days", 30),
        ("now", "2026-12-14T00:00:00Z"),
    ]
    default = ObservationRecommender()
    assert (default.floor, default.max_age_days, default.now) == (10, 30, NOW)
    assert list(inspect.signature(ObservationRecommender.order).parameters) == [
        "self",
        "task_class",
        "eligible",
        "observations",
    ]


def test_order_and_explain_open_no_socket_or_file_and_read_no_clock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError(f"the recommender reached outside its arguments: {args}")

    class NoClock(datetime):
        @classmethod
        def now(cls, tz: object = None) -> None:
            refuse("datetime.now")

        @classmethod
        def utcnow(cls) -> None:
            refuse("datetime.utcnow")

    monkeypatch.setattr(recommend, "datetime", NoClock)
    monkeypatch.setattr(io, "open", refuse)
    monkeypatch.setattr(builtins, "open", refuse)
    monkeypatch.setattr(os, "open", refuse)
    monkeypatch.setattr(socket, "socket", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    # The guards are live.
    assert (io.open, os.open, socket.socket) == (refuse, refuse, refuse)
    observations = [*rows("a"), *rows("b", accepted=5, cost=0.001)]  # b: 0.002 per accepted
    recommender = ObservationRecommender()
    assert recommender.order("extraction", ["a", "b"], observations).order == ("b", "a")
    assert recommender.explain("extraction", ["a", "b"], observations)["proposedOrder"] == [
        "b",
        "a",
    ]


def test_import_pulls_in_nothing_outside_the_standard_library_and_pitwall_agents() -> None:
    code = (
        "import json, sys\n"
        "import pitwall.agents.recommend\n"
        "stdlib = sys.stdlib_module_names\n"
        "loaded = sorted(name for name in sys.modules if name.partition('.')[0] not in stdlib)\n"
        "print(json.dumps(loaded))\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    )
    loaded = json.loads(result.stdout)
    assert [name for name in loaded if not name.startswith("pitwall.agents")] == [
        "__main__",
        "pitwall",
    ]
    assert (
        "pitwall.agents.evaluation" not in loaded
    )  # never imported: its two types are defined here
    assert "pitwall.agents.outcome_stats" in loaded and "pitwall.agents.recommend" in loaded


def test_module_imports_only_the_standard_library_and_three_agent_modules() -> None:
    source = Path(recommend.__file__).read_text(encoding="utf-8")
    imported: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, f"relative import: {ast.unparse(node)}"
            imported.update(f"{node.module}.{alias.name}" for alias in node.names)
    stdlib = sys.stdlib_module_names
    # ``outcome_stats`` is imported with the module; the label store and the state root are
    # imported by the two functions that read the store, so the recommender stays light.
    assert sorted(name for name in imported if name.partition(".")[0] not in stdlib) == [
        "pitwall.agents.outcome_labels",
        "pitwall.agents.outcome_stats",
        "pitwall.agents.paths.state_root",
    ]


# --- The types ``evaluation`` re-exports (R22-B) --------------------------------------------


def test_the_evaluation_re_exports_the_types_that_live_in_recommend() -> None:
    from pitwall.agents import evaluation

    assert evaluation.Observation is Observation is recommend.Observation
    assert evaluation.RecommendationResult is recommend.RecommendationResult
    assert {"Observation", "RecommendationResult"} <= set(evaluation.__all__)
    assert [field.name for field in dataclasses.fields(Observation)] == [
        "task_class",
        "route",
        "harness",
        "model",
        "accepted",
        "first_attempt",
        "cost_usd",
        "elapsed_ms",
        "recorded_at",
    ]


def test_no_call_of_the_recommender_loads_the_evaluation_module() -> None:
    code = (
        "import json, sys\n"
        "from pitwall.agents import recommend\n"
        "rows = [recommend.Observation(\n"
        "    'extraction', 'a', 'opencode', 'fixture/a', True, True, 0.01, 10, '2026-12-14T00:00:00Z'\n"
        ")]\n"
        "recommender = recommend.ObservationRecommender()\n"
        "recommender.order('extraction', ['a', 'b'], rows)\n"
        "recommender.explain('extraction', ['a', 'b'], rows)\n"
        "print(json.dumps('pitwall.agents.evaluation' in sys.modules))\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    )
    assert json.loads(result.stdout) is False
