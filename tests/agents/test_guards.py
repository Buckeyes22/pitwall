"""Guard registry tests (plan Task 25a: entries, measures and "did not hold").

The registry is a tracked JSON file. Everything here is pure logic: the file is
read, validated and rendered, measures are computed from rows, and an entry is
matched against incidents. Nothing in this module writes to the file.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from pitwall.agents.guards import (
    GuardsError,
    did_not_hold,
    guard_measures,
    read_registry,
    registry_entry,
    render_registry,
    with_entry,
    with_state,
)

DATE = "2026-12-01T10:00:00Z"
AFTER = "2026-12-03T10:00:00Z"
BEFORE = "2026-11-01T10:00:00Z"
GATE_ARGV = ["pytest", "-q", "tests/test_x.py::test_y"]
GATE_TEST = "tests/test_x.py::test_y"
GATE_COMMAND = " ".join(GATE_ARGV)


@dataclass(frozen=True)
class Found:
    """The subset of ``inspection.Incident`` this module matches against."""

    signature: str
    task_id: str
    command: str
    area: str | None
    at: str


def make_entry(**overrides: Any) -> dict[str, Any]:
    values: dict[str, Any] = {
        "guard_id": "guard-1",
        "title": "Gate fails when the index regresses",
        "explanation": "The gate fails when the drop index regresses.",
        "kind": "gate",
        "signature": "sig-abc",
        "command": None,
        "area": None,
        "gate": {"argv": list(GATE_ARGV), "test": GATE_TEST},
        "task_id": "task-1",
        "date": DATE,
    }
    values.update(overrides)
    return registry_entry(**values)


def write_registry(root: Path, document: dict[str, Any]) -> Path:
    path = root / ".pitwall" / "guards.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render_registry(document), encoding="utf-8")
    return path


def row(
    at: str,
    *,
    command: str = GATE_COMMAND,
    error: str = f"FAILED {GATE_TEST} - boom",
    green: bool = False,
) -> dict[str, Any]:
    return {"at": at, "command": command, "error": error, "green": green}


def test_registry_round_trip_and_missing_file_is_empty(tmp_path: Path) -> None:
    assert read_registry(tmp_path) == {"schemaVersion": 1, "guards": []}

    document = with_entry(read_registry(tmp_path), make_entry())
    path = write_registry(tmp_path, document)

    assert path.is_file()
    assert read_registry(tmp_path) == document
    assert read_registry(tmp_path, ".pitwall/guards.json") == document


def test_render_is_stable_and_minimal(tmp_path: Path) -> None:
    document = with_entry(
        with_entry(
            read_registry(tmp_path),
            make_entry(),
        ),
        make_entry(
            guard_id="guard-2",
            kind="instruction",
            gate=None,
            signature=None,
            command="ruff check",
            area="src/pitwall",
            title="Brief line about ruff",
            explanation="The brief tells the executor to keep ruff clean.",
        ),
    )

    first = render_registry(document)
    second = render_registry(json.loads(first))

    assert first == second
    assert first.endswith("}\n")
    assert not first.endswith("\n\n")
    assert first.startswith('{\n  "guards": [\n')
    assert '"schemaVersion": 1' in first
    # Two-space indent, no tabs, no trailing whitespace on any line.
    for line in first.splitlines():
        assert "\t" not in line
        assert line == line.rstrip()
        assert (len(line) - len(line.lstrip(" "))) % 2 == 0
    assert json.loads(first) == document


def test_explanation_must_be_one_sentence_without_excerpt() -> None:
    with pytest.raises(GuardsError, match="explanation"):
        make_entry(explanation="x" * 301)
    with pytest.raises(GuardsError, match="explanation"):
        make_entry(explanation="First line.\nSecond line.")
    with pytest.raises(GuardsError, match="explanation"):
        make_entry(explanation="")
    with pytest.raises(GuardsError, match="explanation"):
        make_entry(explanation="   ")

    # Exactly the limit is allowed.
    assert make_entry(explanation="x" * 300)["explanation"] == "x" * 300


def test_title_and_text_fields_must_be_one_line() -> None:
    # Each call pins one of the ``_text`` / ``_optional_text`` newline checks.
    with pytest.raises(GuardsError, match="title must be one line"):
        make_entry(title="First line\nSecond line")
    with pytest.raises(GuardsError, match="taskId must be one line"):
        make_entry(task_id="T-001\nT-002")
    with pytest.raises(GuardsError, match="signature must be one line"):
        make_entry(signature="sig-abc\rsig-def")
    with pytest.raises(GuardsError, match="class must be one line"):
        make_entry(
            signature=None,
            command="pytest -q\nruff check",
            area="src/pitwall",
        )
    with pytest.raises(GuardsError, match="area must be one line"):
        make_entry(signature=None, command="pytest -q", area="src/pitwall\nsrc/other")
    with pytest.raises(GuardsError, match="gate test must be one line"):
        make_entry(gate={"argv": list(GATE_ARGV), "test": "tests/test_x.py::test_y\nother"})


def test_gate_kind_requires_gate_and_other_kinds_forbid_it() -> None:
    with pytest.raises(GuardsError, match="gate"):
        make_entry(gate=None)
    with pytest.raises(GuardsError, match="gate"):
        make_entry(kind="instruction")
    with pytest.raises(GuardsError, match="gate"):
        make_entry(kind="nothing")
    with pytest.raises(GuardsError, match="gate"):
        make_entry(gate={"argv": list(GATE_ARGV)})
    with pytest.raises(GuardsError, match="gate"):
        make_entry(gate={"argv": [], "test": GATE_TEST})
    with pytest.raises(GuardsError, match="gate"):
        make_entry(gate={"argv": list(GATE_ARGV), "test": ""})

    assert make_entry(kind="instruction", gate=None)["gate"] is None


def test_duplicate_id_and_unknown_id_raise(tmp_path: Path) -> None:
    document = with_entry(read_registry(tmp_path), make_entry())

    with pytest.raises(GuardsError, match="duplicate"):
        with_entry(document, make_entry())

    with pytest.raises(GuardsError, match="no guard"):
        with_state(document, "guard-missing", "retired")


def test_retire_keeps_the_entry_and_never_mutates_the_input(tmp_path: Path) -> None:
    document = with_entry(read_registry(tmp_path), make_entry())
    snapshot = json.loads(json.dumps(document))

    retired = with_state(document, "guard-1", "retired")

    assert document == snapshot
    assert document["guards"][0]["state"] == "active"
    assert len(retired["guards"]) == 1
    assert retired["guards"][0]["state"] == "retired"
    assert retired["guards"][0]["id"] == "guard-1"

    with pytest.raises(GuardsError):
        with_state(document, "guard-1", "archived")


def test_measures_computed_and_never_written(tmp_path: Path) -> None:
    entry = make_entry()
    path = write_registry(tmp_path, with_entry(read_registry(tmp_path), entry))
    before = path.read_bytes()

    measures = guard_measures(entry, [row(AFTER)])

    assert measures["caughtSinceBuilt"] == 1
    assert path.read_bytes() == before


def test_caught_counts_only_matching_red_rows_after_the_guard_date() -> None:
    entry = make_entry()
    rows = [
        row(AFTER),
        row(AFTER, error="FAILED tests/test_other.py - boom"),
        row(AFTER, command="ruff check"),
        row(BEFORE),
        row(AFTER, green=True),
    ]

    assert guard_measures(entry, rows)["caughtSinceBuilt"] == 1


def test_runs_since_built_and_last_red() -> None:
    entry = make_entry()
    rows = [
        row(BEFORE),
        row("2026-12-02T10:00:00Z"),
        row("2026-12-04T10:00:00Z"),
        row("2026-12-05T10:00:00Z", green=True),
    ]

    measures = guard_measures(entry, rows)

    assert measures == {
        "caughtSinceBuilt": 2,
        "runsSinceBuilt": 3,
        "lastRed": "2026-12-04T10:00:00Z",
    }

    trivial = make_entry(
        guard_id="guard-2",
        kind="instruction",
        gate=None,
        signature="sig-abc",
    )
    assert guard_measures(trivial, rows) == {
        "caughtSinceBuilt": 0,
        "runsSinceBuilt": 0,
        "lastRed": None,
    }


def test_did_not_hold_by_signature_and_by_class_and_area() -> None:
    by_signature = make_entry()
    by_class = make_entry(
        guard_id="guard-2",
        kind="instruction",
        gate=None,
        signature=None,
        command="pytest -q",
        area="src/pitwall",
        title="Brief line about the pytest class",
        explanation="The brief names the pytest failures in src/pitwall.",
    )
    found = [
        Found("sig-abc", "task-2", "ruff check", "src/x", AFTER),
        Found("sig-other", "task-3", "pytest -q", "src/pitwall", AFTER),
        Found("sig-other", "task-4", "pytest -q", "tests", AFTER),
    ]

    assert did_not_hold([by_signature, by_class], found) == [
        {
            "guardId": "guard-1",
            "title": by_signature["title"],
            "matched": "signature",
            "incidents": 1,
        },
        {
            "guardId": "guard-2",
            "title": by_class["title"],
            "matched": "class-area",
            "incidents": 1,
        },
    ]


def test_incidents_before_the_guard_date_do_not_count() -> None:
    entry = make_entry()
    found = [
        Found("sig-abc", "task-0", GATE_COMMAND, "src/x", DATE),
        Found("sig-abc", "task-1", GATE_COMMAND, "src/x", BEFORE),
    ]

    assert did_not_hold([entry], found) == []


def test_retired_entries_are_not_checked() -> None:
    entry = make_entry()
    retired = with_state(
        {"schemaVersion": 1, "guards": [entry]},
        "guard-1",
        "retired",
    )
    found = [Found("sig-abc", "task-2", GATE_COMMAND, "src/x", AFTER)]

    assert did_not_hold(retired["guards"], found) == []


@pytest.mark.parametrize(
    "corruption",
    ["not-json", "schema", "kind", "no-guards-key"],
)
def test_corrupt_registry_stops_with_restore_hint_and_repairs_nothing(
    tmp_path: Path, corruption: str
) -> None:
    document = with_entry(read_registry(tmp_path), make_entry())
    path = tmp_path / ".pitwall" / "guards.json"
    path.parent.mkdir(parents=True)
    if corruption == "not-json":
        raw = b'{"schemaVersion": 1, "guards": ['
    elif corruption == "schema":
        raw = json.dumps({"schemaVersion": 2, "guards": []}).encode()
    elif corruption == "kind":
        broken = json.loads(render_registry(document))
        broken["guards"][0]["kind"] = "vibes"
        raw = json.dumps(broken).encode()
    else:
        raw = json.dumps({"schemaVersion": 1}).encode()
    path.write_bytes(raw)

    with pytest.raises(GuardsError) as caught:
        read_registry(tmp_path)

    message = str(caught.value)
    assert str(path) in message
    assert "git checkout --" in message
    assert path.read_bytes() == raw
    assert not (path.parent / "guards.json.prev").exists()


def test_path_leaving_the_repo_is_refused(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()

    with pytest.raises(GuardsError):
        read_registry(repo, "../outside.json")

    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "guards.json").write_text(
        render_registry({"schemaVersion": 1, "guards": []}), encoding="utf-8"
    )
    (repo / ".pitwall").symlink_to(outside, target_is_directory=True)

    with pytest.raises(GuardsError):
        read_registry(repo)

    with pytest.raises(GuardsError):
        read_registry(repo, str(outside / "guards.json"))
