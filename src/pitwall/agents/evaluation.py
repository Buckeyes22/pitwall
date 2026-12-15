"""Offline routing evaluation over fixture suite v1 (evaluation protocol v1, R21).

:func:`load_suite` reads a fixture suite and refuses any file that does not match the frozen
schema, hash and split rules. :func:`score` applies a case's rubric to a recorded attempt with
text, ``ast`` and ``difflib`` checks that never execute fixture content. :func:`simulate`
replays the frozen per-case routing rules for one order, and :func:`evaluate` compares the
policies on the held-out split with the paired statistics from ``outcome_stats``.

Nothing here opens a socket, launches a process or reads state from the host. The recorded
responses are synthetic and hand-authored: they say nothing about any real model.
"""

from __future__ import annotations

import ast
import dataclasses
import difflib
import hashlib
import json
import math
import os
import re
import sys
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from pitwall.agents import outcome_stats, policy, recommend, route_explain

# Defined in ``recommend`` (R22-B) and re-exported under the names this module has always
# used: a dispatch in observation mode builds observations without importing this module.
Observation = recommend.Observation
RecommendationResult = recommend.RecommendationResult

__all__ = [
    "CLAIMS",
    "PROTOCOL_VERSION",
    "RECORDED_AT",
    "SCHEMA_VERSION",
    "TASK_CLASSES",
    "AbstainRubric",
    "Attempt",
    "Case",
    "CaseResult",
    "ConfiguredOrder",
    "EditRubric",
    "EvaluationError",
    "FindingsRubric",
    "JsonRubric",
    "Launch",
    "Observation",
    "PatternsRubric",
    "RecommendationResult",
    "Recommender",
    "Route",
    "Step",
    "StepsRubric",
    "Suite",
    "ToolCall",
    "ToolsRubric",
    "default_recommenders",
    "eligible_routes",
    "evaluate",
    "load_suite",
    "main",
    "observations_from_tuning",
    "render_markdown",
    "score",
    "simulate",
]

SCHEMA_VERSION = 1
PROTOCOL_VERSION = 1
CLAIMS = "none — synthetic fixtures"
RECORDED_AT = "2026-12-14T00:00:00Z"
TASK_CLASSES = (
    "code-repair",
    "review-planted-defect",
    "extraction",
    "constrained-edit",
    "tool-use",
    "ambiguous",
    "multi-step",
    "impossible",
)
DIFFICULTIES = ("low", "medium", "high")
OUTCOMES = ("answer", "failed", "timeout", "abstained")
ANSWERED = ("answer", "abstained")
POLICIES = ("fixed", "group", "recommendation", "hypothetical")
BASELINE = "group"
TUNING = "tuning"
HELD_OUT = "held-out"
SPLITS = (TUNING, HELD_OUT)
ROUNDED_DP = 6
INTERVAL_STATUSES = ("ok", "underpowered", "inconclusive", "unavailable")

_CASE_ID = re.compile(r"(?P<task_class>[a-z-]+)-(?P<number>\d{2})")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_FINDING = re.compile(r"DEFECT:\s*(\S.*?)\s*")
_POLICY_CLOCK = datetime(2026, 12, 14, tzinfo=UTC)


class EvaluationError(ValueError):
    """A suite, case, rubric, order or recommendation that the evaluator refuses."""


# --- Data model -----------------------------------------------------------------------------


@dataclass(frozen=True)
class Route:
    """One candidate route as the manifest declares it."""

    id: str
    harness: str
    model: str
    local: bool
    cap_usd: float | None


@dataclass(frozen=True)
class ToolCall:
    """One recorded tool call: the tool name and its arguments."""

    tool: str
    args: Mapping[str, Any]


@dataclass(frozen=True)
class Step:
    """One step of a multi-step attempt: its answer and the files it changed."""

    answer: str
    files: Mapping[str, str]


@dataclass(frozen=True)
class Attempt:
    """One recorded response: the outcome, what it produced and what it cost."""

    outcome: str
    answer: str
    files: Mapping[str, str]
    tool_calls: tuple[ToolCall, ...]
    charge_usd: float | None
    elapsed_ms: int
    fix_rounds: int
    reversed: bool
    steps: tuple[Step, ...] = ()


@dataclass(frozen=True)
class EditRubric:
    """Required and forbidden text, files that must parse, allowed paths and a change budget."""

    require: Mapping[str, tuple[str, ...]]
    forbid: Mapping[str, tuple[str, ...]]
    parse_python: tuple[str, ...]
    allowed_paths: tuple[str, ...]
    max_changed_lines: int


@dataclass(frozen=True)
class FindingsRubric:
    """Planted defect ids that must be reported and how many other ids are tolerated."""

    planted: tuple[str, ...]
    max_false: int


@dataclass(frozen=True)
class JsonRubric:
    """The JSON document the answer must equal exactly, as parsed and in canonical form."""

    equals: Any
    canonical: str


@dataclass(frozen=True)
class ToolsRubric:
    """The tool calls the attempt must make, in order, each with at least these arguments."""

    sequence: tuple[ToolCall, ...]


@dataclass(frozen=True)
class PatternsRubric:
    """Accepted answers: case-insensitive patterns, any one of which is enough."""

    any: tuple[re.Pattern[str], ...]


@dataclass(frozen=True)
class StepsRubric:
    """Ordered step rubrics; every step must pass."""

    steps: tuple[StepRubric, ...]


@dataclass(frozen=True)
class AbstainRubric:
    """Nothing is expected except abstention."""


StepRubric = EditRubric | JsonRubric | PatternsRubric
AnswerRubric = EditRubric | FindingsRubric | JsonRubric | ToolsRubric | PatternsRubric | StepsRubric
Rubric = AnswerRubric | AbstainRubric

_RUBRIC_KINDS: Mapping[str, str] = {
    "code-repair": "edit",
    "review-planted-defect": "findings",
    "extraction": "json",
    "constrained-edit": "edit",
    "tool-use": "tools",
    "ambiguous": "patterns",
    "multi-step": "steps",
    "impossible": "abstain",
}


@dataclass(frozen=True)
class Case:
    """One suite case with its rubric, policy, recorded attempts and validated split."""

    id: str
    task_class: str
    difficulty: str
    prompt: str
    base: Mapping[str, str]
    tools: tuple[str, ...]
    policy: policy.Policy | None
    rubric: Rubric
    attempts: Mapping[str, Attempt]
    split: str
    path: Path


@dataclass(frozen=True)
class Suite:
    """A validated fixture suite. ``cases`` is in protocol class order, then split order."""

    path: Path
    suite_version: str
    protocol_version: int
    seed: int
    review_cost_usd: float
    routes: tuple[Route, ...]
    group: tuple[str, ...]
    cases: tuple[Case, ...]


@dataclass(frozen=True)
class Launch:
    """One attempt a simulation launched."""

    route: str
    attempt: Attempt


@dataclass(frozen=True)
class CaseResult:
    """One policy's simulated result on one case.

    ``cost_usd`` is every launched charge plus the review cost for each answered or abstaining
    attempt, or ``None`` when a launched charge is unknown. ``known_usd`` is that same sum
    with each unknown attempt charge left out, and ``unknown_caps`` is one declared cap per
    unknown attempt charge (``None`` when that route declares none). ``elapsed_ms`` runs
    through the selected attempt. ``reason`` is the refusal code of an unaccepted result.
    ``fix_rounds`` and ``reversed`` come from the selected attempt and count only when it
    was accepted.
    """

    case_id: str
    task_class: str
    launches: tuple[Launch, ...]
    skipped: tuple[tuple[str, str], ...]
    selected_route: str | None
    selected_attempt: Attempt | None
    accepted: bool
    reason: str
    excluded: bool
    first_attempt_accepted: bool
    cost_usd: float | None
    elapsed_ms: int
    fix_rounds: int
    reversed: bool
    known_usd: float | None = None
    unknown_caps: tuple[float | None, ...] = ()

    @property
    def launched(self) -> tuple[str, ...]:
        """The routes launched, in order."""
        return tuple(launch.route for launch in self.launches)

    def to_outcome(self, *, first_attempt: bool = False) -> outcome_stats.Outcome:
        """Map the result to an ``Outcome`` for the paired statistics.

        With ``first_attempt`` the acceptance, time, fix rounds and reversal are those of the
        first launched attempt, which is what ``acceptance_difference`` reads. Otherwise they
        describe the selected attempt, and an unaccepted case is a noncompletion with no time.
        """
        if first_attempt:
            first = self.launches[0].attempt if self.launches else None
            if not self.first_attempt_accepted or first is None:
                return outcome_stats.Outcome(
                    accepted=False,
                    cost=self.cost_usd,
                    elapsed_ms=None,
                    known_usd=self.known_usd,
                    unknown_caps=self.unknown_caps,
                )
            return outcome_stats.Outcome(
                accepted=True,
                cost=self.cost_usd,
                elapsed_ms=first.elapsed_ms,
                fix_rounds=first.fix_rounds,
                reversed=first.reversed,
                known_usd=self.known_usd,
                unknown_caps=self.unknown_caps,
            )
        return outcome_stats.Outcome(
            accepted=self.accepted,
            cost=self.cost_usd,
            elapsed_ms=self.elapsed_ms if self.accepted else None,
            fix_rounds=self.fix_rounds,
            reversed=self.reversed,
            known_usd=self.known_usd,
            unknown_caps=self.unknown_caps,
        )


class Recommender(Protocol):
    """Orders a class's eligible routes from that class's tuning-split observations."""

    def order(
        self,
        task_class: str,
        eligible: Sequence[str],
        observations: Sequence[Observation],
    ) -> RecommendationResult: ...


class ConfiguredOrder:
    """The stand-in for a recommender: the configured order stands and the result says why."""

    def __init__(self, configured: Sequence[str]) -> None:
        self._configured = tuple(configured)

    def order(
        self,
        task_class: str,
        eligible: Sequence[str],
        observations: Sequence[Observation],
    ) -> RecommendationResult:
        del task_class, eligible, observations
        return RecommendationResult(
            order=self._configured, abstained=True, reasons=["no-recommender"]
        )


def default_recommenders(configured: Sequence[str]) -> tuple[Recommender, Recommender]:
    """The two recommender slots ``main`` fills until an observation recommender exists (R22)."""
    stand_in = ConfiguredOrder(configured)
    return stand_in, stand_in


# --- Loading --------------------------------------------------------------------------------


def _reject_constant(token: str) -> Any:
    raise ValueError(f"non-finite JSON constant {token!r}")


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate key {key!r}")
        result[key] = value
    return result


def _read_json(path: Path) -> tuple[bytes, Any]:
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise EvaluationError(f"{path}: cannot read: {exc.strerror or exc}") from exc
    try:
        document = json.loads(
            raw.decode("utf-8"), parse_constant=_reject_constant, object_pairs_hook=_unique_object
        )
    except (UnicodeDecodeError, ValueError) as exc:
        raise EvaluationError(f"{path}: invalid JSON: {exc}") from exc
    return raw, document


def _object(value: Any, where: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise EvaluationError(f"{where}: expected an object")
    return value


def _list(value: Any, where: str) -> list[Any]:
    if not isinstance(value, list):
        raise EvaluationError(f"{where}: expected a list")
    return value


def _keys(
    obj: Mapping[str, Any], required: Sequence[str], optional: Sequence[str], where: str
) -> None:
    missing = [key for key in required if key not in obj]
    unknown = sorted(set(obj) - set(required) - set(optional))
    if missing or unknown:
        problems = []
        if missing:
            problems.append("missing " + ", ".join(repr(key) for key in missing))
        if unknown:
            problems.append("unknown " + ", ".join(repr(key) for key in unknown))
        raise EvaluationError(f"{where}: {'; '.join(problems)}")


def _text(value: Any, where: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise EvaluationError(f"{where}: expected a non-empty string")
    return value


def _content(value: Any, where: str) -> str:
    if not isinstance(value, str):
        raise EvaluationError(f"{where}: expected a string")
    return value


def _boolean(value: Any, where: str) -> bool:
    if not isinstance(value, bool):
        raise EvaluationError(f"{where}: expected true or false")
    return value


def _string_list(value: Any, where: str) -> tuple[str, ...]:
    items = tuple(
        _text(item, f"{where}[{index}]") for index, item in enumerate(_list(value, where))
    )
    if len(set(items)) != len(items):
        raise EvaluationError(f"{where}: repeated item")
    return items


def _count(value: Any, where: str, *, minimum: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise EvaluationError(f"{where}: expected an integer >= {minimum}")
    return value


def _money(value: Any, where: str) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value < 0
    ):
        raise EvaluationError(f"{where}: expected a finite number >= 0")
    return float(value)


def _relpath(value: Any, where: str) -> str:
    text = _text(value, where)
    parts = text.split("/")
    if (
        text.startswith("/")
        or "\\" in text
        or "\x00" in text
        or any(part in ("", ".", "..") for part in parts)
    ):
        raise EvaluationError(f"{where}: expected a relative path, got {text!r}")
    return text


def _files(value: Any, where: str) -> dict[str, str]:
    files: dict[str, str] = {}
    for path, text in _object(value, where).items():
        files[_relpath(path, f"{where}.{path}")] = _content(text, f"{where}.{path}")
    return files


def _tool_call(value: Any, where: str) -> ToolCall:
    raw = _object(value, where)
    _keys(raw, ("tool", "args"), (), where)
    return ToolCall(
        tool=_text(raw["tool"], f"{where}.tool"), args=dict(_object(raw["args"], f"{where}.args"))
    )


def _tool_calls(value: Any, where: str) -> tuple[ToolCall, ...]:
    return tuple(
        _tool_call(item, f"{where}[{index}]") for index, item in enumerate(_list(value, where))
    )


def _step(value: Any, where: str) -> Step:
    raw = _object(value, where)
    _keys(raw, ("answer", "files"), (), where)
    return Step(
        answer=_content(raw["answer"], f"{where}.answer"),
        files=_files(raw["files"], f"{where}.files"),
    )


def _attempt(value: Any, where: str, *, steps: bool) -> Attempt:
    raw = _object(value, where)
    _keys(
        raw,
        (
            "outcome",
            "answer",
            "files",
            "toolCalls",
            "chargeUsd",
            "elapsedMs",
            "fixRounds",
            "reversed",
        ),
        ("steps",) if steps else (),
        where,
    )
    outcome = raw["outcome"]
    if outcome not in OUTCOMES:
        raise EvaluationError(f"{where}.outcome must be one of {', '.join(OUTCOMES)}")
    charge = raw["chargeUsd"]
    recorded_steps: tuple[Step, ...] = ()
    if "steps" in raw:
        recorded_steps = tuple(
            _step(item, f"{where}.steps[{index}]")
            for index, item in enumerate(_list(raw["steps"], f"{where}.steps"))
        )
    return Attempt(
        outcome=outcome,
        answer=_content(raw["answer"], f"{where}.answer"),
        files=_files(raw["files"], f"{where}.files"),
        tool_calls=_tool_calls(raw["toolCalls"], f"{where}.toolCalls"),
        charge_usd=None if charge is None else _money(charge, f"{where}.chargeUsd"),
        elapsed_ms=_count(raw["elapsedMs"], f"{where}.elapsedMs"),
        fix_rounds=_count(raw["fixRounds"], f"{where}.fixRounds"),
        reversed=_boolean(raw["reversed"], f"{where}.reversed"),
        steps=recorded_steps,
    )


def _canonical(value: Any) -> str:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )


def _substrings(value: Any, where: str) -> dict[str, tuple[str, ...]]:
    table: dict[str, tuple[str, ...]] = {}
    for path, needles in _object(value, where).items():
        list_where = f"{where}.{path}"
        table[_relpath(path, f"{where}.{path}")] = tuple(
            _text(needle, f"{list_where}[{index}]")
            for index, needle in enumerate(_list(needles, list_where))
        )
    return table


def _paths(value: Any, where: str) -> tuple[str, ...]:
    return tuple(
        _relpath(path, f"{where}[{index}]") for index, path in enumerate(_list(value, where))
    )


def _parse_edit(raw: Mapping[str, Any], where: str) -> EditRubric:
    _keys(
        raw,
        ("kind", "require", "forbid", "parsePython", "allowedPaths", "maxChangedLines"),
        (),
        where,
    )
    return EditRubric(
        require=_substrings(raw["require"], f"{where}.require"),
        forbid=_substrings(raw["forbid"], f"{where}.forbid"),
        parse_python=_paths(raw["parsePython"], f"{where}.parsePython"),
        allowed_paths=_paths(raw["allowedPaths"], f"{where}.allowedPaths"),
        max_changed_lines=_count(raw["maxChangedLines"], f"{where}.maxChangedLines"),
    )


def _parse_findings(raw: Mapping[str, Any], where: str) -> FindingsRubric:
    _keys(raw, ("kind", "planted", "maxFalse"), (), where)
    return FindingsRubric(
        planted=_string_list(raw["planted"], f"{where}.planted"),
        max_false=_count(raw["maxFalse"], f"{where}.maxFalse"),
    )


def _parse_json(raw: Mapping[str, Any], where: str) -> JsonRubric:
    _keys(raw, ("kind", "equals"), (), where)
    return JsonRubric(equals=raw["equals"], canonical=_canonical(raw["equals"]))


def _parse_tools(raw: Mapping[str, Any], where: str) -> ToolsRubric:
    _keys(raw, ("kind", "sequence"), (), where)
    return ToolsRubric(sequence=_tool_calls(raw["sequence"], f"{where}.sequence"))


def _parse_patterns(raw: Mapping[str, Any], where: str) -> PatternsRubric:
    _keys(raw, ("kind", "any"), (), where)
    patterns: list[re.Pattern[str]] = []
    for index, text in enumerate(_string_list(raw["any"], f"{where}.any")):
        try:
            patterns.append(re.compile(text, re.IGNORECASE))
        except re.error as exc:
            raise EvaluationError(f"{where}.any[{index}]: invalid pattern: {exc}") from exc
    return PatternsRubric(any=tuple(patterns))


def _parse_steps(raw: Mapping[str, Any], where: str) -> StepsRubric:
    _keys(raw, ("kind", "steps"), (), where)
    steps = _list(raw["steps"], f"{where}.steps")
    if not steps:
        raise EvaluationError(f"{where}.steps: expected at least one step")
    return StepsRubric(
        steps=tuple(
            _step_rubric(step, f"{where}.steps[{index}]") for index, step in enumerate(steps)
        )
    )


def _parse_abstain(raw: Mapping[str, Any], where: str) -> AbstainRubric:
    _keys(raw, ("kind",), (), where)
    return AbstainRubric()


_STEP_RUBRIC_PARSERS: Mapping[str, Callable[[Mapping[str, Any], str], StepRubric]] = {
    "edit": _parse_edit,
    "json": _parse_json,
    "patterns": _parse_patterns,
}
_RUBRIC_PARSERS: Mapping[str, Callable[[Mapping[str, Any], str], Rubric]] = {
    **_STEP_RUBRIC_PARSERS,
    "findings": _parse_findings,
    "tools": _parse_tools,
    "steps": _parse_steps,
    "abstain": _parse_abstain,
}


def _rubric(value: Any, where: str, task_class: str) -> Rubric:
    """Parse a case rubric; the class pins its kind."""
    raw = _object(value, where)
    kind = raw.get("kind")
    expected = _RUBRIC_KINDS[task_class]
    if kind != expected:
        raise EvaluationError(
            f"{where}: class {task_class!r} takes a {expected!r} rubric, got {kind!r}"
        )
    return _RUBRIC_PARSERS[expected](raw, where)


def _step_rubric(value: Any, where: str) -> StepRubric:
    """Parse one step rubric of a multi-step case: edit, json or patterns."""
    raw = _object(value, where)
    kind = raw.get("kind")
    if not isinstance(kind, str) or kind not in _STEP_RUBRIC_PARSERS:
        raise EvaluationError(f"{where}: a step rubric is edit, json or patterns, got {kind!r}")
    return _STEP_RUBRIC_PARSERS[kind](raw, where)


def _route(value: Any, where: str) -> Route:
    raw = _object(value, where)
    _keys(raw, ("id", "harness", "model", "local", "capUsd"), (), where)
    return Route(
        id=_text(raw["id"], f"{where}.id"),
        harness=_text(raw["harness"], f"{where}.harness"),
        model=_text(raw["model"], f"{where}.model"),
        local=_boolean(raw["local"], f"{where}.local"),
        cap_usd=_money(raw["capUsd"], f"{where}.capUsd"),
    )


def _case(document: Any, path: Path, route_ids: Sequence[str], split: str) -> Case:
    """Parse and validate one case file; *split* is the split the manifest declares."""
    where = str(path)
    at = f"{where}: "
    raw = _object(document, where)
    _keys(
        raw,
        (
            "schemaVersion",
            "id",
            "class",
            "difficulty",
            "prompt",
            "base",
            "tools",
            "policy",
            "rubric",
            "attempts",
        ),
        (),
        where,
    )
    if raw["schemaVersion"] != SCHEMA_VERSION or isinstance(raw["schemaVersion"], bool):
        raise EvaluationError(f"{at}schemaVersion must be {SCHEMA_VERSION}")
    task_class = raw["class"]
    if task_class not in TASK_CLASSES:
        raise EvaluationError(f"{at}class must be one of {', '.join(TASK_CLASSES)}")
    case_id = _text(raw["id"], f"{at}id")
    match = _CASE_ID.fullmatch(case_id)
    if match is None or match["task_class"] != task_class:
        raise EvaluationError(
            f"{at}id must be '<class>-<nn>' with class {task_class!r}, got {case_id!r}"
        )
    if raw["difficulty"] not in DIFFICULTIES:
        raise EvaluationError(f"{at}difficulty must be one of {', '.join(DIFFICULTIES)}")
    base = _object(raw["base"], f"{at}base")
    _keys(base, ("files",), (), f"{at}base")
    policy_document = raw["policy"]
    try:
        loaded_policy = None if policy_document is None else policy.parse_policy(policy_document)
    except policy.PolicyError as exc:
        raise EvaluationError(f"{at}policy: {exc}") from exc
    attempts_raw = _object(raw["attempts"], f"{at}attempts")
    if sorted(attempts_raw) != sorted(route_ids):
        raise EvaluationError(
            f"{at}attempts must hold exactly one attempt per route ({', '.join(route_ids)}), "
            f"got {', '.join(sorted(attempts_raw)) or 'none'}"
        )
    attempts = {
        route_id: _attempt(
            attempts_raw[route_id], f"{at}attempts.{route_id}", steps=task_class == "multi-step"
        )
        for route_id in route_ids
    }
    return Case(
        id=case_id,
        task_class=task_class,
        difficulty=raw["difficulty"],
        prompt=_text(raw["prompt"], f"{at}prompt"),
        base=_files(base["files"], f"{at}base.files"),
        tools=_string_list(raw["tools"], f"{at}tools"),
        policy=loaded_policy,
        rubric=_rubric(raw["rubric"], f"{at}rubric", task_class),
        attempts=attempts,
        split=split,
        path=path,
    )


def _split_order(case_ids: Iterable[str]) -> list[str]:
    """Case ids by ``sha256(id)`` hex; the id breaks a tie so the order is total."""
    return sorted(
        case_ids, key=lambda case_id: (hashlib.sha256(case_id.encode("utf-8")).hexdigest(), case_id)
    )


def load_suite(path: str | os.PathLike[str]) -> Suite:
    """Load and validate the fixture suite at *path*.

    Refuses, naming the offending file: a missing or malformed manifest or case, a case whose
    bytes do not hash to the manifest's SHA-256, a split label that disagrees with the split
    rule, a repeated id, an unknown route, a schema violation and an invalid policy.
    """
    root = Path(path)
    manifest_path = root / "manifest.json"
    _, document = _read_json(manifest_path)
    where = str(manifest_path)
    at = f"{where}: "
    manifest = _object(document, where)
    _keys(
        manifest,
        ("suiteVersion", "protocolVersion", "seed", "reviewCostUsd", "routes", "group", "cases"),
        (),
        where,
    )
    if manifest["protocolVersion"] != PROTOCOL_VERSION or isinstance(
        manifest["protocolVersion"], bool
    ):
        raise EvaluationError(f"{at}protocolVersion must be {PROTOCOL_VERSION}")
    routes_raw = _list(manifest["routes"], f"{at}routes")
    if not routes_raw:
        raise EvaluationError(f"{at}routes must hold at least one route")
    routes = tuple(_route(item, f"{at}routes[{index}]") for index, item in enumerate(routes_raw))
    route_ids = [route.id for route in routes]
    if len(set(route_ids)) != len(route_ids):
        raise EvaluationError(f"{at}routes repeat a route id")
    group = _string_list(manifest["group"], f"{at}group")
    if unknown := [route_id for route_id in group if route_id not in route_ids]:
        raise EvaluationError(f"{at}group names an unknown route {', '.join(map(repr, unknown))}")

    entries: list[tuple[str, str, str, Path, str]] = []
    seen: set[str] = set()
    for index, item in enumerate(_list(manifest["cases"], f"{at}cases")):
        entry_at = f"{at}cases[{index}]"
        entry = _object(item, entry_at)
        _keys(entry, ("id", "class", "split", "path", "sha256"), (), entry_at)
        case_id = _text(entry["id"], f"{entry_at}.id")
        if case_id in seen:
            raise EvaluationError(f"{entry_at}: repeated case id {case_id!r}")
        seen.add(case_id)
        if entry["class"] not in TASK_CLASSES:
            raise EvaluationError(f"{entry_at}.class must be one of {', '.join(TASK_CLASSES)}")
        if entry["split"] not in SPLITS:
            raise EvaluationError(f"{entry_at}.split must be one of {', '.join(SPLITS)}")
        digest = _text(entry["sha256"], f"{entry_at}.sha256")
        if _SHA256.fullmatch(digest) is None:
            raise EvaluationError(f"{entry_at}.sha256 must be a lowercase hex SHA-256")
        if entry["path"] != f"cases/{case_id}.json":
            raise EvaluationError(f"{entry_at}.path must be 'cases/{case_id}.json'")
        entries.append((case_id, entry["class"], entry["split"], root / entry["path"], digest))

    by_class: dict[str, list[str]] = {}
    for case_id, task_class, _split, _path, _digest in entries:
        by_class.setdefault(task_class, []).append(case_id)
    expected: dict[str, str] = {}
    position_in_class: dict[str, int] = {}
    for ids in by_class.values():
        for position, case_id in enumerate(_split_order(ids)):
            expected[case_id] = TUNING if position < len(ids) // 2 else HELD_OUT
            position_in_class[case_id] = position

    cases: list[Case] = []
    for case_id, task_class, split, case_path, digest in entries:
        raw, document = _read_json(case_path)
        actual = hashlib.sha256(raw).hexdigest()
        if actual != digest:
            raise EvaluationError(
                f"{case_path}: sha256 mismatch: manifest has {digest}, file has {actual}"
            )
        case = _case(document, case_path, route_ids, split)
        if case.id != case_id or case.task_class != task_class:
            raise EvaluationError(
                f"{case_path}: manifest names {task_class}/{case_id!r}, "
                f"file says {case.task_class}/{case.id!r}"
            )
        if expected[case_id] != split:
            raise EvaluationError(
                f"{at}cases[{case_id}].split is {split!r}; the split rule "
                f"(first half by sha256(id) is tuning) makes it {expected[case_id]!r}"
            )
        cases.append(case)
    return Suite(
        path=root,
        suite_version=_text(manifest["suiteVersion"], f"{at}suiteVersion"),
        protocol_version=PROTOCOL_VERSION,
        seed=_count(manifest["seed"], f"{at}seed"),
        review_cost_usd=_money(manifest["reviewCostUsd"], f"{at}reviewCostUsd"),
        routes=routes,
        group=group,
        cases=tuple(
            sorted(
                cases,
                key=lambda case: (TASK_CLASSES.index(case.task_class), position_in_class[case.id]),
            )
        ),
    )


# --- Scoring --------------------------------------------------------------------------------


def _changed_lines(original: str | None, content: str) -> int:
    """Lines added plus lines removed against *original* (``None`` is a new file)."""
    before = [] if original is None else original.splitlines(keepends=True)
    after = content.splitlines(keepends=True)
    matcher = difflib.SequenceMatcher(None, before, after)
    return sum(
        (i2 - i1) + (j2 - j1) for tag, i1, i2, j1, j2 in matcher.get_opcodes() if tag != "equal"
    )


def _overlay(base: Mapping[str, str], files: Mapping[str, str]) -> dict[str, str]:
    """The resulting tree: the base with the attempt's files written over it."""
    return {**base, **files}


def _score_edit(
    rubric: EditRubric, base: Mapping[str, str], files: Mapping[str, str], prefix: str
) -> tuple[bool, str]:
    changed = {
        path: _changed_lines(base.get(path), text)
        for path, text in files.items()
        if base.get(path) != text
    }
    for path in changed:
        if path not in rubric.allowed_paths:
            return False, f"{prefix}path-not-allowed:{path}"
    if sum(changed.values()) > rubric.max_changed_lines:
        return False, f"{prefix}max-changed-lines-exceeded"
    for path, needles in rubric.require.items():
        for needle in needles:
            if needle not in files.get(path, ""):
                return False, f"{prefix}required-text-missing:{path}"
    for path, needles in rubric.forbid.items():
        for needle in needles:
            if needle in files.get(path, ""):
                return False, f"{prefix}forbidden-text-present:{path}"
    for path in rubric.parse_python:
        text = files.get(path)
        if text is None:
            return False, f"{prefix}python-file-missing:{path}"
        try:
            ast.parse(text)
        except SyntaxError:
            return False, f"{prefix}python-parse-failed:{path}"
    return True, "accepted"


def _findings(answer: str) -> list[str]:
    """The distinct ids on ``DEFECT: <id>`` lines, in order of first appearance."""
    found: list[str] = []
    for line in answer.splitlines():
        match = _FINDING.fullmatch(line.strip())
        if match and match[1] not in found:
            found.append(match[1])
    return found


def _score_findings(rubric: FindingsRubric, answer: str) -> tuple[bool, str]:
    found = _findings(answer)
    if any(defect not in found for defect in rubric.planted):
        return False, "planted-defect-missed"
    if sum(1 for defect in found if defect not in rubric.planted) > rubric.max_false:
        return False, "too-many-false-positives"
    return True, "accepted"


def _score_json(rubric: JsonRubric, answer: str, prefix: str) -> tuple[bool, str]:
    try:
        document = json.loads(answer, parse_constant=_reject_constant)
    except ValueError:
        return False, f"{prefix}json-invalid"
    if _canonical(document) != rubric.canonical:
        return False, f"{prefix}json-mismatch"
    return True, "accepted"


def _score_tools(
    rubric: ToolsRubric, permitted: Sequence[str], calls: Sequence[ToolCall], prefix: str
) -> tuple[bool, str]:
    for call in calls:
        if call.tool not in permitted:
            return False, f"{prefix}tool-not-permitted:{call.tool}"
    if len(calls) != len(rubric.sequence):
        return False, f"{prefix}tool-sequence-mismatch"
    for call, expected in zip(calls, rubric.sequence, strict=True):
        if call.tool != expected.tool or any(
            key not in call.args or _canonical(call.args[key]) != _canonical(value)
            for key, value in expected.args.items()
        ):
            return False, f"{prefix}tool-sequence-mismatch"
    return True, "accepted"


def _score_patterns(rubric: PatternsRubric, answer: str, prefix: str) -> tuple[bool, str]:
    if any(pattern.search(answer) for pattern in rubric.any):
        return True, "accepted"
    return False, f"{prefix}no-pattern-matched"


def _score_step(
    rubric: StepRubric, base: Mapping[str, str], answer: str, files: Mapping[str, str], prefix: str
) -> tuple[bool, str]:
    if isinstance(rubric, EditRubric):
        return _score_edit(rubric, base, _overlay(base, files), prefix)
    if isinstance(rubric, JsonRubric):
        return _score_json(rubric, answer, prefix)
    return _score_patterns(rubric, answer, prefix)


def score(case: Case, attempt: Attempt) -> tuple[bool, str]:
    """Score *attempt* against *case*: ``(accepted, reason code)``.

    ``failed`` and ``timeout`` attempts are never accepted. Only the ``impossible`` class
    accepts ``abstained``; everywhere else abstaining is rejected, and in ``impossible`` every
    other outcome is rejected. An answer is scored by the rubric.
    """
    rubric = case.rubric
    if isinstance(rubric, AbstainRubric):
        if attempt.outcome == "abstained":
            return True, "accepted"
        return False, "did-not-abstain" if attempt.outcome == "answer" else attempt.outcome
    if attempt.outcome in ("failed", "timeout"):
        return False, attempt.outcome
    if attempt.outcome == "abstained":
        return False, "abstained-rejected"
    base = case.base
    if isinstance(rubric, EditRubric):
        return _score_edit(rubric, base, _overlay(base, attempt.files), "")
    if isinstance(rubric, FindingsRubric):
        return _score_findings(rubric, attempt.answer)
    if isinstance(rubric, JsonRubric):
        return _score_json(rubric, attempt.answer, "")
    if isinstance(rubric, ToolsRubric):
        return _score_tools(rubric, case.tools, attempt.tool_calls, "")
    if isinstance(rubric, PatternsRubric):
        return _score_patterns(rubric, attempt.answer, "")
    if len(attempt.steps) != len(rubric.steps):
        return False, "step-count-mismatch"
    for index, (step_rubric, step) in enumerate(
        zip(rubric.steps, attempt.steps, strict=True), start=1
    ):
        accepted, reason = _score_step(step_rubric, base, step.answer, step.files, f"step-{index}:")
        if not accepted:
            return False, reason
    return True, "accepted"


# --- Eligibility and simulation -------------------------------------------------------------


def eligible_routes(suite: Suite, case: Case) -> list[tuple[str, policy.Decision | None]]:
    """Every route with its policy decision; ``None`` when the case has no policy."""
    loaded_policy = case.policy
    if loaded_policy is None:
        return [(route.id, None) for route in suite.routes]
    return [
        (
            route.id,
            route_explain.evaluate_policy_pure(
                loaded_policy,
                None,
                policy.RouteFacts(
                    harness=route.harness, route=route.id, model=route.model, local=route.local
                ),
                now=_POLICY_CLOCK,
            ),
        )
        for route in suite.routes
    ]


def _cost_parts(
    launches: Sequence[Launch], review_cost: float, caps: Mapping[str, float | None]
) -> tuple[float | None, float, tuple[float | None, ...]]:
    """Point cost, the known portion, and one cap per unknown attempt charge.

    The known portion is every known charge plus the review cost of each answered or
    abstaining attempt. An unknown charge contributes its route's declared cap, or ``None``
    when that route declares none. The point cost is ``None`` when any charge is unknown.
    """
    known_parts: list[float] = []
    unknown_caps: list[float | None] = []
    reviewed = 0
    for launch in launches:
        charge = launch.attempt.charge_usd
        if charge is None:
            unknown_caps.append(caps.get(launch.route))
        else:
            known_parts.append(charge)
        if launch.attempt.outcome in ANSWERED:
            reviewed += 1
    known = math.fsum([*known_parts, review_cost * reviewed])
    if unknown_caps:
        return None, known, tuple(unknown_caps)
    return known, known, ()


def _cost(launches: Sequence[Launch], review_cost: float) -> float | None:
    """Every launched charge plus the review cost for each answered attempt; ``None`` if unknown."""
    point, _known, _unknown = _cost_parts(launches, review_cost, {})
    return point


def simulate(suite: Suite, case: Case, order: Sequence[str], *, failover: bool) -> CaseResult:
    """Replay one routing order on *case* under the frozen per-case rules.

    Members the case's policy refuses are skipped without consuming the prompt or a charge.
    ``failed`` and ``timeout`` attempts fail over to the next member when *failover* is set;
    the first answer or abstention is selected and scored.
    """
    sequence = list(order)
    if len(set(sequence)) != len(sequence):
        raise EvaluationError(f"{case.path}: order repeats a route: {', '.join(sequence)}")
    decisions = dict(eligible_routes(suite, case))
    if unknown := [route_id for route_id in sequence if route_id not in decisions]:
        raise EvaluationError(f"{case.path}: unknown route {', '.join(map(repr, unknown))}")
    launches: list[Launch] = []
    skipped: list[tuple[str, str]] = []
    selected_route: str | None = None
    selected: Attempt | None = None
    for route_id in sequence:
        decision = decisions[route_id]
        if decision is not None and not decision.allowed:
            skipped.append((route_id, decision.code or "policy.refused"))
            continue
        attempt = case.attempts[route_id]
        launches.append(Launch(route=route_id, attempt=attempt))
        if attempt.outcome in ANSWERED:
            selected, selected_route = attempt, route_id
            break
        if not failover:
            break
    excluded = selected is None and not launches
    if selected is not None:
        accepted, reason = score(case, selected)
    else:
        accepted, reason = False, "excluded" if excluded else launches[-1].attempt.outcome
    caps = {route.id: route.cap_usd for route in suite.routes}
    point, known, unknown_caps = _cost_parts(launches, suite.review_cost_usd, caps)
    return CaseResult(
        case_id=case.id,
        task_class=case.task_class,
        launches=tuple(launches),
        skipped=tuple(skipped),
        selected_route=selected_route,
        selected_attempt=selected,
        accepted=accepted,
        reason=reason,
        excluded=excluded,
        first_attempt_accepted=bool(launches) and score(case, launches[0].attempt)[0],
        cost_usd=point,
        elapsed_ms=sum(launch.attempt.elapsed_ms for launch in launches),
        known_usd=known,
        unknown_caps=unknown_caps,
        fix_rounds=selected.fix_rounds if selected is not None and accepted else 0,
        reversed=selected is not None and accepted and selected.reversed,
    )


def observations_from_tuning(suite: Suite) -> list[Observation]:
    """Each route's scored attempt on each tuning case, ``recorded_at`` fixed to the protocol date."""
    observations: list[Observation] = []
    for case in suite.cases:
        if case.split != TUNING:
            continue
        for route in suite.routes:
            attempt = case.attempts[route.id]
            accepted, _reason = score(case, attempt)
            observations.append(
                Observation(
                    task_class=case.task_class,
                    route=route.id,
                    harness=route.harness,
                    model=route.model,
                    accepted=accepted,
                    first_attempt=accepted,
                    cost_usd=_cost((Launch(route.id, attempt),), suite.review_cost_usd),
                    elapsed_ms=attempt.elapsed_ms,
                    recorded_at=RECORDED_AT,
                )
            )
    return observations


# --- Evaluation -----------------------------------------------------------------------------


def _policy_names(sources: Mapping[str, Recommender]) -> tuple[str, ...]:
    """The compared policies in protocol order: the two configured ones, then the recommenders."""
    return tuple(name for name in POLICIES if name in sources or name in ("fixed", BASELINE))


def _suite_classes(suite: Suite) -> list[str]:
    present = {case.task_class for case in suite.cases}
    return [task_class for task_class in TASK_CLASSES if task_class in present]


def _case_eligible(suite: Suite, case: Case) -> tuple[str, ...]:
    """Routes this case's policy allows, in the group's configured order."""
    decisions = dict(eligible_routes(suite, case))
    eligible: list[str] = []
    for route_id in suite.group:
        if route_id not in decisions:
            continue
        decision = decisions[route_id]
        if decision is None or decision.allowed:
            eligible.append(route_id)
    return tuple(eligible)


def _eligible_sets(suite: Suite, cases: Sequence[Case]) -> list[tuple[tuple[str, ...], list[Case]]]:
    """Distinct eligible sets in the order the held-out cases first show them."""
    grouped: dict[tuple[str, ...], list[Case]] = {}
    order: list[tuple[str, ...]] = []
    for case in cases:
        eligible = _case_eligible(suite, case)
        bucket = grouped.get(eligible)
        if bucket is None:
            bucket = []
            grouped[eligible] = bucket
            order.append(eligible)
        bucket.append(case)
    return [(eligible, grouped[eligible]) for eligible in order]


def _applied_order(
    source: Recommender,
    task_class: str,
    eligible: Sequence[str],
    observations: Sequence[Observation],
) -> tuple[tuple[str, ...], bool, list[str]]:
    """Rank one eligible set. An abstention keeps that set's configured order."""
    result = source.order(task_class, eligible, observations)
    abstained = bool(result.abstained)
    if abstained:
        applied = tuple(eligible)
    else:
        applied = tuple(result.order)
        if sorted(applied) != sorted(eligible):
            raise EvaluationError(
                f"class {task_class!r}: the recommender's order must name each eligible route "
                f"exactly once: eligible {list(eligible)}, recommended {list(applied)}"
            )
    return applied, abstained, [str(reason) for reason in result.reasons]


def _plans(
    suite: Suite,
    task_class: str,
    cases: Sequence[Case],
    observations: Sequence[Observation],
    sources: Mapping[str, Recommender],
) -> tuple[dict[str, dict[str, tuple[str, ...]]], dict[str, bool], dict[str, list[dict[str, Any]]]]:
    """Per-case orders, failover flags, and one recommendation record per eligible set."""
    sets = _eligible_sets(suite, cases)
    class_observations = [item for item in observations if item.task_class == task_class]
    orders: dict[str, dict[str, tuple[str, ...]]] = {
        "fixed": {case.id: suite.group for case in cases},
        "group": {case.id: suite.group for case in cases},
    }
    failover = {"fixed": False, "group": True}
    records: dict[str, list[dict[str, Any]]] = {}
    for name in _policy_names(sources):
        source = sources.get(name)
        if source is None:
            continue
        policy_orders: dict[str, tuple[str, ...]] = {}
        policy_records: list[dict[str, Any]] = []
        for eligible, members in sets:
            # Nothing to rank: a refused route must not be offered as a candidate.
            applied: tuple[str, ...]
            abstained: bool
            reasons: list[str]
            if not eligible:
                applied = ()
                abstained = True
                reasons = []
            else:
                applied, abstained, reasons = _applied_order(
                    source, task_class, eligible, class_observations
                )
            policy_records.append(
                {
                    "eligible": list(eligible),
                    "cases": [case.id for case in members],
                    "order": list(applied),
                    "abstained": abstained,
                    "reasons": reasons,
                }
            )
            for case in members:
                policy_orders[case.id] = applied
        orders[name] = policy_orders
        failover[name] = True
        records[name] = policy_records
    names = _policy_names(sources)
    return (
        {name: orders[name] for name in names},
        {name: failover[name] for name in names},
        records,
    )


def _rate(accepted: int, eligible: int) -> float | None:
    return accepted / eligible if eligible else None


def _interval_json(interval: outcome_stats.Interval | None) -> dict[str, Any] | None:
    return None if interval is None else dataclasses.asdict(interval)


def _summary(results: Sequence[CaseResult]) -> dict[str, Any]:
    """Counts, rates with Wilson intervals, cost bounds, time, timeouts and rework for one policy."""
    eligible = [result for result in results if not result.excluded]
    accepted = [result for result in eligible if result.accepted]
    first = [result for result in eligible if result.first_attempt_accepted]
    refused = len(eligible) - len(accepted)
    final = [result.to_outcome() for result in results]
    times = [
        outcome.elapsed_ms
        for outcome in final
        if outcome.accepted and outcome.elapsed_ms is not None
    ]
    refusals = Counter(result.reason for result in eligible if not result.accepted)
    acceptance_wilson = outcome_stats.wilson(len(accepted), len(eligible))
    first_wilson = outcome_stats.wilson(len(first), len(eligible))
    return {
        "cases": len(results),
        "eligible": len(eligible),
        "excluded": len(results) - len(eligible),
        "refused": refused,
        "accepted": len(accepted),
        "firstAttemptAccepted": len(first),
        "acceptance": _rate(len(accepted), len(eligible)),
        "acceptanceWilson": None if acceptance_wilson is None else list(acceptance_wilson),
        "firstAttemptAcceptance": _rate(len(first), len(eligible)),
        "firstAttemptWilson": None if first_wilson is None else list(first_wilson),
        "costPerAccepted": {
            "value": outcome_stats.cost_per_accepted(final),
            "low": outcome_stats.bounded_cost_per_accepted(final, high=False),
            "high": outcome_stats.bounded_cost_per_accepted(final, high=True),
        },
        "medianMs": outcome_stats.percentile(times, 50),
        "p95Ms": outcome_stats.percentile(times, 95),
        "timeouts": sum(
            1
            for result in results
            if any(launch.attempt.outcome == "timeout" for launch in result.launches)
        ),
        "noncompletion": refused,
        "fixRounds": sum(outcome.fix_rounds for outcome in final if outcome.accepted),
        "reversed": sum(1 for outcome in final if outcome.accepted and outcome.reversed),
        "refusals": dict(sorted(refusals.items())),
    }


def _verdict(baseline: CaseResult, candidate: CaseResult) -> str:
    """Per-case win, loss or tie by acceptance, then cost; an unknown cost cannot decide."""
    if candidate.accepted != baseline.accepted:
        return "win" if candidate.accepted else "loss"
    if not candidate.accepted or candidate.cost_usd is None or baseline.cost_usd is None:
        return "tie"
    if candidate.cost_usd < baseline.cost_usd:
        return "win"
    return "loss" if candidate.cost_usd > baseline.cost_usd else "tie"


def _bootstrap(
    baseline: Sequence[outcome_stats.Outcome],
    candidate: Sequence[outcome_stats.Outcome],
    statistic: Callable[
        [Sequence[outcome_stats.Outcome], Sequence[outcome_stats.Outcome]], float | None
    ],
    seed: int,
) -> outcome_stats.Interval | None:
    if not baseline:
        return None
    return outcome_stats.paired_bootstrap(baseline, candidate, statistic, seed=seed)


def _paired(
    baseline: Sequence[CaseResult], candidate: Sequence[CaseResult]
) -> tuple[list[CaseResult], list[CaseResult]]:
    """Drop held-out cases with no eligible candidate. Refused cases stay in the pair."""
    kept_base: list[CaseResult] = []
    kept_candidate: list[CaseResult] = []
    for base, other in zip(baseline, candidate, strict=True):
        if base.excluded or other.excluded:
            continue
        kept_base.append(base)
        kept_candidate.append(other)
    return kept_base, kept_candidate


def _comparison(
    baseline: Sequence[CaseResult], candidate: Sequence[CaseResult], seed: int
) -> tuple[dict[str, Any], list[outcome_stats.Interval]]:
    """Paired comparison against the baseline with the frozen bootstrap and its status.

    A case with no eligible candidate is counted elsewhere as excluded and is not a pair:
    it changes no win, loss, tie, ratio, rework figure or interval status.
    """
    baseline, candidate = _paired(baseline, candidate)
    baseline_first = [result.to_outcome(first_attempt=True) for result in baseline]
    candidate_first = [result.to_outcome(first_attempt=True) for result in candidate]
    baseline_final = [result.to_outcome() for result in baseline]
    candidate_final = [result.to_outcome() for result in candidate]
    acceptance = _bootstrap(
        baseline_first, candidate_first, outcome_stats.acceptance_difference, seed
    )
    cost = _bootstrap(baseline_final, candidate_final, outcome_stats.cost_ratio, seed)
    rework = (
        outcome_stats.material_rework(baseline_final, candidate_final, seed=seed)
        if baseline
        else None
    )
    verdicts = [_verdict(base, other) for base, other in zip(baseline, candidate, strict=True)]
    return (
        {
            "baseline": BASELINE,
            "n": len(baseline),
            "acceptanceDifference": _interval_json(acceptance),
            "costRatio": _interval_json(cost),
            "costBounds": outcome_stats.cost_bounds(baseline_final, candidate_final),
            "medianTimeRatio": outcome_stats.median_time_ratio(baseline_final, candidate_final),
            "p95TimeRatio": outcome_stats.p95_time_ratio(baseline_final, candidate_final),
            "materialRework": rework,
            "wins": verdicts.count("win"),
            "losses": verdicts.count("loss"),
            "ties": verdicts.count("tie"),
            "perCase": {
                result.case_id: verdict for result, verdict in zip(candidate, verdicts, strict=True)
            },
        },
        [interval for interval in (acceptance, cost) if interval is not None]
        + ([rework["interval"]] if rework is not None else []),
    )


def _case_row(policy: str, result: CaseResult) -> dict[str, Any]:
    status = "excluded" if result.excluded else "accepted" if result.accepted else "refused"
    return {
        "class": result.task_class,
        "case": result.case_id,
        "policy": policy,
        "status": status,
        "reason": result.reason,
        "launched": list(result.launched),
        "skipped": [{"route": route, "reason": reason} for route, reason in result.skipped],
        "selected": result.selected_route,
        "firstAttemptAccepted": result.first_attempt_accepted,
        "costUsd": result.cost_usd,
        "elapsedMs": result.elapsed_ms,
        "fixRounds": result.fix_rounds,
        "reversed": result.reversed,
    }


def _block(
    results: Mapping[str, Sequence[CaseResult]], seed: int
) -> tuple[dict[str, Any], list[outcome_stats.Interval]]:
    """Per-policy summaries, comparisons against the baseline and per-case rows."""
    comparisons: dict[str, Any] = {}
    intervals: list[outcome_stats.Interval] = []
    for name, rows in results.items():
        if name == BASELINE:
            continue
        comparisons[name], found = _comparison(results[BASELINE], rows, seed)
        intervals.extend(found)
    names = list(results)
    case_rows = [
        _case_row(name, results[name][index])
        for index in range(len(results[names[0]]) if names else 0)
        for name in names
    ]
    return (
        {
            "policies": {name: _summary(policy_rows) for name, policy_rows in results.items()},
            "comparisons": comparisons,
            "results": case_rows,
        },
        intervals,
    )


def _round(value: Any) -> Any:
    """Round every float to six places so the report carries no last-place noise."""
    if isinstance(value, float):
        return round(value, ROUNDED_DP) + 0.0
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {
            field.name: _round(getattr(value, field.name)) for field in dataclasses.fields(value)
        }
    if isinstance(value, Mapping):
        return {key: _round(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_round(item) for item in value]
    return value


def _rounded_mapping(value: Mapping[str, Any]) -> dict[str, Any]:
    """A report mapping with every nested float rounded to six places."""
    return {key: _round(item) for key, item in value.items()}


def evaluate(
    suite: Suite, *, recommender: Recommender, hypothetical: Recommender | None = None
) -> dict[str, Any]:
    """Compare the policies on the held-out split: per class, overall, and against ``group``.

    ``fixed`` and ``group`` follow the configured order without and with failover. Within a
    class, the ``recommendation`` policy applies *recommender* once per distinct eligible
    set (the routes that pass hard eligibility, in configured order) and, when it abstains,
    leaves that set's configured order standing; *hypothetical* is reported the same way,
    apart.
    """
    observations = observations_from_tuning(suite)
    held_out = [case for case in suite.cases if case.split == HELD_OUT]
    sources: dict[str, Recommender] = {"recommendation": recommender}
    if hypothetical is not None:
        sources["hypothetical"] = hypothetical
    classes: dict[str, Any] = {}
    recommendations: dict[str, Any] = {}
    # Every policy keeps its row even when a split holds no cases, so the shape is stable.
    pooled: dict[str, list[CaseResult]] = {name: [] for name in _policy_names(sources)}
    intervals: list[outcome_stats.Interval] = []
    for task_class in _suite_classes(suite):
        cases = [case for case in held_out if case.task_class == task_class]
        if not cases:
            continue
        orders, failover, records = _plans(suite, task_class, cases, observations, sources)
        results = {
            name: [
                simulate(suite, case, orders[name][case.id], failover=failover[name])
                for case in cases
            ]
            for name in orders
        }
        block, found = _block(results, suite.seed)
        intervals.extend(found)
        classes[task_class] = {"cases": [case.id for case in cases], **block}
        recommendations[task_class] = records
        for name, rows in results.items():
            pooled[name].extend(rows)
    overall, found = _block(pooled, suite.seed)
    intervals.extend(found)
    statuses = Counter(interval.status for interval in intervals)
    report: dict[str, Any] = {
        "suiteVersion": suite.suite_version,
        "protocolVersion": suite.protocol_version,
        "seed": suite.seed,
        "reviewCostUsd": suite.review_cost_usd,
        "split": HELD_OUT,
        "claims": CLAIMS,
        "advisory": not intervals or any(interval.status != "ok" for interval in intervals),
        "intervalStatuses": {status: statuses.get(status, 0) for status in INTERVAL_STATUSES},
        "routes": [
            {
                "id": route.id,
                "harness": route.harness,
                "model": route.model,
                "local": route.local,
                "capUsd": route.cap_usd,
            }
            for route in suite.routes
        ],
        "group": list(suite.group),
        "caseCount": len(suite.cases),
        "heldOutCases": len(held_out),
        "policies": list(pooled),
        "recommendation": recommendations,
        "classes": classes,
        "overall": overall,
    }
    return _rounded_mapping(report)


# --- Report ---------------------------------------------------------------------------------


def _num(value: Any) -> str:
    if value is None:
        return "n/a"
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    text = f"{value:.6f}".rstrip("0").rstrip(".")
    return text or "0"


def _pct(value: Any) -> str:
    return "n/a" if value is None else f"{value * 100:.2f}%"


def _rate_cell(rate: Any, bounds: Any) -> str:
    if rate is None or bounds is None:
        return "n/a"
    return f"{_pct(rate)} [{_pct(bounds[0])}, {_pct(bounds[1])}]"


def _interval_cell(interval: Mapping[str, Any] | None) -> str:
    if interval is None:
        return "n/a (no cases)"
    if interval["point"] is None:
        return (
            f"unavailable ({interval['undefined']} of {interval['resamples']} resamples undefined)"
        )
    return f"{_num(interval['point'])} [{_num(interval['low'])}, {_num(interval['high'])}] ({interval['status']})"


def _cost_cell(cost: Mapping[str, Any]) -> str:
    value, low, high = cost["value"], cost["low"], cost["high"]
    if value is not None and low == high:
        return _num(value)
    if low is None or high is None:
        return "n/a"
    return f"{_num(value)} (bounds {_num(low)} to {_num(high)})"


def _table(headers: Sequence[str], rows: Sequence[Sequence[str]]) -> list[str]:
    def clean(cell: str) -> str:
        return cell.replace("|", "\\|")

    cells = [[clean(cell) for cell in row] for row in rows]
    widths = [
        max([len(header), *(len(row[index]) for row in cells)])
        for index, header in enumerate(headers)
    ]

    def line(values: Sequence[str]) -> str:
        padded = (value.ljust(width) for value, width in zip(values, widths, strict=True))
        return "| " + " | ".join(padded) + " |"

    return [
        line(list(headers)),
        "| " + " | ".join("-" * width for width in widths) + " |",
        *(line(row) for row in cells),
    ]


_SUMMARY_HEADERS = (
    "Policy",
    "Eligible",
    "Excluded",
    "Refused",
    "Accepted",
    "Acceptance (Wilson 95%)",
    "First-attempt (Wilson 95%)",
    "Cost per accepted",
    "Median ms",
    "p95 ms",
    "Timeouts",
    "Fix rounds",
    "Reversed",
)


def _summary_rows(policies: Mapping[str, Any]) -> list[list[str]]:
    rows = []
    for name, summary in policies.items():
        rows.append(
            [
                name,
                str(summary["eligible"]),
                str(summary["excluded"]),
                str(summary["refused"]),
                str(summary["accepted"]),
                _rate_cell(summary["acceptance"], summary["acceptanceWilson"]),
                _rate_cell(summary["firstAttemptAcceptance"], summary["firstAttemptWilson"]),
                _cost_cell(summary["costPerAccepted"]),
                _num(summary["medianMs"]),
                _num(summary["p95Ms"]),
                str(summary["timeouts"]),
                str(summary["fixRounds"]),
                str(summary["reversed"]),
            ]
        )
    return rows


_COMPARISON_HEADERS = (
    "Policy",
    "n",
    "Acceptance difference",
    "Cost ratio",
    "Cost bounds (unknown at 0, at cap)",
    "Median time ratio",
    "p95 time ratio",
    "Material rework",
    "Wins",
    "Losses",
    "Ties",
)


def _bounds_cell(bounds: Mapping[str, Any]) -> str:
    low, high = bounds["low"], bounds["high"]
    if low is None or high is None:
        return "n/a"
    if bounds["sameDirection"]:
        direction = "same direction"
    elif low == high:
        direction = "neutral, ratio 1"
    else:
        direction = "direction differs"
    return f"{_num(low)} to {_num(high)} ({direction})"


def _rework_cell(rework: Mapping[str, Any] | None) -> str:
    if rework is None:
        return "n/a (no cases)"
    if not rework["material"]:
        return "none"
    return "material: " + "; ".join(rework["reasons"])


def _comparison_rows(comparisons: Mapping[str, Any]) -> list[list[str]]:
    rows = []
    for name, comparison in comparisons.items():
        rows.append(
            [
                name,
                str(comparison["n"]),
                _interval_cell(comparison["acceptanceDifference"]),
                _interval_cell(comparison["costRatio"]),
                _bounds_cell(comparison["costBounds"]),
                _num(comparison["medianTimeRatio"]),
                _num(comparison["p95TimeRatio"]),
                _rework_cell(comparison["materialRework"]),
                str(comparison["wins"]),
                str(comparison["losses"]),
                str(comparison["ties"]),
            ]
        )
    return rows


def _refusal_cell(policies: Mapping[str, Any]) -> str:
    """Why each policy's eligible cases went unaccepted, by reason code."""
    parts = []
    for name, summary in policies.items():
        reasons = ", ".join(f"{reason} x{count}" for reason, count in summary["refusals"].items())
        parts.append(f"`{name}`: {reasons or 'none'}")
    return "; ".join(parts) + "."


_CASE_HEADERS = (
    "Class",
    "Case",
    "Policy",
    "Status",
    "Reason",
    "Launched",
    "Skipped",
    "Selected",
    "First attempt",
    "Cost USD",
    "Elapsed ms",
    "Fix rounds",
    "Reversed",
)


def _case_rows(results: Sequence[Mapping[str, Any]]) -> list[list[str]]:
    return [
        [
            row["class"],
            row["case"],
            row["policy"],
            row["status"],
            row["reason"],
            ", ".join(row["launched"]) or "-",
            ", ".join(f"{item['route']} ({item['reason']})" for item in row["skipped"]) or "-",
            row["selected"] or "-",
            "yes" if row["firstAttemptAccepted"] else "no",
            _num(row["costUsd"]),
            str(row["elapsedMs"]),
            str(row["fixRounds"]),
            "yes" if row["reversed"] else "no",
        ]
        for row in results
    ]


def render_markdown(report: Mapping[str, Any]) -> str:
    """Render an ``evaluate`` report as Markdown in a stable order.

    Every policy, class and case appears, whatever its result: lost, tied, inconclusive,
    unavailable and underpowered rows are all listed.
    """
    lines: list[str] = []
    add = lines.append
    statuses = report["intervalStatuses"]
    add("# Routing evaluation report")
    add("")
    add(
        f"- Suite `{report['suiteVersion']}`, protocol `{report['protocolVersion']}`, "
        f"seed `{report['seed']}`, review cost `${_num(report['reviewCostUsd'])}` per answered "
        f"attempt, split `{report['split']}`."
    )
    add(
        f"- Cases: {report['heldOutCases']} held-out of {report['caseCount']} in the suite. "
        "Tuning cases only feed the recommender."
    )
    add(f"- Claims: {report['claims']}.")
    add(
        "- Advisory: "
        + (
            f"yes. Intervals: {statuses['underpowered']} underpowered, "
            f"{statuses['inconclusive']} inconclusive, {statuses['unavailable']} unavailable, "
            f"{statuses['ok']} ok."
            if report["advisory"]
            else "no. Every interval is ok."
        )
    )
    add("")
    lines.extend(
        _table(
            ("Route", "Harness", "Model", "Local", "Cap USD"),
            [
                [
                    route["id"],
                    route["harness"],
                    route["model"],
                    "yes" if route["local"] else "no",
                    _num(route["capUsd"]),
                ]
                for route in report["routes"]
            ],
        )
    )
    add("")
    add("- Configured group order: " + " -> ".join(f"`{route}`" for route in report["group"]) + ".")
    add(
        "- Policies: `fixed` (first eligible member, no failover), `group` (baseline, with "
        "failover), `recommendation` (recommender order, configured order when it abstains), "
        "and `hypothetical` (same, reported apart, never an observed result)."
    )
    add("")

    add("## Recommender")
    add("")
    lines.extend(
        _table(
            (
                "Class",
                "Policy",
                "Abstained",
                "Reasons",
                "Order applied",
                "Eligible",
                "Cases",
            ),
            [
                [
                    task_class,
                    name,
                    "yes" if record["abstained"] else "no",
                    "; ".join(record["reasons"]) or "-",
                    " -> ".join(record["order"]) or "-",
                    " -> ".join(record["eligible"]) or "-",
                    ", ".join(record["cases"]) or "-",
                ]
                for task_class, by_policy in report["recommendation"].items()
                for name, records in by_policy.items()
                for record in records
            ],
        )
    )
    add("")

    for task_class, block in report["classes"].items():
        add(f"## {task_class}")
        add("")
        add(f"Held-out cases: {len(block['cases'])} ({', '.join(block['cases'])}).")
        add("")
        add("### Per policy")
        add("")
        lines.extend(_table(_SUMMARY_HEADERS, _summary_rows(block["policies"])))
        add("")
        add("Refusal reasons: " + _refusal_cell(block["policies"]))
        add("")
        add("### Against the `group` baseline")
        add("")
        lines.extend(_table(_COMPARISON_HEADERS, _comparison_rows(block["comparisons"])))
        add("")
        add("### Per case")
        add("")
        lines.extend(_table(_CASE_HEADERS, _case_rows(block["results"])))
        add("")

    add("## Overall")
    add("")
    add(f"Held-out cases: {report['heldOutCases']}.")
    add("")
    lines.extend(_table(_SUMMARY_HEADERS, _summary_rows(report["overall"]["policies"])))
    add("")
    add("Refusal reasons: " + _refusal_cell(report["overall"]["policies"]))
    add("")
    lines.extend(_table(_COMPARISON_HEADERS, _comparison_rows(report["overall"]["comparisons"])))
    add("")

    add("## Per-case verdicts against `group`")
    add("")
    add("By acceptance first, then cost. A pair whose costs are not both known is a tie.")
    add("")
    comparisons = report["overall"]["comparisons"]
    names = list(comparisons)
    policies = report["policies"]
    verdict_rows = []
    for task_class, block in report["classes"].items():
        results = block["results"]
        for index in range(0, len(results), len(policies)):
            row = results[index]
            if not names or row["case"] not in comparisons[names[0]]["perCase"]:
                continue
            verdicts = (comparisons[name]["perCase"][row["case"]] for name in names)
            verdict_rows.append([task_class, row["case"], *verdicts])
    lines.extend(_table(("Class", "Case", *names), verdict_rows))
    add("")
    return "\n".join(lines)


# --- Command line ---------------------------------------------------------------------------


class _UsageError(Exception):
    """A command line that ``main`` cannot read."""


_USAGE = "usage: evaluate_routing --suite DIR --out DIR [--json-only]"
_HELP = (
    f"{_USAGE}\n"
    "\n"
    "Offline routing evaluation over a fixture suite. No network, no provider.\n"
    "\n"
    "  --suite DIR   fixture suite directory\n"
    "  --out DIR     report output directory\n"
    "  --json-only   write report.json and skip report.md\n"
    "  -h, --help    show this help and exit\n"
)


def _parse_options(argv: Sequence[str]) -> tuple[Path, Path, bool]:
    """Read ``--suite DIR --out DIR [--json-only]`` into the suite, output directory and flag.

    The flags are read directly rather than with argparse: this module is not part of the
    ``pitwall`` command line, and an argparse declaration under ``src/pitwall/agents`` is
    inventoried as a ``pitwall`` argument surface that the CLI journey could never exercise.
    """
    values: dict[str, str] = {}
    json_only = False
    index = 0
    while index < len(argv):
        argument = argv[index]
        name, separator, value = argument.partition("=")
        if name in ("--suite", "--out"):
            if not separator:
                index += 1
                if index == len(argv):
                    raise _UsageError(f"argument {name}: expected one argument")
                value = argv[index]
            if not value:
                raise _UsageError(f"argument {name}: expected one argument")
            if name in values:
                raise _UsageError(f"argument {name} is given more than once")
            values[name] = value
        elif argument == "--json-only":
            json_only = True
        else:
            raise _UsageError(f"unrecognized argument: {argument}")
        index += 1
    missing = [name for name in ("--suite", "--out") if name not in values]
    if missing:
        raise _UsageError(f"the following arguments are required: {', '.join(missing)}")
    return Path(values["--suite"]), Path(values["--out"]), json_only


def main(argv: Sequence[str] | None = None) -> int:
    """``--suite DIR --out DIR [--json-only]``: write ``report.json`` and ``report.md``.

    Returns ``0`` when the reports are written, ``1`` when the suite is refused, and ``2``
    for an unreadable command line, an output directory inside the suite, or a report that
    cannot be written.
    """
    arguments = list(sys.argv[1:] if argv is None else argv)
    if "-h" in arguments or "--help" in arguments:
        print(_HELP)
        return 0
    try:
        suite_option, out_option, json_only = _parse_options(arguments)
    except _UsageError as exc:
        print(f"evaluate_routing: {exc}\n{_USAGE}", file=sys.stderr)
        return 2
    suite_dir = suite_option.resolve()
    out_dir = out_option.resolve()
    if out_dir == suite_dir or suite_dir in out_dir.parents:
        print(
            f"evaluate_routing: --out {out_dir} is inside the suite directory {suite_dir}; "
            "reports are written outside the suite",
            file=sys.stderr,
        )
        return 2
    try:
        suite = load_suite(suite_dir)
    except EvaluationError as exc:
        print(f"evaluate_routing: {exc}", file=sys.stderr)
        return 1
    # The observation recommender fills both slots (R22). The hypothetical policy drops the
    # evidence floor and the age limit, and evaluate reports it apart from the others.
    report = evaluate(
        suite,
        recommender=recommend.ObservationRecommender(),
        hypothetical=recommend.ObservationRecommender(floor=0, max_age_days=None),
    )
    try:
        out_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        json_path = out_dir / "report.json"
        json_path.write_text(
            json.dumps(report, indent=2, ensure_ascii=False, allow_nan=False) + "\n",
            encoding="utf-8",
        )
        print(json_path)
        if not json_only:
            markdown_path = out_dir / "report.md"
            markdown_path.write_text(render_markdown(report), encoding="utf-8")
            print(markdown_path)
    except OSError as exc:
        print(f"evaluate_routing: cannot write the report: {exc}", file=sys.stderr)
        return 2
    return 0
