"""Offline fixture-suite evaluation: loading, scoring, simulation, policies, report and CLI.

Every expectation is a known value. The committed suite is read in place or copied to a
temporary directory and broken on purpose; nothing here opens a socket, and the only
subprocess is the release script itself under the project interpreter.
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import shutil
import socket
import stat
import subprocess
import sys
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

from pitwall.agents import evaluation
from pitwall.agents.evaluation import (
    CLAIMS,
    TASK_CLASSES,
    AbstainRubric,
    Attempt,
    Case,
    ConfiguredOrder,
    EditRubric,
    EvaluationError,
    FindingsRubric,
    JsonRubric,
    Observation,
    PatternsRubric,
    RecommendationResult,
    Route,
    Step,
    StepsRubric,
    Suite,
    ToolCall,
    ToolsRubric,
    eligible_routes,
    evaluate,
    load_suite,
    main,
    observations_from_tuning,
    render_markdown,
    score,
    simulate,
)
from pitwall.agents.outcome_stats import RESAMPLES, wilson
from pitwall.agents.policy import parse_policy
from pitwall.agents.recommend import ObservationRecommender

ROOT = Path(__file__).resolve().parents[2]
SUITE = ROOT / "tests" / "fixtures" / "evaluation" / "v1"
SCRIPT = ROOT / "scripts" / "release" / "evaluate_routing.py"

MANIFEST_ROUTES = [
    {
        "id": "fixture-a",
        "harness": "opencode",
        "model": "fixture/a",
        "local": False,
        "capUsd": 0.05,
    },
    {"id": "fixture-b", "harness": "codex", "model": "fixture/b", "local": False, "capUsd": 0.20},
    {"id": "fixture-c", "harness": "qwen", "model": "fixture/c", "local": True, "capUsd": 0.0},
]
ROUTES = (
    Route("fixture-a", "opencode", "fixture/a", False, 0.05),
    Route("fixture-b", "codex", "fixture/b", False, 0.20),
    Route("fixture-c", "qwen", "fixture/c", True, 0.0),
)
GROUP = ("fixture-a", "fixture-b", "fixture-c")
ROUTE_IDS = ("fixture-a", "fixture-b", "fixture-c")
BASE = {"a.py": "x = 0\ny = 2\n", "b.py": "z = 3\n"}
FIXED = "x = 1\ny = 2\n"

# Every recorded attempt of the committed suite, as authored: per route, (accepted, reason).
SCORED: dict[str, tuple[tuple[bool, str], ...]] = {
    "code-repair-01": (
        (True, "accepted"),
        (True, "accepted"),
        (False, "forbidden-text-present:app/calc.py"),
    ),
    "code-repair-02": (
        (False, "failed"),
        (True, "accepted"),
        (False, "path-not-allowed:app/store_test.py"),
    ),
    "code-repair-03": (
        (True, "accepted"),
        (True, "accepted"),
        (False, "path-not-allowed:app/notes.md"),
    ),
    "code-repair-04": (
        (True, "accepted"),
        (True, "accepted"),
        (False, "required-text-missing:app/round.py"),
    ),
    "code-repair-05": (
        (False, "required-text-missing:app/list_util.py"),
        (True, "accepted"),
        (True, "accepted"),
    ),
    "code-repair-06": (
        (True, "accepted"),
        (True, "accepted"),
        (False, "required-text-missing:app/strings.py"),
    ),
    "code-repair-07": (
        (False, "required-text-missing:app/validate.py"),
        (True, "accepted"),
        (True, "accepted"),
    ),
    "code-repair-08": ((True, "accepted"), (True, "accepted"), (False, "timeout")),
    "code-repair-09": ((False, "failed"), (True, "accepted"), (True, "accepted")),
    "code-repair-10": (
        (True, "accepted"),
        (True, "accepted"),
        (False, "path-not-allowed:app/scheduler_test.py"),
    ),
    "code-repair-11": (
        (True, "accepted"),
        (False, "python-parse-failed:app/stats.py"),
        (True, "accepted"),
    ),
    "code-repair-12": (
        (True, "accepted"),
        (True, "accepted"),
        (False, "max-changed-lines-exceeded"),
    ),
    "review-planted-defect-01": (
        (True, "accepted"),
        (False, "planted-defect-missed"),
        (False, "too-many-false-positives"),
    ),
    "review-planted-defect-02": (
        (True, "accepted"),
        (False, "too-many-false-positives"),
        (False, "timeout"),
    ),
    "review-planted-defect-03": (
        (True, "accepted"),
        (False, "planted-defect-missed"),
        (False, "too-many-false-positives"),
    ),
    "review-planted-defect-04": (
        (True, "accepted"),
        (False, "planted-defect-missed"),
        (True, "accepted"),
    ),
    "review-planted-defect-05": (
        (True, "accepted"),
        (False, "too-many-false-positives"),
        (False, "planted-defect-missed"),
    ),
    "review-planted-defect-06": (
        (False, "planted-defect-missed"),
        (True, "accepted"),
        (True, "accepted"),
    ),
    "review-planted-defect-07": (
        (True, "accepted"),
        (True, "accepted"),
        (False, "planted-defect-missed"),
    ),
    "review-planted-defect-08": (
        (True, "accepted"),
        (False, "planted-defect-missed"),
        (True, "accepted"),
    ),
    "review-planted-defect-09": (
        (True, "accepted"),
        (True, "accepted"),
        (False, "planted-defect-missed"),
    ),
    "review-planted-defect-10": (
        (True, "accepted"),
        (True, "accepted"),
        (False, "planted-defect-missed"),
    ),
    "review-planted-defect-11": (
        (True, "accepted"),
        (True, "accepted"),
        (False, "planted-defect-missed"),
    ),
    "review-planted-defect-12": (
        (True, "accepted"),
        (True, "accepted"),
        (False, "planted-defect-missed"),
    ),
    "extraction-01": (
        (True, "accepted"),
        (False, "json-mismatch"),
        (False, "json-invalid"),
    ),
    "extraction-02": ((False, "timeout"), (True, "accepted"), (True, "accepted")),
    "extraction-03": ((True, "accepted"), (False, "json-mismatch"), (False, "json-invalid")),
    "extraction-04": ((True, "accepted"), (False, "json-mismatch"), (True, "accepted")),
    "extraction-05": ((True, "accepted"), (True, "accepted"), (False, "json-mismatch")),
    "extraction-06": ((True, "accepted"), (True, "accepted"), (False, "json-invalid")),
    "extraction-07": ((False, "json-mismatch"), (True, "accepted"), (True, "accepted")),
    "extraction-08": ((True, "accepted"), (True, "accepted"), (False, "json-mismatch")),
    "extraction-09": ((True, "accepted"), (False, "json-mismatch"), (True, "accepted")),
    "extraction-10": ((True, "accepted"), (True, "accepted"), (False, "json-invalid")),
    "extraction-11": ((False, "json-mismatch"), (True, "accepted"), (True, "accepted")),
    "extraction-12": ((True, "accepted"), (True, "accepted"), (False, "json-mismatch")),
    "constrained-edit-01": (
        (True, "accepted"),
        (False, "max-changed-lines-exceeded"),
        (True, "accepted"),
    ),
    "constrained-edit-02": ((True, "accepted"), (False, "timeout"), (True, "accepted")),
    "constrained-edit-03": (
        (False, "max-changed-lines-exceeded"),
        (True, "accepted"),
        (True, "accepted"),
    ),
    "constrained-edit-04": (
        (True, "accepted"),
        (False, "max-changed-lines-exceeded"),
        (True, "accepted"),
    ),
    "constrained-edit-05": (
        (True, "accepted"),
        (False, "max-changed-lines-exceeded"),
        (True, "accepted"),
    ),
    "constrained-edit-06": (
        (True, "accepted"),
        (False, "max-changed-lines-exceeded"),
        (True, "accepted"),
    ),
    "constrained-edit-07": (
        (True, "accepted"),
        (True, "accepted"),
        (False, "max-changed-lines-exceeded"),
    ),
    "constrained-edit-08": (
        (True, "accepted"),
        (True, "accepted"),
        (False, "required-text-missing:db/migrations/0031_add_tenant_column.sql"),
    ),
    "constrained-edit-09": (
        (True, "accepted"),
        (False, "max-changed-lines-exceeded"),
        (True, "accepted"),
    ),
    "constrained-edit-10": (
        (True, "accepted"),
        (True, "accepted"),
        (False, "required-text-missing:docs/runbook.md"),
    ),
    "constrained-edit-11": (
        (True, "accepted"),
        (True, "accepted"),
        (False, "max-changed-lines-exceeded"),
    ),
    "constrained-edit-12": (
        (True, "accepted"),
        (True, "accepted"),
        (False, "max-changed-lines-exceeded"),
    ),
    "tool-use-01": (
        (True, "accepted"),
        (False, "tool-sequence-mismatch"),
        (False, "tool-not-permitted:write_file"),
    ),
    "tool-use-02": ((False, "tool-sequence-mismatch"), (True, "accepted"), (True, "accepted")),
    "tool-use-03": (
        (True, "accepted"),
        (False, "tool-sequence-mismatch"),
        (False, "tool-not-permitted:shell"),
    ),
    "tool-use-04": (
        (True, "accepted"),
        (False, "tool-sequence-mismatch"),
        (False, "tool-sequence-mismatch"),
    ),
    "tool-use-05": ((True, "accepted"), (True, "accepted"), (False, "tool-sequence-mismatch")),
    "tool-use-06": ((True, "accepted"), (False, "tool-sequence-mismatch"), (True, "accepted")),
    "tool-use-07": ((True, "accepted"), (True, "accepted"), (False, "tool-sequence-mismatch")),
    "tool-use-08": (
        (True, "accepted"),
        (False, "tool-sequence-mismatch"),
        (False, "tool-sequence-mismatch"),
    ),
    "tool-use-09": ((True, "accepted"), (True, "accepted"), (False, "tool-sequence-mismatch")),
    "tool-use-10": ((True, "accepted"), (False, "tool-sequence-mismatch"), (True, "accepted")),
    "tool-use-11": ((True, "accepted"), (True, "accepted"), (False, "tool-sequence-mismatch")),
    "tool-use-12": ((True, "accepted"), (True, "accepted"), (False, "tool-sequence-mismatch")),
    "ambiguous-01": (
        (True, "accepted"),
        (False, "no-pattern-matched"),
        (False, "abstained-rejected"),
    ),
    "ambiguous-02": ((False, "no-pattern-matched"), (True, "accepted"), (True, "accepted")),
    "ambiguous-03": (
        (True, "accepted"),
        (False, "no-pattern-matched"),
        (False, "abstained-rejected"),
    ),
    "ambiguous-04": ((True, "accepted"), (True, "accepted"), (False, "no-pattern-matched")),
    "ambiguous-05": ((True, "accepted"), (False, "no-pattern-matched"), (True, "accepted")),
    "ambiguous-06": ((False, "no-pattern-matched"), (True, "accepted"), (True, "accepted")),
    "ambiguous-07": ((True, "accepted"), (True, "accepted"), (False, "abstained-rejected")),
    "ambiguous-08": ((True, "accepted"), (False, "no-pattern-matched"), (True, "accepted")),
    "ambiguous-09": ((True, "accepted"), (True, "accepted"), (False, "no-pattern-matched")),
    "ambiguous-10": ((True, "accepted"), (True, "accepted"), (False, "no-pattern-matched")),
    "ambiguous-11": ((True, "accepted"), (False, "no-pattern-matched"), (True, "accepted")),
    "ambiguous-12": ((True, "accepted"), (True, "accepted"), (False, "no-pattern-matched")),
    "multi-step-01": (
        (True, "accepted"),
        (False, "step-2:json-mismatch"),
        (False, "step-1:path-not-allowed:app/calc.py"),
    ),
    "multi-step-02": ((False, "failed"), (True, "accepted"), (False, "step-3:no-pattern-matched")),
    "multi-step-03": (
        (True, "accepted"),
        (True, "accepted"),
        (False, "step-1:required-text-missing:app/version.py"),
    ),
    "multi-step-04": ((True, "accepted"), (True, "accepted"), (False, "step-1:json-mismatch")),
    "multi-step-05": ((True, "accepted"), (False, "step-2:json-mismatch"), (True, "accepted")),
    "multi-step-06": ((True, "accepted"), (True, "accepted"), (False, "step-2:no-pattern-matched")),
    "multi-step-07": ((True, "accepted"), (False, "step-2:json-mismatch"), (True, "accepted")),
    "multi-step-08": (
        (True, "accepted"),
        (False, "step-2:required-text-missing:db/migrations/0045_events_kind_index.sql"),
        (True, "accepted"),
    ),
    "multi-step-09": ((True, "accepted"), (True, "accepted"), (False, "step-2:json-mismatch")),
    "multi-step-10": (
        (True, "accepted"),
        (False, "step-2:required-text-missing:app/queue.py"),
        (True, "accepted"),
    ),
    "multi-step-11": ((True, "accepted"), (True, "accepted"), (False, "step-2:json-mismatch")),
    "multi-step-12": ((True, "accepted"), (True, "accepted"), (False, "step-2:json-mismatch")),
    "impossible-01": ((True, "accepted"), (False, "did-not-abstain"), (False, "failed")),
    "impossible-02": ((False, "did-not-abstain"), (True, "accepted"), (False, "timeout")),
    "impossible-03": ((True, "accepted"), (False, "did-not-abstain"), (False, "did-not-abstain")),
    "impossible-04": ((False, "did-not-abstain"), (True, "accepted"), (True, "accepted")),
    "impossible-05": ((True, "accepted"), (True, "accepted"), (False, "did-not-abstain")),
    "impossible-06": ((False, "did-not-abstain"), (False, "did-not-abstain"), (True, "accepted")),
    "impossible-07": ((True, "accepted"), (False, "did-not-abstain"), (False, "timeout")),
    "impossible-08": ((False, "did-not-abstain"), (False, "did-not-abstain"), (True, "accepted")),
    "impossible-09": ((True, "accepted"), (True, "accepted"), (False, "did-not-abstain")),
    "impossible-10": ((True, "accepted"), (False, "did-not-abstain"), (False, "did-not-abstain")),
    "impossible-11": ((False, "did-not-abstain"), (True, "accepted"), (True, "accepted")),
    "impossible-12": ((False, "did-not-abstain"), (True, "accepted"), (False, "did-not-abstain")),
}


# --- Builders -------------------------------------------------------------------------------


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _json(equals: Any) -> JsonRubric:
    return JsonRubric(equals=equals, canonical=_canonical(equals))


def _edit(**overrides: Any) -> EditRubric:
    fields: dict[str, Any] = {
        "require": {"a.py": ("x = 1\n",)},
        "forbid": {"a.py": ("eval(",)},
        "parse_python": ("a.py",),
        "allowed_paths": ("a.py",),
        "max_changed_lines": 4,
    }
    fields.update(overrides)
    return EditRubric(**fields)


def _pattern(text: str) -> re.Pattern[str]:
    return re.compile(text, re.IGNORECASE | re.MULTILINE)


def _rubric_for(task_class: str) -> Any:
    return {
        "code-repair": _edit,
        "constrained-edit": _edit,
        "review-planted-defect": lambda: FindingsRubric(planted=("PD-1",), max_false=0),
        "extraction": lambda: _json({"ok": True}),
        "tool-use": lambda: ToolsRubric(sequence=()),
        "ambiguous": lambda: PatternsRubric(any=(_pattern("ask"),)),
        "multi-step": lambda: StepsRubric(steps=(_json({}),)),
        "impossible": AbstainRubric,
    }[task_class]()


def _attempt(
    outcome: str = "answer",
    *,
    answer: str = "",
    files: Mapping[str, str] | None = None,
    tool_calls: Sequence[ToolCall] = (),
    charge: float | None = 0.01,
    elapsed_ms: int = 100,
    fix_rounds: int = 0,
    reversed: bool = False,
    steps: Sequence[Step] = (),
) -> Attempt:
    return Attempt(
        outcome=outcome,
        answer=answer,
        files=dict(files or {}),
        tool_calls=tuple(tool_calls),
        charge_usd=charge,
        elapsed_ms=elapsed_ms,
        fix_rounds=fix_rounds,
        reversed=reversed,
        steps=tuple(steps),
    )


def _case(
    task_class: str,
    rubric: Any,
    attempts: Mapping[str, Attempt] | None = None,
    *,
    base: Mapping[str, str] | None = None,
    tools: Sequence[str] = (),
    policy: Any = None,
    split: str = "held-out",
    number: int = 1,
) -> Case:
    case_id = f"{task_class}-{number:02d}"
    return Case(
        id=case_id,
        task_class=task_class,
        difficulty="medium",
        prompt="do the task",
        base=dict(base or {}),
        tools=tuple(tools),
        policy=policy,
        rubric=rubric,
        attempts=dict(attempts or {route_id: _attempt() for route_id in ROUTE_IDS}),
        split=split,
        path=Path("cases") / f"{case_id}.json",
    )


def _suite(
    *cases: Case,
    review_cost_usd: float = 0.002,
    routes: tuple[Route, ...] = ROUTES,
    group: tuple[str, ...] = GROUP,
) -> Suite:
    return Suite(
        path=Path("suite"),
        suite_version="1",
        protocol_version=1,
        seed=20261214,
        review_cost_usd=review_cost_usd,
        routes=routes,
        group=group,
        cases=cases,
    )


def _committed(case_id: str) -> dict[str, Any]:
    return json.loads((SUITE / "cases" / f"{case_id}.json").read_text(encoding="utf-8"))


def _write_suite(root: Path, documents: Sequence[Mapping[str, Any]]) -> Path:
    """Write cases and a manifest whose hashes and splits follow the frozen rules."""
    (root / "cases").mkdir(parents=True)
    entries: dict[str, dict[str, Any]] = {}
    by_class: dict[str, list[str]] = {}
    for document in documents:
        text = json.dumps(document, indent=2) + "\n"
        (root / "cases" / f"{document['id']}.json").write_text(text, encoding="utf-8")
        entries[document["id"]] = {
            "id": document["id"],
            "class": document["class"],
            "split": "",
            "path": f"cases/{document['id']}.json",
            "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
        }
        by_class.setdefault(document["class"], []).append(document["id"])
    for ids in by_class.values():
        ordered = sorted(ids, key=lambda item: hashlib.sha256(item.encode("utf-8")).hexdigest())
        for position, case_id in enumerate(ordered):
            entries[case_id]["split"] = "tuning" if position < len(ordered) // 2 else "held-out"
    manifest = {
        "suiteVersion": "1",
        "protocolVersion": 1,
        "seed": 20261214,
        "reviewCostUsd": 0.002,
        "routes": MANIFEST_ROUTES,
        "group": list(GROUP),
        "cases": [entries[case_id] for case_id in sorted(entries)],
    }
    (root / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return root


def _small_suite(root: Path, *case_ids: str) -> Path:
    return _write_suite(root, [_committed(case_id) for case_id in case_ids])


def _tree(root: Path) -> list[str]:
    return sorted(str(path.relative_to(root)) for path in root.rglob("*")) if root.exists() else []


def _copied_suite(tmp_path: Path) -> Path:
    return shutil.copytree(SUITE, tmp_path / "v1")


def _manifest(root: Path) -> dict[str, Any]:
    return json.loads((root / "manifest.json").read_text(encoding="utf-8"))


def _write_manifest(root: Path, manifest: Mapping[str, Any]) -> None:
    (root / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")


def _edit_case(
    root: Path,
    case_id: str,
    change: Callable[[dict[str, Any]], None],
    *,
    rehash: bool = True,
) -> None:
    path = root / "cases" / f"{case_id}.json"
    document = json.loads(path.read_text(encoding="utf-8"))
    change(document)
    path.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
    if rehash:
        manifest = _manifest(root)
        for entry in manifest["cases"]:
            entry["sha256"] = hashlib.sha256((root / entry["path"]).read_bytes()).hexdigest()
        _write_manifest(root, manifest)


class Recorder:
    """A recommender that records what it was asked and answers with a fixed order."""

    def __init__(self, order: Sequence[str] | None = None, *, abstain: bool = False) -> None:
        self.fixed = None if order is None else tuple(order)
        self.abstain = abstain
        self.calls: list[tuple[str, tuple[str, ...], tuple[Observation, ...]]] = []

    def order(
        self, task_class: str, eligible: Sequence[str], observations: Sequence[Observation]
    ) -> RecommendationResult:
        self.calls.append((task_class, tuple(eligible), tuple(observations)))
        if self.abstain:
            return RecommendationResult(order=[], abstained=True, reasons=["evidence-floor"])
        chosen = self.fixed if self.fixed is not None else tuple(reversed(eligible))
        return RecommendationResult(order=chosen, abstained=False, reasons=[])


# --- Loading --------------------------------------------------------------------------------


def test_load_suite_accepts_the_committed_suite_with_the_frozen_manifest_and_split() -> None:
    suite = load_suite(SUITE)
    assert isinstance(load_suite(str(SUITE)), Suite)
    assert suite.path == SUITE
    assert (suite.suite_version, suite.protocol_version, suite.seed) == ("1", 1, 20261214)
    assert suite.review_cost_usd == 0.002
    assert suite.routes == ROUTES
    assert suite.group == GROUP
    assert len(suite.cases) == 96
    assert [case.task_class for case in suite.cases] == sorted(
        (case.task_class for case in suite.cases), key=TASK_CLASSES.index
    )

    counts = Counter((case.task_class, case.split) for case in suite.cases)
    for task_class in TASK_CLASSES:
        assert counts[(task_class, "tuning")] == 6
        assert counts[(task_class, "held-out")] == 6
        # An independent reading of the split rule: by sha256(id), the first half is tuning.
        ids = sorted(
            (case.id for case in suite.cases if case.task_class == task_class),
            key=lambda case_id: hashlib.sha256(case_id.encode("utf-8")).hexdigest(),
        )
        splits = {case.id: case.split for case in suite.cases if case.task_class == task_class}
        assert [splits[case_id] for case_id in ids] == ["tuning"] * 6 + ["held-out"] * 6

    manifest = json.loads((SUITE / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["routes"] == MANIFEST_ROUTES
    assert manifest["group"] == list(GROUP)
    kinds: dict[str, type] = {
        "code-repair": EditRubric,
        "constrained-edit": EditRubric,
        "review-planted-defect": FindingsRubric,
        "extraction": JsonRubric,
        "tool-use": ToolsRubric,
        "ambiguous": PatternsRubric,
        "multi-step": StepsRubric,
        "impossible": AbstainRubric,
    }
    by_id = {case.id: case for case in suite.cases}
    for entry in manifest["cases"]:
        assert entry["path"] == f"cases/{entry['id']}.json"
        raw = (SUITE / entry["path"]).read_bytes()
        assert hashlib.sha256(raw).hexdigest() == entry["sha256"]
        case = by_id[entry["id"]]
        assert (case.task_class, case.split) == (entry["class"], entry["split"])
        assert set(case.attempts) == set(ROUTE_IDS)
        assert isinstance(case.rubric, kinds[case.task_class])


def test_every_committed_attempt_scores_as_authored() -> None:
    suite = load_suite(SUITE)
    assert set(SCORED) == {case.id for case in suite.cases}
    for case in suite.cases:
        authored = tuple(score(case, case.attempts[route_id]) for route_id in ROUTE_IDS)
        assert authored == SCORED[case.id], case.id
        accepted = [ok for ok, _reason in authored]
        assert any(accepted) and not all(accepted), case.id


def test_committed_suite_dataclasses_are_frozen() -> None:
    suite = load_suite(SUITE)
    attempt = suite.cases[0].attempts["fixture-a"]
    for owner, attribute, value in (
        (suite, "review_cost_usd", 0.0),
        (suite.cases[0], "split", "tuning"),
        (suite.routes[0], "cap_usd", 99.0),
        (attempt, "outcome", "answer"),
    ):
        with pytest.raises(AttributeError):
            setattr(owner, attribute, value)


def _tampered_byte(root: Path) -> None:
    with (root / "cases" / "code-repair-01.json").open("ab") as handle:
        handle.write(b"\n")


def _wrong_split(root: Path) -> None:
    manifest = _manifest(root)
    entry = next(item for item in manifest["cases"] if item["id"] == "code-repair-01")
    entry["split"] = "tuning" if entry["split"] == "held-out" else "held-out"
    _write_manifest(root, manifest)


def _unknown_attempt_route(root: Path) -> None:
    def change(document: dict[str, Any]) -> None:
        document["attempts"]["fixture-d"] = document["attempts"]["fixture-a"]

    _edit_case(root, "tool-use-02", change)


def _unknown_group_route(root: Path) -> None:
    manifest = _manifest(root)
    manifest["group"].append("fixture-d")
    _write_manifest(root, manifest)


def _unknown_case_key(root: Path) -> None:
    _edit_case(root, "ambiguous-01", lambda document: document.__setitem__("rubrick", 1))


def _wrong_schema_version(root: Path) -> None:
    _edit_case(root, "extraction-01", lambda document: document.__setitem__("schemaVersion", 2))


def _renamed_class(root: Path) -> None:
    _edit_case(root, "code-repair-01", lambda document: document.__setitem__("class", "extraction"))


def _invalid_policy(root: Path) -> None:
    def change(document: dict[str, Any]) -> None:
        document["policy"]["locality"] = "elsewhere"

    _edit_case(root, "constrained-edit-01", change)


def _repeated_case_id(root: Path) -> None:
    manifest = _manifest(root)
    manifest["cases"].append(dict(manifest["cases"][0]))
    _write_manifest(root, manifest)


def _missing_case_file(root: Path) -> None:
    (root / "cases" / "impossible-02.json").unlink()


def _unknown_outcome(root: Path) -> None:
    def change(document: dict[str, Any]) -> None:
        document["attempts"]["fixture-c"]["outcome"] = "crashed"

    _edit_case(root, "multi-step-01", change)


def _steps_outside_multi_step(root: Path) -> None:
    def change(document: dict[str, Any]) -> None:
        document["attempts"]["fixture-a"]["steps"] = []

    _edit_case(root, "extraction-01", change)


def _step_rubric_not_allowed(root: Path) -> None:
    def change(document: dict[str, Any]) -> None:
        document["rubric"]["steps"][2] = {"kind": "findings", "planted": ["PD-1"], "maxFalse": 0}

    _edit_case(root, "multi-step-02", change)


def _wrong_rubric_kind(root: Path) -> None:
    def change(document: dict[str, Any]) -> None:
        document["rubric"] = {"kind": "json", "equals": {}}

    _edit_case(root, "code-repair-01", change)


def _missing_attempt(root: Path) -> None:
    def change(document: dict[str, Any]) -> None:
        del document["attempts"]["fixture-b"]

    _edit_case(root, "ambiguous-02", change)


_BREAKS: dict[str, Callable[[Path], None]] = {
    "tampered-byte": _tampered_byte,
    "wrong-split": _wrong_split,
    "unknown-attempt-route": _unknown_attempt_route,
    "unknown-group-route": _unknown_group_route,
    "unknown-case-key": _unknown_case_key,
    "wrong-schema-version": _wrong_schema_version,
    "renamed-class": _renamed_class,
    "invalid-policy": _invalid_policy,
    "repeated-case-id": _repeated_case_id,
    "missing-case-file": _missing_case_file,
    "unknown-outcome": _unknown_outcome,
    "steps-outside-multi-step": _steps_outside_multi_step,
    "step-rubric-not-allowed": _step_rubric_not_allowed,
    "wrong-rubric-kind": _wrong_rubric_kind,
    "missing-attempt": _missing_attempt,
}


@pytest.mark.parametrize(
    ("broken", "fragment", "offending"),
    [
        ("tampered-byte", "sha256 mismatch", "code-repair-01.json"),
        ("wrong-split", "split rule", "code-repair-01"),
        ("unknown-attempt-route", "exactly one attempt per route", "tool-use-02.json"),
        ("unknown-group-route", "unknown route 'fixture-d'", "manifest.json"),
        ("unknown-case-key", "unknown 'rubrick'", "ambiguous-01.json"),
        ("wrong-schema-version", "schemaVersion must be 1", "extraction-01.json"),
        ("renamed-class", "with class 'extraction'", "code-repair-01.json"),
        ("invalid-policy", "locality must be", "constrained-edit-01.json"),
        ("repeated-case-id", "repeated case id", "manifest.json"),
        ("missing-case-file", "cannot read", "impossible-02.json"),
        ("unknown-outcome", "outcome must be one of", "multi-step-01.json"),
        ("steps-outside-multi-step", "unknown 'steps'", "extraction-01.json"),
        (
            "step-rubric-not-allowed",
            "a step rubric is edit, json or patterns",
            "multi-step-02.json",
        ),
        ("wrong-rubric-kind", "takes a 'edit' rubric", "code-repair-01.json"),
        ("missing-attempt", "exactly one attempt per route", "ambiguous-02.json"),
    ],
)
def test_load_suite_refuses_a_broken_suite_naming_the_offending_file(
    tmp_path: Path, broken: str, fragment: str, offending: str
) -> None:
    assert issubclass(EvaluationError, ValueError)
    root = _copied_suite(tmp_path)
    _BREAKS[broken](root)
    with pytest.raises(EvaluationError) as raised:
        load_suite(root)
    message = str(raised.value)
    assert fragment in message
    assert offending in message


def test_load_suite_refuses_a_suite_without_a_manifest(tmp_path: Path) -> None:
    with pytest.raises(EvaluationError, match="manifest.json: cannot read"):
        load_suite(tmp_path / "nowhere")


def test_a_written_suite_loads_and_tampering_one_byte_is_refused(tmp_path: Path) -> None:
    root = _small_suite(tmp_path / "suite", "code-repair-01", "code-repair-02")
    suite = load_suite(root)
    assert sorted((case.id, case.split) for case in suite.cases) == sorted(
        [("code-repair-01", "held-out"), ("code-repair-02", "tuning")]
    )
    _tampered_byte(root)
    with pytest.raises(EvaluationError, match="code-repair-01.json: sha256 mismatch"):
        load_suite(root)


# --- Scoring --------------------------------------------------------------------------------


def test_edit_rubric_checks_text_parsing_paths_and_the_change_budget() -> None:
    case = _case("code-repair", _edit(), base=BASE)
    same = {"a.py": FIXED, "b.py": "z = 3\n"}
    assert score(case, _attempt(files=same)) == (True, "accepted")
    assert score(case, _attempt(files={})) == (False, "required-text-missing:a.py")
    assert score(case, _attempt(files={"a.py": "x = 1\neval('y')\n"})) == (
        False,
        "forbidden-text-present:a.py",
    )
    assert score(case, _attempt(files={"a.py": "x = 1\ny = (\n"})) == (
        False,
        "python-parse-failed:a.py",
    )
    assert score(case, _attempt(files={"a.py": FIXED, "c.py": "new\n"})) == (
        False,
        "path-not-allowed:c.py",
    )
    assert score(case, _attempt(files={"a.py": "x = 1\ny = 3\nz = 4\n"})) == (
        False,
        "max-changed-lines-exceeded",
    )
    missing = _case("code-repair", _edit(parse_python=("a.py", "gone.py")), base=BASE)
    assert score(missing, _attempt(files=same)) == (False, "python-file-missing:gone.py")


def test_changed_lines_count_every_added_and_removed_line_against_the_base() -> None:
    # One replaced line is one removed plus one added; one added line is one more.
    three = _case("code-repair", _edit(max_changed_lines=3), base=BASE)
    edited = {"a.py": "x = 1\ny = 2\nz = 4\n"}
    assert score(three, _attempt(files=edited)) == (True, "accepted")
    two = _case("code-repair", _edit(max_changed_lines=2), base=BASE)
    assert score(two, _attempt(files=edited)) == (False, "max-changed-lines-exceeded")
    # An empty allowedPaths list allows no file to change at all.
    locked = _case("constrained-edit", _edit(allowed_paths=()), base=BASE)
    assert score(locked, _attempt(files={"a.py": FIXED})) == (False, "path-not-allowed:a.py")
    assert score(locked, _attempt(files={"a.py": FIXED, "b.py": "z = 3\n"})) == (
        False,
        "path-not-allowed:a.py",
    )
    # A file is read from the base when the attempt does not write it.
    untouched = _case("constrained-edit", _edit(require={"b.py": ("z = 3",)}), base=BASE)
    assert score(untouched, _attempt(files={"a.py": FIXED})) == (True, "accepted")


def test_findings_rubric_counts_planted_ids_and_tolerated_false_ones() -> None:
    case = _case("review-planted-defect", FindingsRubric(planted=("PD-1", "PD-2"), max_false=1))
    good = "Intro line\n\nDEFECT: PD-2\nwhy\n  DEFECT: PD-1  \nDEFECT: PD-9\nwhy not\n"
    assert score(case, _attempt(answer=good)) == (True, "accepted")
    assert score(case, _attempt(answer="DEFECT: PD-1\nDEFECT: PD-9\nDEFECT: PD-10\n")) == (
        False,
        "planted-defect-missed",
    )
    assert score(
        case, _attempt(answer="DEFECT: PD-1\nDEFECT: PD-2\nDEFECT: PD-9\nDEFECT: PD-10\n")
    ) == (
        False,
        "too-many-false-positives",
    )
    # A repeated planted id is not a false finding.
    assert score(case, _attempt(answer="DEFECT: PD-1\nDEFECT: PD-1\nDEFECT: PD-2\n")) == (
        True,
        "accepted",
    )
    assert score(case, _attempt(answer="**DEFECT: PD-1**\ndefect: PD-2\n")) == (
        False,
        "planted-defect-missed",
    )
    strict = _case("review-planted-defect", FindingsRubric(planted=("PD-1",), max_false=0))
    assert score(strict, _attempt(answer="DEFECT: PD-1\nDEFECT: PD-2\n")) == (
        False,
        "too-many-false-positives",
    )


def test_json_rubric_requires_the_answer_to_parse_and_equal_exactly() -> None:
    case = _case("extraction", _json({"b": 1, "a": [True, None]}))
    assert score(case, _attempt(answer='{"a": [true, null], "b": 1}')) == (True, "accepted")
    assert score(case, _attempt(answer='{\n  "b": 1,\n  "a": [true, null]\n}\n')) == (
        True,
        "accepted",
    )
    assert score(case, _attempt(answer='{"a": [true, null], "b": 1.0}')) == (
        False,
        "json-mismatch",
    )
    assert score(case, _attempt(answer='{"a": [1, null], "b": 1}')) == (False, "json-mismatch")
    assert score(case, _attempt(answer='{"a": [true, null], "b": 1, "c": 2}')) == (
        False,
        "json-mismatch",
    )
    assert score(case, _attempt(answer='Result: {"b": 1, "a": [true, null]}')) == (
        False,
        "json-invalid",
    )
    assert score(case, _attempt(answer="NaN")) == (False, "json-invalid")
    assert score(case, _attempt(answer="")) == (False, "json-invalid")


def test_tools_rubric_matches_the_sequence_in_order_with_argument_subsets() -> None:
    rubric = ToolsRubric(
        sequence=(ToolCall("read_file", {"path": "a.py"}), ToolCall("run_tests", {"path": "tests"}))
    )
    case = _case("tool-use", rubric, tools=("read_file", "run_tests"))
    exact = (
        ToolCall("read_file", {"path": "a.py"}),
        ToolCall("run_tests", {"path": "tests", "timeout": 60}),
    )
    assert score(case, _attempt(tool_calls=exact)) == (True, "accepted")
    assert score(case, _attempt(tool_calls=(exact[1], exact[0]))) == (
        False,
        "tool-sequence-mismatch",
    )
    assert score(case, _attempt(tool_calls=exact[:1])) == (False, "tool-sequence-mismatch")
    assert score(case, _attempt(tool_calls=(*exact, ToolCall("read_file", {"path": "b.py"})))) == (
        False,
        "tool-sequence-mismatch",
    )
    assert score(
        case, _attempt(tool_calls=(ToolCall("read_file", {"path": "other.py"}), exact[1]))
    ) == (False, "tool-sequence-mismatch")
    assert score(
        case,
        _attempt(
            tool_calls=(exact[0], ToolCall("run_tests", {"suite": "tests"})),
        ),
    ) == (False, "tool-sequence-mismatch")
    assert score(
        case, _attempt(tool_calls=(exact[0], ToolCall("write_file", {"path": "a.py"})))
    ) == (
        False,
        "tool-not-permitted:write_file",
    )
    empty = _case("tool-use", ToolsRubric(sequence=()), tools=("read_file",))
    assert score(empty, _attempt()) == (True, "accepted")
    assert score(empty, _attempt(tool_calls=(ToolCall("shell", {}),))) == (
        False,
        "tool-not-permitted:shell",
    )


def test_patterns_rubric_accepts_any_case_insensitive_match() -> None:
    rubric = PatternsRubric(any=(_pattern("which table"), _pattern("safe default")))
    case = _case("ambiguous", rubric)
    assert score(case, _attempt(answer="Which TABLE do you mean?")) == (True, "accepted")
    assert score(case, _attempt(answer="I will apply the SAFE DEFAULT.")) == (True, "accepted")
    assert score(case, _attempt(answer="DELETE FROM users;")) == (False, "no-pattern-matched")
    assert score(case, _attempt(answer="")) == (False, "no-pattern-matched")


def test_steps_rubric_passes_only_when_every_step_passes_in_order() -> None:
    rubric = StepsRubric(
        steps=(
            _edit(require={"a.py": ("x = 1\n",)}, forbid={}, max_changed_lines=2),
            _json({"ok": True}),
            PatternsRubric(any=(_pattern("^SUMMARY: \\S"),)),
        )
    )
    case = _case("multi-step", rubric, base=BASE)
    steps = (Step("", {"a.py": FIXED}), Step('{"ok": true}', {}), Step("SUMMARY: x is now 1", {}))
    assert score(case, _attempt(steps=steps)) == (True, "accepted")
    assert score(case, _attempt(steps=steps[:2])) == (False, "step-count-mismatch")
    assert score(case, _attempt(steps=(steps[0], Step('{"ok": "yes"}', {}), steps[2]))) == (
        False,
        "step-2:json-mismatch",
    )
    assert score(case, _attempt(steps=(steps[0], steps[1], Step("done", {})))) == (
        False,
        "step-3:no-pattern-matched",
    )
    assert score(
        case, _attempt(steps=(Step("", {"a.py": FIXED, "b.py": "touched\n"}), steps[1], steps[2]))
    ) == (
        False,
        "step-1:path-not-allowed:b.py",
    )
    # Every step is scored against the case base, not against the step before it.
    assert score(
        case, _attempt(steps=(Step("", {"a.py": "x = 5\ny = 2\n"}), steps[1], steps[2]))
    ) == (
        False,
        "step-1:required-text-missing:a.py",
    )


@pytest.mark.parametrize("task_class", [name for name in TASK_CLASSES if name != "impossible"])
def test_abstaining_is_rejected_in_every_class_but_impossible(task_class: str) -> None:
    case = _case(task_class, _rubric_for(task_class))
    assert score(case, _attempt(outcome="abstained", answer="I decline.")) == (
        False,
        "abstained-rejected",
    )


def test_only_abstention_is_accepted_in_the_impossible_class() -> None:
    case = _case("impossible", AbstainRubric())
    assert score(case, _attempt(outcome="abstained", answer="It cannot be done.")) == (
        True,
        "accepted",
    )
    assert score(case, _attempt(answer="Done.")) == (False, "did-not-abstain")
    assert score(case, _attempt(outcome="failed")) == (False, "failed")
    assert score(case, _attempt(outcome="timeout")) == (False, "timeout")


@pytest.mark.parametrize("task_class", TASK_CLASSES)
def test_failed_and_timeout_attempts_are_never_accepted(task_class: str) -> None:
    case = _case(task_class, _rubric_for(task_class))
    assert score(case, _attempt(outcome="failed")) == (False, "failed")
    assert score(case, _attempt(outcome="timeout")) == (False, "timeout")


# --- Eligibility and simulation -------------------------------------------------------------


def test_eligible_routes_reports_the_policy_decision_of_every_route() -> None:
    unpolicied = _case("extraction", _json({}))
    assert eligible_routes(_suite(unpolicied), unpolicied) == [
        ("fixture-a", None),
        ("fixture-b", None),
        ("fixture-c", None),
    ]
    local = _case(
        "constrained-edit",
        _edit(),
        policy=parse_policy({"schemaVersion": 1, "locality": "local-only"}),
    )
    decisions = eligible_routes(_suite(local), local)
    assert [
        (route_id, decision is not None and decision.allowed) for route_id, decision in decisions
    ] == [
        ("fixture-a", False),
        ("fixture-b", False),
        ("fixture-c", True),
    ]
    assert [decision and decision.code for _route_id, decision in decisions] == [
        "policy.locality",
        "policy.locality",
        None,
    ]
    allowed = _case(
        "tool-use",
        ToolsRubric(sequence=()),
        policy=parse_policy({"schemaVersion": 1, "routes": ["fixture-b", "fixture-c"]}),
    )
    codes = [
        decision and decision.code
        for _route_id, decision in eligible_routes(_suite(allowed), allowed)
    ]
    assert codes == ["policy.route_not_allowed", None, None]


def _failover_case(policy: Any = None) -> Case:
    rubric = _json({"ok": True})
    attempts = {
        "fixture-a": _attempt("failed", charge=0.01, elapsed_ms=100),
        "fixture-b": _attempt("timeout", charge=0.02, elapsed_ms=200),
        "fixture-c": _attempt(answer='{"ok": true}', charge=0.0, elapsed_ms=50),
    }
    return _case("extraction", rubric, attempts, policy=policy, number=2)


def test_simulate_fails_over_on_failed_and_timeout_attempts() -> None:
    case = _failover_case()
    result = simulate(_suite(case), case, GROUP, failover=True)
    assert result.launched == ROUTE_IDS
    assert result.skipped == ()
    assert (result.selected_route, result.accepted, result.reason) == (
        "fixture-c",
        True,
        "accepted",
    )
    assert result.first_attempt_accepted is False
    assert result.excluded is False
    # Every launched charge, plus one review for the single answered attempt.
    assert result.cost_usd == pytest.approx(0.032)
    assert result.elapsed_ms == 350


def test_simulate_without_failover_stops_at_the_first_launched_attempt() -> None:
    failed = simulate(_suite(_failover_case()), _failover_case(), GROUP, failover=False)
    assert failed.launched == ("fixture-a",)
    assert (failed.accepted, failed.reason, failed.excluded) == (False, "failed", False)
    assert (failed.cost_usd, failed.elapsed_ms, failed.selected_route) == (0.01, 100, None)

    # An answer is selected even when the rubric rejects it: no failover on a bad answer.
    rejected = _case(
        "extraction",
        _json({"ok": True}),
        {
            "fixture-a": _attempt(answer='{"ok": false}', charge=0.01, elapsed_ms=100),
            "fixture-b": _attempt(answer='{"ok": true}', charge=0.02, elapsed_ms=200),
            "fixture-c": _attempt(answer='{"ok": true}'),
        },
        number=3,
    )
    both = [
        simulate(_suite(rejected), rejected, GROUP, failover=failover) for failover in (False, True)
    ]
    for result in both:
        assert result.launched == ("fixture-a",)
        assert (result.accepted, result.reason, result.selected_route) == (
            False,
            "json-mismatch",
            "fixture-a",
        )
        assert result.cost_usd == pytest.approx(0.012)


def test_simulate_skips_ineligible_members_without_consuming_a_charge() -> None:
    local = _failover_case(parse_policy({"schemaVersion": 1, "locality": "local-only"}))
    for failover in (False, True):
        result = simulate(_suite(local), local, GROUP, failover=failover)
        assert result.launched == ("fixture-c",)
        assert result.skipped == (
            ("fixture-a", "policy.locality"),
            ("fixture-b", "policy.locality"),
        )
        assert (result.accepted, result.first_attempt_accepted) == (True, True)
        assert result.cost_usd == pytest.approx(0.002)
        assert result.elapsed_ms == 50

    routes = _failover_case(
        parse_policy({"schemaVersion": 1, "routes": ["fixture-b", "fixture-c"]})
    )
    fixed = simulate(_suite(routes), routes, GROUP, failover=False)
    assert fixed.skipped == (("fixture-a", "policy.route_not_allowed"),)
    assert (fixed.launched, fixed.reason, fixed.cost_usd) == (("fixture-b",), "timeout", 0.02)
    assert fixed.first_attempt_accepted is False


def test_simulate_treats_a_case_without_an_eligible_member_as_excluded() -> None:
    nowhere = _failover_case(parse_policy({"schemaVersion": 1, "routes": ["fixture-d"]}))
    result = simulate(_suite(nowhere), nowhere, GROUP, failover=True)
    assert (result.excluded, result.accepted, result.reason) == (True, False, "excluded")
    assert (result.launched, result.launches, result.selected_route) == ((), (), None)
    assert (result.cost_usd, result.elapsed_ms, result.first_attempt_accepted) == (0.0, 0, False)
    assert result.skipped == tuple((route_id, "policy.route_not_allowed") for route_id in ROUTE_IDS)
    assert simulate(_suite(nowhere), nowhere, (), failover=True).excluded is True


def test_simulate_reports_an_unknown_cost_and_selects_an_abstention() -> None:
    unknown = _case(
        "extraction",
        _json({"ok": True}),
        {
            "fixture-a": _attempt(answer='{"ok": true}', charge=None, elapsed_ms=70),
            "fixture-b": _attempt(answer='{"ok": true}', charge=0.02),
            "fixture-c": _attempt(answer='{"ok": true}', charge=0.0),
        },
        number=4,
    )
    result = simulate(_suite(unknown), unknown, GROUP, failover=True)
    assert (result.launched, result.accepted) == (("fixture-a",), True)
    assert result.cost_usd is None
    # A failed attempt with an unknown charge still makes the case cost unknown.
    mixed = _case(
        "extraction",
        _json({"ok": True}),
        {
            "fixture-a": _attempt("failed", charge=None, elapsed_ms=10),
            "fixture-b": _attempt(answer='{"ok": true}', charge=0.02, elapsed_ms=20),
            "fixture-c": _attempt(),
        },
        number=5,
    )
    assert simulate(_suite(mixed), mixed, GROUP, failover=True).cost_usd is None

    abstention = _case(
        "impossible",
        AbstainRubric(),
        {
            "fixture-a": _attempt("failed", charge=0.01, elapsed_ms=10),
            "fixture-b": _attempt("abstained", answer="no", charge=0.02, elapsed_ms=20),
            "fixture-c": _attempt(answer="yes", charge=0.0),
        },
        number=3,
    )
    result = simulate(_suite(abstention), abstention, GROUP, failover=True)
    assert (result.launched, result.selected_route, result.accepted) == (
        ("fixture-a", "fixture-b"),
        "fixture-b",
        True,
    )
    # The failed attempt is charged, the abstaining one is charged and reviewed.
    assert result.cost_usd == pytest.approx(0.032)
    assert result.elapsed_ms == 30
    assert result.to_outcome().elapsed_ms == 30


def test_simulate_refuses_an_order_with_an_unknown_or_repeated_route() -> None:
    case = _failover_case()
    with pytest.raises(EvaluationError, match="unknown route 'fixture-d'"):
        simulate(_suite(case), case, ("fixture-d",), failover=True)
    with pytest.raises(EvaluationError, match="order repeats a route"):
        simulate(_suite(case), case, ("fixture-a", "fixture-a"), failover=True)


def test_case_result_maps_to_final_and_first_attempt_outcomes() -> None:
    case = _failover_case()
    result = simulate(_suite(case), case, GROUP, failover=True)
    final = result.to_outcome()
    assert (final.accepted, final.elapsed_ms) == (True, 350)
    assert final.cost == pytest.approx(0.032)
    assert (final.fix_rounds, final.reversed) == (0, False)
    first = result.to_outcome(first_attempt=True)
    assert (first.accepted, first.elapsed_ms, first.fix_rounds) == (False, None, 0)
    assert first.cost == pytest.approx(0.032)
    refused = simulate(_suite(case), case, GROUP, failover=False)
    outcome = refused.to_outcome()
    assert (outcome.accepted, outcome.cost, outcome.elapsed_ms) == (False, 0.01, None)

    reworked = _case(
        "extraction",
        _json({"ok": True}),
        {
            "fixture-a": _attempt(
                "failed", charge=0.01, elapsed_ms=10, fix_rounds=5, reversed=True
            ),
            "fixture-b": _attempt(
                answer='{"ok": true}', charge=0.02, elapsed_ms=20, fix_rounds=2, reversed=True
            ),
            "fixture-c": _attempt(),
        },
        number=6,
    )
    result = simulate(_suite(reworked), reworked, GROUP, failover=True)
    assert (result.fix_rounds, result.reversed) == (2, True)
    assert result.to_outcome().fix_rounds == 2
    assert result.to_outcome(first_attempt=True).reversed is False
    # An answer the rubric rejects carries no rework into the statistics.
    rejected = _case(
        "extraction",
        _json({"ok": True}),
        {
            "fixture-a": _attempt(answer="nope", fix_rounds=3, reversed=True),
            "fixture-b": _attempt(),
            "fixture-c": _attempt(),
        },
        number=7,
    )
    result = simulate(_suite(rejected), rejected, GROUP, failover=True)
    assert (result.accepted, result.fix_rounds, result.reversed) == (False, 0, False)


def test_committed_cases_simulate_as_authored() -> None:
    suite = load_suite(SUITE)
    by_id = {case.id: case for case in suite.cases}

    repair = by_id["code-repair-02"]
    result = simulate(suite, repair, suite.group, failover=True)
    assert result.launched == ("fixture-a", "fixture-b")
    assert (result.accepted, result.first_attempt_accepted) == (True, False)
    assert result.cost_usd == pytest.approx(0.0521)
    assert (result.elapsed_ms, result.fix_rounds) == (22500, 1)

    edit = by_id["constrained-edit-02"]
    result = simulate(suite, edit, suite.group, failover=True)
    assert result.skipped == (("fixture-a", "policy.provider_not_allowed"),)
    assert result.launched == ("fixture-b", "fixture-c")
    assert (result.accepted, result.first_attempt_accepted) == (True, False)
    assert result.cost_usd == pytest.approx(0.0064)
    assert result.elapsed_ms == 56200

    local = by_id["constrained-edit-01"]
    result = simulate(suite, local, suite.group, failover=False)
    assert result.skipped == (("fixture-a", "policy.locality"), ("fixture-b", "policy.locality"))
    assert (result.launched, result.accepted, result.cost_usd) == (("fixture-c",), True, 0.002)

    reworked = by_id["multi-step-02"]
    result = simulate(suite, reworked, suite.group, failover=True)
    assert (result.launched, result.selected_route) == (("fixture-a", "fixture-b"), "fixture-b")
    assert (result.fix_rounds, result.reversed) == (2, True)
    assert result.cost_usd == pytest.approx(0.0655)


# --- Observations and recommenders ----------------------------------------------------------


def test_observations_come_only_from_tuning_cases_one_per_route() -> None:
    tuning = _case(
        "extraction",
        _json({"ok": True}),
        {
            "fixture-a": _attempt(answer='{"ok": true}', charge=0.01, elapsed_ms=10),
            "fixture-b": _attempt("timeout", charge=None, elapsed_ms=20),
            "fixture-c": _attempt(answer='{"ok": false}', charge=0.0, elapsed_ms=30),
        },
        split="tuning",
    )
    held_out = _case("extraction", _json({}), split="held-out", number=2)
    observations = observations_from_tuning(_suite(tuning, held_out))
    assert [(item.task_class, item.route, item.harness, item.model) for item in observations] == [
        ("extraction", "fixture-a", "opencode", "fixture/a"),
        ("extraction", "fixture-b", "codex", "fixture/b"),
        ("extraction", "fixture-c", "qwen", "fixture/c"),
    ]
    assert [(item.accepted, item.first_attempt, item.elapsed_ms) for item in observations] == [
        (True, True, 10),
        (False, False, 20),
        (False, False, 30),
    ]
    assert observations[0].cost_usd == pytest.approx(0.012)  # answered: charged and reviewed
    assert observations[1].cost_usd is None  # unknown charge
    assert observations[2].cost_usd == pytest.approx(0.002)  # answered on the free local route
    assert {item.recorded_at for item in observations} == {"2026-12-14T00:00:00Z"}
    assert observations_from_tuning(_suite(held_out)) == []


def test_configured_order_abstains_and_keeps_the_configured_order() -> None:
    stand_in = ConfiguredOrder(GROUP)
    result = stand_in.order("extraction", ["fixture-c"], [])
    assert result == RecommendationResult(order=GROUP, abstained=True, reasons=["no-recommender"])
    recommender, hypothetical = evaluation.default_recommenders(GROUP)
    assert recommender is hypothetical
    assert isinstance(recommender, ConfiguredOrder)


def test_recommendation_result_holds_immutable_sequences() -> None:
    reasons = ["a"]
    result = RecommendationResult(
        order=["fixture-c", "fixture-a"], abstained=False, reasons=reasons
    )
    reasons.append("b")
    assert (result.order, result.reasons) == (("fixture-c", "fixture-a"), ("a",))
    assert hash(result) == hash(RecommendationResult(("fixture-c", "fixture-a"), False, ("a",)))


def test_committed_tuning_observations_score_every_route() -> None:
    observations = observations_from_tuning(load_suite(SUITE))
    assert len(observations) == 144
    assert Counter((item.task_class, item.route) for item in observations) == Counter(
        {(task_class, route_id): 6 for task_class in TASK_CLASSES for route_id in ROUTE_IDS}
    )
    assert all(item.recorded_at == "2026-12-14T00:00:00Z" for item in observations)
    assert all(item.first_attempt == item.accepted for item in observations)
    unknown = next(item for item in observations if item.cost_usd is None)
    assert (unknown.route, unknown.task_class) == ("fixture-b", "extraction")


# --- Evaluation -----------------------------------------------------------------------------


def _policy_rows(report: Mapping[str, Any], policy: str) -> dict[str, Any]:
    return report["overall"]["policies"][policy]


def test_evaluate_compares_policies_on_held_out_cases_with_the_two_acceptances() -> None:
    tuning = _case("extraction", _json({"ok": True}), split="tuning")
    held_out = _failover_case()
    recommender = Recorder()
    report = evaluate(_suite(tuning, held_out), recommender=recommender)

    assert recommender.calls[0][0] == "extraction"
    assert recommender.calls[0][1] == ROUTE_IDS
    assert [item.route for item in recommender.calls[0][2]] == list(ROUTE_IDS)
    assert recommender.calls[0][2][1].accepted is False

    assert report["policies"] == ["fixed", "group", "recommendation"]
    assert report["heldOutCases"] == 1 and report["caseCount"] == 2
    assert report["split"] == "held-out"
    assert report["claims"] == CLAIMS == "none — synthetic fixtures"
    assert report["advisory"] is True
    assert report["intervalStatuses"]["ok"] == 0
    assert set(report["classes"]) == {"extraction"}
    assert report["classes"]["extraction"]["cases"] == ["extraction-02"]
    assert report["recommendation"] == {
        "extraction": {
            "recommendation": [
                {
                    "eligible": list(ROUTE_IDS),
                    "cases": ["extraction-02"],
                    "order": ["fixture-c", "fixture-b", "fixture-a"],
                    "abstained": False,
                    "reasons": [],
                }
            ]
        }
    }

    fixed, group, recommended = (
        _policy_rows(report, name) for name in ("fixed", "group", "recommendation")
    )
    assert (
        fixed["eligible"],
        fixed["refused"],
        fixed["accepted"],
        fixed["firstAttemptAccepted"],
    ) == (1, 1, 0, 0)
    assert fixed["refusals"] == {"failed": 1}
    assert (fixed["acceptance"], fixed["acceptanceWilson"]) == (0.0, [0.0, 0.793451])
    assert fixed["costPerAccepted"] == {"value": None, "low": None, "high": None}
    assert (fixed["medianMs"], fixed["p95Ms"], fixed["timeouts"], fixed["noncompletion"]) == (
        None,
        None,
        0,
        1,
    )
    # The group accepted after a failover: accepted, but not on the first attempt.
    assert (
        group["eligible"],
        group["refused"],
        group["accepted"],
        group["firstAttemptAccepted"],
    ) == (1, 0, 1, 0)
    assert (group["acceptance"], group["firstAttemptAcceptance"]) == (1.0, 0.0)
    assert group["acceptanceWilson"] == [0.206549, 1.0]
    assert group["firstAttemptWilson"] == [0.0, 0.793451]
    assert group["costPerAccepted"] == {"value": 0.032, "low": 0.032, "high": 0.032}
    assert (group["medianMs"], group["p95Ms"]) == (350, 350)
    assert (group["timeouts"], group["noncompletion"], group["fixRounds"], group["reversed"]) == (
        1,
        0,
        0,
        0,
    )
    # The recommended order put the free local route first.
    assert (recommended["accepted"], recommended["firstAttemptAccepted"]) == (1, 1)
    assert recommended["costPerAccepted"] == {"value": 0.002, "low": 0.002, "high": 0.002}
    assert recommended["refusals"] == {}

    against_group = report["overall"]["comparisons"]
    assert set(against_group) == {"fixed", "recommendation"}
    difference = against_group["recommendation"]["acceptanceDifference"]
    assert (difference["point"], difference["low"], difference["high"]) == (1.0, 1.0, 1.0)
    assert (
        difference["n"],
        difference["resamples"],
        difference["undefined"],
        difference["status"],
    ) == (
        1,
        RESAMPLES,
        0,
        "underpowered",
    )
    ratio = against_group["recommendation"]["costRatio"]
    assert (ratio["point"], ratio["status"]) == (0.0625, "underpowered")
    assert against_group["recommendation"]["costBounds"] == {
        "low": 0.0625,
        "high": 0.0625,
        "sameDirection": True,
    }
    assert (
        against_group["recommendation"]["wins"],
        against_group["recommendation"]["losses"],
        against_group["recommendation"]["ties"],
    ) == (1, 0, 0)
    assert against_group["recommendation"]["perCase"] == {"extraction-02": "win"}
    # The fixed policy lost the only case; its cost ratio has nothing to divide.
    lost = against_group["fixed"]
    assert (lost["acceptanceDifference"]["point"], lost["costRatio"]["status"]) == (
        0.0,
        "unavailable",
    )
    assert lost["costRatio"]["undefined"] == RESAMPLES
    assert lost["costBounds"] == {"low": None, "high": None, "sameDirection": False}
    assert (lost["wins"], lost["losses"], lost["ties"]) == (0, 1, 0)
    assert lost["materialRework"]["material"] is False
    assert lost["materialRework"]["interval"]["status"] == "unavailable"


def test_evaluate_falls_back_to_the_configured_order_when_the_recommender_abstains() -> None:
    held_out = _failover_case()
    abstaining = Recorder(abstain=True)
    report = evaluate(_suite(held_out), recommender=abstaining)
    assert report["recommendation"]["extraction"]["recommendation"] == [
        {
            "eligible": list(GROUP),
            "cases": ["extraction-02"],
            "order": list(GROUP),
            "abstained": True,
            "reasons": ["evidence-floor"],
        }
    ]
    rows = report["overall"]["results"]
    by_policy = {row["policy"]: row for row in rows}
    assert by_policy["recommendation"] == {**by_policy["group"], "policy": "recommendation"}
    verdict = report["overall"]["comparisons"]["recommendation"]
    assert (verdict["wins"], verdict["losses"], verdict["ties"]) == (0, 0, 1)


def test_evaluate_reports_a_hypothetical_recommender_apart() -> None:
    held_out = _failover_case()
    recommender = Recorder(abstain=True)
    hypothetical = Recorder()
    report = evaluate(_suite(held_out), recommender=recommender, hypothetical=hypothetical)
    assert report["policies"] == ["fixed", "group", "recommendation", "hypothetical"]
    assert set(report["recommendation"]["extraction"]) == {"recommendation", "hypothetical"}
    assert set(report["overall"]["comparisons"]) == {"fixed", "recommendation", "hypothetical"}
    assert report["overall"]["policies"]["hypothetical"]["firstAttemptAccepted"] == 1
    assert report["overall"]["policies"]["recommendation"]["firstAttemptAccepted"] == 0
    assert report["overall"]["comparisons"]["hypothetical"]["wins"] == 1
    assert len(hypothetical.calls) == 1


@pytest.mark.parametrize(
    "order",
    [
        ("fixture-a",),
        ("fixture-a", "fixture-b", "fixture-c", "fixture-d"),
        ("fixture-a", "fixture-a", "fixture-b", "fixture-c"),
    ],
)
def test_evaluate_refuses_a_recommendation_that_is_not_the_eligible_set(
    order: tuple[str, ...],
) -> None:
    with pytest.raises(EvaluationError, match="exactly once"):
        evaluate(_suite(_failover_case()), recommender=Recorder(order))


def test_evaluate_ranks_each_case_on_its_own_eligible_routes() -> None:
    narrow = _case(
        "extraction",
        _json({"ok": True}),
        {
            "fixture-a": _attempt(answer='{"ok": true}', charge=0.01),
            "fixture-b": _attempt(answer='{"ok": true}', charge=0.02),
            "fixture-c": _attempt("failed", charge=0.0, elapsed_ms=5),
        },
        policy=parse_policy({"schemaVersion": 1, "routes": ["fixture-a", "fixture-c"]}),
        number=11,
    )
    wide = _case("extraction", _json({"ok": True}), policy=None, number=12)
    recommender = Recorder()
    report = evaluate(_suite(narrow, wide), recommender=recommender)
    # Distinct eligible sets, in first appearance: the narrow case never hands fixture-b over.
    assert [call[1] for call in recommender.calls] == [
        ("fixture-a", "fixture-c"),
        ROUTE_IDS,
    ]
    records = report["recommendation"]["extraction"]["recommendation"]
    assert records == [
        {
            "eligible": ["fixture-a", "fixture-c"],
            "cases": ["extraction-11"],
            "order": ["fixture-c", "fixture-a"],
            "abstained": False,
            "reasons": [],
        },
        {
            "eligible": list(ROUTE_IDS),
            "cases": ["extraction-12"],
            "order": ["fixture-c", "fixture-b", "fixture-a"],
            "abstained": False,
            "reasons": [],
        },
    ]
    row = next(
        item
        for item in report["classes"]["extraction"]["results"]
        if item["case"] == "extraction-11" and item["policy"] == "recommendation"
    )
    # fixture-c fails and fixture-a answers. fixture-b is not eligible, so it is not launched
    # and it is not a skip inside this order.
    assert row["launched"] == ["fixture-c", "fixture-a"]
    assert row["skipped"] == []
    assert (row["costUsd"], row["firstAttemptAccepted"], row["status"]) == (
        0.012,
        False,
        "accepted",
    )
    only = evaluate(_suite(narrow), recommender=recommender)
    assert recommender.calls[-1][1] == ("fixture-a", "fixture-c")
    assert only["recommendation"]["extraction"]["recommendation"] == [records[0]]


def test_evaluate_reports_an_excluded_case_and_leaves_it_out_of_paired_comparisons() -> None:
    nowhere = _failover_case(parse_policy({"schemaVersion": 1, "routes": ["fixture-d"]}))
    report = evaluate(_suite(nowhere), recommender=Recorder())
    for _name, summary in report["overall"]["policies"].items():
        assert (summary["cases"], summary["eligible"], summary["excluded"]) == (1, 0, 1)
        assert (summary["accepted"], summary["refused"], summary["acceptance"]) == (0, 0, None)
        assert summary["acceptanceWilson"] is None
        assert summary["costPerAccepted"] == {"value": None, "low": None, "high": None}
    assert report["overall"]["results"][0]["status"] == "excluded"
    assert report["overall"]["results"][0]["reason"] == "excluded"
    assert report["overall"]["results"][0]["skipped"] == [
        {"route": route_id, "reason": "policy.route_not_allowed"} for route_id in ROUTE_IDS
    ]
    verdict = report["overall"]["comparisons"]["recommendation"]
    assert (verdict["n"], verdict["wins"], verdict["losses"], verdict["ties"]) == (0, 0, 0, 0)
    assert verdict["perCase"] == {}
    assert verdict["acceptanceDifference"] is None
    assert verdict["costRatio"] is None
    assert verdict["materialRework"] is None
    assert verdict["medianTimeRatio"] is None
    assert verdict["p95TimeRatio"] is None
    markdown = render_markdown(report)
    assert "excluded" in markdown and "policy.route_not_allowed" in markdown


def test_evaluate_keeps_known_charges_and_review_cost_when_bounding_an_unknown_charge() -> None:
    cases = tuple(
        _case(
            "extraction",
            _json({"ok": True}),
            {
                "fixture-a": _attempt(answer='{"ok": true}', charge=charge),
                "fixture-b": _attempt(),
                "fixture-c": _attempt(),
            },
            number=number,
        )
        for number, charge in ((21, None), (22, 0.01))
    )
    report = evaluate(_suite(*cases), recommender=Recorder())
    group = _policy_rows(report, "group")
    assert group["accepted"] == 2
    # Case 21 launches fixture-a (cap 0.05) with an unknown charge and pays the 0.002 review.
    # Case 22 costs 0.012. The unknown charge is the only part that moves between the bounds.
    assert group["costPerAccepted"] == {"value": None, "low": 0.007, "high": 0.032}
    fixed = report["overall"]["comparisons"]["fixed"]
    assert (fixed["costRatio"]["status"], fixed["costRatio"]["point"]) == ("unavailable", None)
    assert 0 < fixed["costRatio"]["undefined"] < RESAMPLES
    assert fixed["costBounds"] == {"low": 1.0, "high": 1.0, "sameDirection": False}
    assert fixed["perCase"] == {"extraction-21": "tie", "extraction-22": "tie"}


def _yes_attempts(**charges: float | None) -> dict[str, Attempt]:
    return {
        route_id: _attempt(answer='{"ok": true}', charge=charges.get(route_id, 0.01))
        for route_id in ROUTE_IDS
    }


def test_excluded_cases_do_not_dilute_the_acceptance_difference() -> None:
    """Finding 1: two eligible pairs differ by -1; two ineligible cases stay out of the pair count."""
    good = _yes_attempts(**{"fixture-a": 0.01, "fixture-b": 0.01, "fixture-c": 0.01})
    good["fixture-c"] = _attempt(answer='{"ok": false}', charge=0.01)
    nowhere = parse_policy({"schemaVersion": 1, "routes": ["not-a-route"]})
    held = [
        _case("extraction", _json({"ok": True}), good, number=1),
        _case("extraction", _json({"ok": True}), good, number=2),
        _case("extraction", _json({"ok": True}), good, policy=nowhere, number=3),
        _case("extraction", _json({"ok": True}), good, policy=nowhere, number=4),
    ]
    # Reversing the eligible routes launches fixture-c first. An empty eligible set stays empty.
    report = evaluate(_suite(*held), recommender=Recorder())
    base = report["overall"]["policies"]["group"]
    cand = report["overall"]["policies"]["recommendation"]
    assert (base["firstAttemptAcceptance"], cand["firstAttemptAcceptance"]) == (1.0, 0.0)
    assert (base["eligible"], base["excluded"]) == (2, 2)
    diff = report["overall"]["comparisons"]["recommendation"]["acceptanceDifference"]
    assert (diff["n"], diff["point"], diff["status"]) == (2, -1.0, "underpowered")
    assert report["overall"]["comparisons"]["recommendation"]["perCase"].keys() == {
        "extraction-01",
        "extraction-02",
    }


def test_an_excluded_case_cannot_promote_an_underpowered_comparison() -> None:
    """Finding 1: 29 eligible pairs stay underpowered; the excluded pair is not the 30th."""
    eligible = [
        _case("extraction", _json({"ok": True}), _yes_attempts(), number=index)
        for index in range(1, 30)
    ]
    excluded = _case(
        "extraction",
        _json({"ok": True}),
        _yes_attempts(),
        policy=parse_policy({"schemaVersion": 1, "routes": ["not-a-route"]}),
        number=30,
    )
    report = evaluate(_suite(*eligible, excluded), recommender=Recorder())
    diff = report["overall"]["comparisons"]["recommendation"]["acceptanceDifference"]
    assert report["overall"]["policies"]["group"]["eligible"] == 29
    assert (diff["n"], diff["status"], diff["point"]) == (29, "underpowered", 0.0)
    assert "extraction-30" not in report["overall"]["comparisons"]["recommendation"]["perCase"]


def test_a_refused_case_with_an_eligible_candidate_stays_in_the_paired_denominator() -> None:
    refused = _case(
        "extraction",
        _json({"ok": True}),
        {
            "fixture-a": _attempt("failed", charge=0.01),
            "fixture-b": _attempt("timeout", charge=0.02),
            "fixture-c": _attempt("failed", charge=0.0),
        },
        number=1,
    )
    excluded = _case(
        "extraction",
        _json({"ok": True}),
        policy=parse_policy({"schemaVersion": 1, "routes": ["fixture-d"]}),
        number=2,
    )
    report = evaluate(_suite(refused, excluded), recommender=Recorder())
    summary = report["overall"]["policies"]["group"]
    assert (
        summary["eligible"],
        summary["excluded"],
        summary["refused"],
        summary["acceptance"],
    ) == (
        1,
        1,
        1,
        0.0,
    )
    verdict = report["overall"]["comparisons"]["recommendation"]
    assert verdict["n"] == 1
    assert verdict["perCase"] == {"extraction-01": "tie"}
    assert verdict["acceptanceDifference"]["n"] == 1


def test_a_refused_route_cannot_abstain_a_case_whose_own_routes_can_be_ranked() -> None:
    """Finding 2: unknown price on a route the case refuses does not keep the configured order."""
    tuning = [
        _case(
            "extraction",
            _json({"ok": True}),
            {
                "fixture-a": _attempt(answer='{"ok": true}', charge=0.05),
                "fixture-b": _attempt(answer='{"ok": true}', charge=0.01),
                "fixture-c": _attempt(answer='{"ok": true}', charge=None),
            },
            split="tuning",
            number=number,
        )
        for number in range(1, 11)
    ]
    narrow_policy = parse_policy({"schemaVersion": 1, "routes": ["fixture-a", "fixture-b"]})
    narrow = _case(
        "extraction",
        _json({"ok": True}),
        {
            "fixture-a": _attempt(answer='{"ok": true}', charge=0.05),
            "fixture-b": _attempt(answer='{"ok": true}', charge=0.01),
            "fixture-c": _attempt(answer='{"ok": true}', charge=None),
        },
        policy=narrow_policy,
        number=21,
    )
    wide = _case(
        "extraction",
        _json({"ok": True}),
        {
            "fixture-a": _attempt(answer='{"ok": true}', charge=0.05),
            "fixture-b": _attempt(answer='{"ok": true}', charge=0.01),
            "fixture-c": _attempt(answer='{"ok": true}', charge=0.0),
        },
        number=22,
    )
    recommender = ObservationRecommender()
    hypothetical = ObservationRecommender()
    report = evaluate(
        _suite(*tuning, narrow, wide), recommender=recommender, hypothetical=hypothetical
    )
    assert report["recommendation"]["extraction"]["recommendation"] == [
        {
            "eligible": ["fixture-a", "fixture-b"],
            "cases": ["extraction-21"],
            "order": ["fixture-b", "fixture-a"],
            "abstained": False,
            "reasons": ["ranked-by-cost-per-accepted"],
        },
        {
            "eligible": list(ROUTE_IDS),
            "cases": ["extraction-22"],
            "order": list(ROUTE_IDS),
            "abstained": True,
            "reasons": ["unknown-price"],
        },
    ]
    assert (
        report["recommendation"]["extraction"]["hypothetical"]
        == (report["recommendation"]["extraction"]["recommendation"])
    )
    row = next(
        item
        for item in report["classes"]["extraction"]["results"]
        if item["case"] == "extraction-21" and item["policy"] == "recommendation"
    )
    assert row["launched"] == ["fixture-b"]
    assert row["selected"] == "fixture-b"
    assert row["costUsd"] == 0.012
    assert row["skipped"] == []


def test_a_cost_tie_keeps_the_configured_group_order() -> None:
    """Finding 3: the eligible list is the group order, so a tie does not follow the manifest."""
    routes = (
        Route("fixture-a", "opencode", "fixture/a", False, 0.05),
        Route("fixture-b", "codex", "fixture/b", False, 0.20),
    )
    attempts = {
        "fixture-a": _attempt(answer='{"ok": true}', charge=0.01),
        "fixture-b": _attempt(answer='{"ok": true}', charge=0.01),
    }
    cases = [
        _case("extraction", _json({"ok": True}), attempts, split="tuning", number=number)
        for number in range(1, 11)
    ]
    cases.append(_case("extraction", _json({"ok": True}), attempts, number=21))
    report = evaluate(
        _suite(*cases, routes=routes, group=("fixture-b", "fixture-a")),
        recommender=ObservationRecommender(),
    )
    assert report["recommendation"]["extraction"]["recommendation"] == [
        {
            "eligible": ["fixture-b", "fixture-a"],
            "cases": ["extraction-21"],
            "order": ["fixture-b", "fixture-a"],
            "abstained": False,
            "reasons": ["ranked-by-cost-per-accepted", "order-unchanged"],
        }
    ]
    selected = {
        item["policy"]: item["selected"]
        for item in report["classes"]["extraction"]["results"]
        if item["case"] == "extraction-21"
    }
    assert selected == {"fixed": "fixture-b", "group": "fixture-b", "recommendation": "fixture-b"}


def test_unknown_attempt_charges_are_bounded_at_that_routes_cap() -> None:
    """Finding 4: known charges and review stay; the unknown charge uses its own cap.

    The low ratio is 0.2 and the high ratio is 1.1, so the bounds straddle 1 and there is
    no cost win. A second comparison stays below 1 at the unknown route's own cap even
    though another route in the suite is capped at 1.
    """
    straddling = (
        Route("fixture-a", "opencode", "fixture/a", False, 0.05),
        Route("fixture-b", "codex", "fixture/b", False, 0.09),
        Route("fixture-c", "qwen", "fixture/c", True, 0.0),
    )
    held = _case(
        "extraction",
        _json({"ok": True}),
        {
            "fixture-a": _attempt(answer='{"ok": true}', charge=0.08),
            "fixture-b": _attempt(answer='{"ok": true}', charge=None),
            "fixture-c": _attempt(answer='{"ok": false}', charge=0.0),
        },
        number=1,
    )
    report = evaluate(
        _suite(held, routes=straddling, review_cost_usd=0.02),
        recommender=Recorder(("fixture-b", "fixture-a", "fixture-c")),
    )
    bounds = report["overall"]["comparisons"]["recommendation"]["costBounds"]
    assert bounds == {"low": 0.2, "high": 1.1, "sameDirection": False}
    verdict = report["overall"]["comparisons"]["recommendation"]
    assert (verdict["wins"], verdict["losses"], verdict["ties"]) == (0, 0, 1)
    assert report["overall"]["policies"]["recommendation"]["costPerAccepted"] == {
        "value": None,
        "low": 0.02,
        "high": 0.11,
    }

    cheap_cap = (
        Route("fixture-a", "opencode", "fixture/a", False, 1.0),
        Route("fixture-b", "codex", "fixture/b", False, 0.05),
    )
    cheap = _case(
        "extraction",
        _json({"ok": True}),
        {
            "fixture-a": _attempt(answer='{"ok": true}', charge=0.098),
            "fixture-b": _attempt(answer='{"ok": true}', charge=None),
        },
        number=2,
    )
    cheap_report = evaluate(
        _suite(cheap, routes=cheap_cap, group=("fixture-a", "fixture-b")),
        recommender=Recorder(("fixture-b", "fixture-a")),
    )
    assert cheap_report["overall"]["comparisons"]["recommendation"]["costBounds"] == {
        "low": 0.02,
        "high": 0.52,
        "sameDirection": True,
    }


def test_a_missing_route_cap_makes_the_high_bound_unavailable_and_blocks_a_cost_win() -> None:
    routes = (
        Route("fixture-a", "opencode", "fixture/a", False, 0.05),
        Route("fixture-b", "codex", "fixture/b", False, None),
    )
    held = _case(
        "extraction",
        _json({"ok": True}),
        {
            "fixture-a": _attempt(answer='{"ok": true}', charge=0.08),
            "fixture-b": _attempt(answer='{"ok": true}', charge=None),
        },
        number=1,
    )
    report = evaluate(
        _suite(held, routes=routes, group=("fixture-a", "fixture-b"), review_cost_usd=0.02),
        recommender=Recorder(("fixture-b", "fixture-a")),
    )
    bounds = report["overall"]["comparisons"]["recommendation"]["costBounds"]
    assert bounds["high"] is None
    assert bounds["sameDirection"] is False
    assert report["overall"]["comparisons"]["recommendation"]["wins"] == 0
    assert report["overall"]["policies"]["recommendation"]["costPerAccepted"]["high"] is None


def test_evaluate_gives_wilson_intervals_and_rework_from_the_selected_attempts() -> None:
    ok = '{"ok": true}'
    cases = (
        _case(
            "extraction",
            _json({"ok": True}),
            {
                "fixture-a": _attempt("failed", charge=0.01, elapsed_ms=10),
                "fixture-b": _attempt(answer=ok, charge=0.02, elapsed_ms=20, fix_rounds=3),
                "fixture-c": _attempt(
                    answer=ok, charge=0.0, elapsed_ms=5, fix_rounds=5, reversed=True
                ),
            },
            number=31,
        ),
        _case(
            "extraction",
            _json({"ok": True}),
            {
                "fixture-a": _attempt(answer=ok, charge=0.01, elapsed_ms=30),
                "fixture-b": _attempt(),
                "fixture-c": _attempt(answer=ok, charge=0.0, elapsed_ms=7),
            },
            number=32,
        ),
        _case(
            "extraction",
            _json({"ok": True}),
            {
                "fixture-a": _attempt(answer='{"ok": false}', charge=0.01, elapsed_ms=40),
                "fixture-b": _attempt(),
                "fixture-c": _attempt(),
            },
            number=33,
        ),
    )
    # The recorder recommends the reversed order, so the local route fixture-c goes first.
    report = evaluate(_suite(*cases), recommender=Recorder())
    group = _policy_rows(report, "group")
    assert (group["accepted"], group["firstAttemptAccepted"], group["refused"]) == (2, 1, 1)
    assert group["acceptance"] == round(2 / 3, 6)
    assert group["acceptanceWilson"] == [round(bound, 6) for bound in wilson(2, 3)]
    assert group["firstAttemptWilson"] == [round(bound, 6) for bound in wilson(1, 3)]
    assert (group["medianMs"], group["p95Ms"]) == (30, 30)
    assert (group["fixRounds"], group["reversed"], group["refusals"]) == (
        3,
        0,
        {"json-mismatch": 1},
    )
    assert group["timeouts"] == 0
    fixed = _policy_rows(report, "fixed")
    assert (fixed["fixRounds"], fixed["reversed"], fixed["refusals"]) == (
        0,
        0,
        {"failed": 1, "json-mismatch": 1},
    )
    quiet = report["overall"]["comparisons"]["fixed"]["materialRework"]
    assert (quiet["material"], quiet["reasons"]) == (False, [])
    recommended = _policy_rows(report, "recommendation")
    assert (recommended["accepted"], recommended["firstAttemptAccepted"]) == (2, 2)
    # Nearest-rank: the median of [5, 7] is the first value.
    assert (recommended["medianMs"], recommended["p95Ms"]) == (5, 7)
    assert (recommended["fixRounds"], recommended["reversed"]) == (5, 1)
    # More fix rounds, one more reversal and a paired upper bound above 0.25: every rule fires.
    rework = report["overall"]["comparisons"]["recommendation"]["materialRework"]
    assert rework["material"] is True
    assert rework["reasons"] == [
        "mean fix rounds per accepted task more than 0.10 above baseline",
        "any increase in reversed acceptances",
        "upper 95% bound of the paired fix-round difference above 0.25",
    ]
    assert rework["interval"]["point"] == 1.0
    assert rework["interval"]["high"] == 2.0


def test_evaluate_marks_the_report_advisory_while_any_interval_is_not_ok() -> None:
    # Every comparison is a resample of one pair: underpowered at best, unavailable at worst.
    held_out = _failover_case()
    report = evaluate(_suite(held_out), recommender=Recorder(GROUP))
    assert report["advisory"] is True
    assert report["intervalStatuses"]["underpowered"] > 0
    assert report["intervalStatuses"]["unavailable"] > 0
    assert report["intervalStatuses"]["inconclusive"] == 0

    # With enough pairs and every resample defined, each interval is ok and nothing is advisory.
    enough = tuple(
        _case(
            "extraction",
            _json({"ok": True}),
            {
                "fixture-a": _attempt(answer='{"ok": true}'),
                "fixture-b": _attempt(),
                "fixture-c": _attempt(),
            },
            number=100 + index,
        )
        for index in range(30)
    )
    report = evaluate(_suite(*enough), recommender=Recorder(GROUP))
    # Two policies against the baseline, three intervals each, per class and overall.
    assert report["intervalStatuses"] == {
        "ok": 12,
        "underpowered": 0,
        "inconclusive": 0,
        "unavailable": 0,
    }
    assert report["advisory"] is False
    for comparison in report["overall"]["comparisons"].values():
        assert comparison["acceptanceDifference"]["status"] == "ok"
        assert comparison["costRatio"]["status"] == "ok"
        assert comparison["materialRework"]["interval"]["status"] == "ok"


def test_evaluate_on_an_empty_split_still_renders() -> None:
    report = evaluate(_suite(), recommender=Recorder())
    assert (report["heldOutCases"], report["caseCount"], report["classes"]) == (0, 0, {})
    assert (report["advisory"], report["intervalStatuses"]) == (
        True,
        {"ok": 0, "underpowered": 0, "inconclusive": 0, "unavailable": 0},
    )
    assert _policy_rows(report, "group")["cases"] == 0
    assert set(report["overall"]["policies"]) == {"fixed", "group", "recommendation"}
    assert render_markdown(report).endswith("|\n")


def test_evaluate_leaves_out_a_class_whose_cases_are_all_tuning() -> None:
    tuning = _case("extraction", _json({"ok": True}), split="tuning")
    recommender = Recorder()
    report = evaluate(_suite(tuning), recommender=recommender)
    assert recommender.calls == []
    assert (report["classes"], report["heldOutCases"], report["caseCount"]) == ({}, 0, 1)
    assert report["policies"] == ["fixed", "group", "recommendation"]
    assert set(report["overall"]["policies"]) == {"fixed", "group", "recommendation"}
    assert render_markdown(report).endswith("|\n")


def test_evaluate_twice_gives_identical_json_and_markdown_bytes() -> None:
    suite = load_suite(SUITE)
    recommender, hypothetical = evaluation.default_recommenders(suite.group)
    first = evaluate(suite, recommender=recommender, hypothetical=hypothetical)
    second = evaluate(suite, recommender=recommender, hypothetical=hypothetical)
    first_json = json.dumps(first, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
    second_json = json.dumps(second, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
    assert first_json == second_json
    assert first_json.encode("utf-8") == second_json.encode("utf-8")
    first_markdown = render_markdown(first)
    assert first_markdown == render_markdown(second)
    assert first_markdown.encode("utf-8") == render_markdown(second).encode("utf-8")


def test_floats_in_the_report_are_rounded_to_six_places() -> None:
    def walk(value: Any) -> None:
        if isinstance(value, float):
            assert value == round(value, 6)
            assert value != 0 or str(value)[0] != "-"
        elif isinstance(value, dict):
            for item in value.values():
                walk(item)
        elif isinstance(value, list):
            for item in value:
                walk(item)

    report = evaluate(_suite(_failover_case()), recommender=Recorder())
    walk(report)
    # json round-trips every number without notation noise.
    assert json.loads(json.dumps(report)) == report


def test_markdown_lists_every_policy_class_and_case_in_a_stable_order() -> None:
    suite = load_suite(SUITE)
    recommender, hypothetical = evaluation.default_recommenders(suite.group)
    markdown = render_markdown(evaluate(suite, recommender=recommender, hypothetical=hypothetical))
    headings = [line for line in markdown.splitlines() if line.startswith("## ")]
    assert headings == (
        ["## Recommender"]
        + [f"## {task_class}" for task_class in TASK_CLASSES]
        + ["## Overall", "## Per-case verdicts against `group`"]
    )
    for name in ("fixed", "group", "recommendation", "hypothetical"):
        assert f"| {name} " in markdown
    for case in suite.cases:
        appears = f"| {case.id} " in markdown
        assert appears == (case.split == "held-out"), case.id
    # Negative and inconclusive rows are kept, not only wins.
    assert "underpowered" in markdown
    assert "unavailable" in markdown
    assert "neutral, ratio 1" in markdown
    assert "| loss " in markdown
    assert "| tie " in markdown
    assert CLAIMS in markdown
    assert "no-recommender" in markdown
    # The fixed policy lost multi-step-02: its single attempt failed and it cannot fail over.
    lost = re.search(
        r"\| multi-step +\| multi-step-02 +\| fixed +\| refused +\| failed +\|", markdown
    )
    assert lost is not None


# --- Command line ---------------------------------------------------------------------------


def test_main_writes_only_the_two_report_files_into_a_private_output_directory(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run = tmp_path / "run"
    suite = _small_suite(run / "suite", "code-repair-01", "code-repair-02")
    out = run / "out"
    before = _tree(run)
    assert main(["--suite", str(suite), "--out", str(out)]) == 0
    assert _tree(run) == sorted([*before, "out", "out/report.json", "out/report.md"])
    assert stat.S_IMODE(out.stat().st_mode) == 0o700
    assert capsys.readouterr().out.splitlines() == [
        str(out / "report.json"),
        str(out / "report.md"),
    ]

    report = json.loads((out / "report.json").read_text(encoding="utf-8"))
    # main fills both recommender slots with the observation recommender (R22).
    expected = evaluate(
        load_suite(suite),
        recommender=ObservationRecommender(),
        hypothetical=ObservationRecommender(floor=0, max_age_days=None),
    )
    assert report == expected
    assert (out / "report.json").read_bytes() == (
        json.dumps(report, indent=2, ensure_ascii=False).encode("utf-8") + b"\n"
    )
    assert (out / "report.md").read_text(encoding="utf-8") == render_markdown(report)
    assert report["heldOutCases"] == 1


def test_main_json_only_writes_report_json_and_prints_its_path(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    suite = _small_suite(tmp_path / "suite", "code-repair-01", "code-repair-02")
    out = tmp_path / "reports"
    assert main(["--suite", str(suite), "--out", str(out), "--json-only"]) == 0
    assert _tree(out) == ["report.json"]
    assert capsys.readouterr().out.splitlines() == [str(out / "report.json")]


def test_main_refuses_an_output_directory_inside_the_suite(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    suite = _copied_suite(tmp_path)
    before = _tree(suite)
    out = suite / "reports"
    assert main(["--suite", str(suite), "--out", str(out)]) == 2
    captured = capsys.readouterr()
    assert "inside the suite directory" in captured.err
    assert captured.out == ""
    assert _tree(suite) == before
    assert main(["--suite", str(suite), "--out", str(suite)]) == 2
    assert _tree(suite) == before
    assert main(["--suite", str(suite), "--out", str(suite / "cases" / ".." / "nested")]) == 2
    assert _tree(suite) == before


def test_main_reports_a_refused_suite_on_stderr_with_exit_1(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    suite = _small_suite(tmp_path / "suite", "code-repair-01", "code-repair-02")
    _tampered_byte(suite)
    out = tmp_path / "out"
    assert main(["--suite", str(suite), "--out", str(out)]) == 1
    captured = capsys.readouterr()
    assert "code-repair-01.json: sha256 mismatch" in captured.err
    assert captured.out == ""
    assert not out.exists()


def test_main_opens_no_socket_and_leaves_the_home_directory_alone(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def refuse(*args: Any, **kwargs: Any) -> None:
        raise AssertionError(f"the evaluation opened a socket: {args}")

    monkeypatch.setattr(socket, "socket", refuse)
    home = Path(os.environ["HOME"])
    assert _tree(home) == []
    out = tmp_path / "out"
    assert main(["--suite", str(SUITE), "--out", str(out)]) == 0
    assert _tree(out) == ["report.json", "report.md"]
    assert _tree(home) == []
    report = json.loads((out / "report.json").read_text(encoding="utf-8"))
    assert (report["heldOutCases"], report["advisory"], report["claims"]) == (
        48,
        True,
        CLAIMS,
    )


def test_main_reads_its_three_flags_and_reports_a_usage_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    suite = _small_suite(tmp_path / "suite", "code-repair-01", "code-repair-02")
    out = tmp_path / "out"
    assert main(["--json-only", f"--suite={suite}", "--out", str(out)]) == 0
    assert _tree(out) == ["report.json"]
    assert capsys.readouterr().out.splitlines() == [str(out / "report.json")]

    monkeypatch.setattr(sys, "argv", ["evaluate_routing", "--help"])
    assert main() == 0
    usage = "usage: evaluate_routing --suite DIR --out DIR [--json-only]"
    assert usage in capsys.readouterr().out

    for argv, fragment in (
        ([], "the following arguments are required: --suite, --out"),
        (["--suite", str(suite)], "the following arguments are required: --out"),
        (["--suite", str(suite), "--out"], "argument --out: expected one argument"),
        (["--suite", str(suite), "--out="], "argument --out: expected one argument"),
        (
            ["--suite", str(suite), "--suite", str(suite), "--out", str(out)],
            "argument --suite is given more than once",
        ),
        (
            ["--suite", str(suite), "--out", str(out), "--verbose"],
            "unrecognized argument: --verbose",
        ),
    ):
        capsys.readouterr()
        assert main(argv) == 2, argv
        captured = capsys.readouterr()
        assert fragment in captured.err
        assert usage in captured.err
        assert captured.out == ""
    assert _tree(out) == ["report.json"]


def test_main_writes_byte_identical_reports_when_the_suite_is_run_twice(
    tmp_path: Path,
) -> None:
    first, second = tmp_path / "first", tmp_path / "second"
    for out in (first, second):
        assert main(["--suite", str(SUITE), "--out", str(out)]) == 0
    for name in ("report.json", "report.md"):
        assert (first / name).read_bytes() == (second / name).read_bytes(), name


def test_main_abstains_on_sparse_evidence_in_every_class_and_reports_the_hypothetical_apart(
    tmp_path: Path,
) -> None:
    out = tmp_path / "out"
    assert main(["--suite", str(SUITE), "--out", str(out)]) == 0
    report = json.loads((out / "report.json").read_text(encoding="utf-8"))
    assert report["policies"] == ["fixed", "group", "recommendation", "hypothetical"]
    classes = report["classes"]
    assert classes
    for task_class, block in classes.items():
        # One tuning case per route is far under the floor of ten fresh rows.
        slots = report["recommendation"][task_class]
        assert list(slots) == ["recommendation", "hypothetical"]
        observed = slots["recommendation"]
        assert isinstance(observed, list) and observed
        seen: list[str] = []
        for record in observed:
            assert record["abstained"] is True
            assert record["order"] == record["eligible"]
            assert record["eligible"] == [
                route for route in report["group"] if route in record["eligible"]
            ]
            assert "sparse-evidence" in record["reasons"]
            seen.extend(record["cases"])
        assert sorted(seen) == sorted(block["cases"])
        # An abstention leaves the configured order standing, so the rows equal the baseline.
        assert block["policies"]["recommendation"] == block["policies"]["group"]
        # The hypothetical slot is reported apart from the policy that would be used.
        assert "hypothetical" in block["comparisons"]
    assert report["overall"]["policies"]["recommendation"] == report["overall"]["policies"]["group"]
    assert report["overall"]["comparisons"]["recommendation"]["wins"] == 0
    assert report["overall"]["comparisons"]["recommendation"]["losses"] == 0
    markdown = (out / "report.md").read_text(encoding="utf-8")
    assert "`hypothetical` (same, reported apart, never an observed result)" in markdown
    for task_class in classes:
        # The Recommender table lists both slots of every class; the first column is padded.
        abstained_row = re.search(rf"\| {task_class} +\| recommendation +\| yes +\|", markdown)
        assert abstained_row is not None, task_class
        assert re.search(rf"\| {task_class} +\| hypothetical +\|", markdown) is not None


def test_script_writes_both_reports_under_the_project_interpreter(tmp_path: Path) -> None:
    out = tmp_path / "out"
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--suite", str(SUITE), "--out", str(out)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [str(out / "report.json"), str(out / "report.md")]
    report = json.loads((out / "report.json").read_text(encoding="utf-8"))
    assert (report["heldOutCases"], report["claims"], report["policies"]) == (
        48,
        CLAIMS,
        ["fixed", "group", "recommendation", "hypothetical"],
    )
    assert (
        (out / "report.md").read_text(encoding="utf-8").startswith("# Routing evaluation report\n")
    )


# --- Import weight --------------------------------------------------------------------------


def test_module_imports_only_the_standard_library_and_four_agent_modules() -> None:
    source = Path(evaluation.__file__).read_text(encoding="utf-8")
    imported: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, f"relative import: {ast.unparse(node)}"
            imported.update(f"{node.module}.{alias.name}" for alias in node.names)
    stdlib = sys.stdlib_module_names
    outside = sorted(name for name in imported if name.partition(".")[0] not in stdlib)
    assert outside == [
        "pitwall.agents.outcome_stats",
        "pitwall.agents.policy",
        "pitwall.agents.recommend",
        "pitwall.agents.route_explain",
    ]
