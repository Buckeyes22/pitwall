"""CLI tests for `pitwall agents outcomes`."""

from __future__ import annotations

import ast
import hashlib
import json
import uuid
from pathlib import Path

import pytest

from pitwall.agents import cli, outcome_labels
from tests.agents.test_outcome_labels import LATER, _entry, _env, _run

ROOT = Path(__file__).resolve().parents[2]
STATE_HOME = "PITWALL_AGENTS_STATE_HOME"
UNKNOWN = "7c9e6679-7425-40de-944b-e07fc1f0b0d1"
ACCEPTED = ("--verdict", "accepted", "--source", "human", "--class", "code-repair")
EMPTY_TOTALS = (
    "eligible=0 audited=0 unaudited=0 coverage=n/a verified=0 accepted-unaudited=0 rejected=0 "
    "unresolved=0 reversed=0 invalid=0 invalidLines=0"
)
HEADER = (
    "class harness model eligible audited unaudited coverage verified accepted-unaudited "
    "rejected unresolved reversed invalid"
)
# Every option of each leaf command, as docs/agents/outcomes.md documents it.
OPTIONS = {
    "label": (
        "--verdict",
        "--source",
        "--class",
        "--difficulty",
        "--reason",
        "--evidence",
        "--fix-rounds",
        "--minutes",
        "--json",
    ),
    "correct": (
        "--verdict",
        "--source",
        "--class",
        "--difficulty",
        "--reason",
        "--evidence",
        "--fix-rounds",
        "--minutes",
        "--retract",
        "--json",
    ),
    "reverse": ("--reason", "--json"),
    "report": ("--since", "--json"),
}


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """Point the CLI at a state root that does not exist yet."""

    state = tmp_path / "state"
    monkeypatch.setenv(STATE_HOME, str(state))
    return _env(state)


def _state(env: dict[str, str]) -> Path:
    return Path(env[STATE_HOME])


def _label(capsys: pytest.CaptureFixture[str], env: dict[str, str], run: Path, *extra: str) -> str:
    """Record an accepted label through the CLI and return the id it printed."""

    assert cli.main(["outcomes", "label", run.name, *ACCEPTED, *extra]) == 0
    label_id = capsys.readouterr().out.strip()
    assert uuid.UUID(label_id).version == 4
    return label_id


def _snapshot(root: Path) -> dict[str, tuple[bool, int, str | None]]:
    """Every directory and file under root: is it a directory, its mtime, its content digest."""

    if not root.exists():
        return {}
    return {
        path.relative_to(root).as_posix(): (
            path.is_dir(),
            path.stat().st_mtime_ns,
            None if path.is_dir() else hashlib.sha256(path.read_bytes()).hexdigest(),
        )
        for path in sorted(root.rglob("*"))
    }


def test_label_prints_the_label_id_then_the_record_as_json(
    env: dict[str, str], capsys: pytest.CaptureFixture[str]
) -> None:
    run = _run(_state(env))
    options = (
        "--difficulty",
        "high",
        "--reason",
        "tests pass",
        "--evidence",
        "reviews/42.md",
        "--fix-rounds",
        "1",
        "--minutes",
        "12.5",
    )

    assert cli.main(["outcomes", "label", run.name, *ACCEPTED, *options]) == 0
    label_id = capsys.readouterr().out.strip()
    [stored], invalid = outcome_labels.read_records(env)
    assert invalid == 0
    assert stored["labelId"] == label_id
    assert uuid.UUID(label_id).version == 4
    assert stored["subject"]["dispatchId"] == run.name
    assert (stored["verdict"], stored["source"], stored["taskClass"]) == (
        "accepted",
        "human",
        "code-repair",
    )
    assert (stored["difficulty"], stored["reason"], stored["evidenceRef"]) == (
        "high",
        "tests pass",
        "reviews/42.md",
    )
    assert (stored["fixRounds"], stored["minutes"]) == (1, 12.5)

    assert cli.main(["outcomes", "label", run.name, *ACCEPTED, *options, "--json"]) == 0
    record = json.loads(capsys.readouterr().out)

    assert record["kind"] == "label"
    assert record["subject"] == stored["subject"]
    for name in ("verdict", "source", "taskClass", "difficulty", "reason", "evidenceRef"):
        assert record[name] == stored[name]
    assert (record["fixRounds"], record["minutes"]) == (1, 12.5)
    assert record["labelId"] != label_id


def test_label_defaults_and_whole_minutes(
    env: dict[str, str], capsys: pytest.CaptureFixture[str]
) -> None:
    run = _run(_state(env))

    assert cli.main(["outcomes", "label", run.name, *ACCEPTED, "--minutes", "20", "--json"]) == 0
    record = json.loads(capsys.readouterr().out)

    assert record["difficulty"] == "unknown"
    assert (record["reason"], record["evidenceRef"], record["minutes"]) == (None, None, 20)
    assert record["fixRounds"] == 0


def test_correct_amends_retracts_and_refuses_to_change_nothing(
    env: dict[str, str], capsys: pytest.CaptureFixture[str]
) -> None:
    run = _run(_state(env))
    label_id = _label(capsys, env, run)
    path = outcome_labels.labels_path(env)

    assert (
        cli.main(["outcomes", "correct", label_id, "--verdict", "rejected", "--reason", "nits"])
        == 0
    )
    assert capsys.readouterr().out.strip() == f"{label_id} corrected"
    entry = _entry(env, run)
    assert (entry["verdict"], entry["status"], entry["reason"]) == ("rejected", "rejected", "nits")

    assert (
        cli.main(
            ["outcomes", "correct", label_id, "--difficulty", "high", "--fix-rounds", "2", "--json"]
        )
        == 0
    )
    correction = json.loads(capsys.readouterr().out)
    assert correction == {
        "schemaVersion": 1,
        "kind": "correction",
        "labelId": label_id,
        "recordedAt": correction["recordedAt"],
        "retract": False,
        "difficulty": "high",
        "fixRounds": 2,
    }
    assert (_entry(env, run)["difficulty"], _entry(env, run)["fixRounds"]) == ("high", 2)

    before = path.read_bytes()
    for extra in ([], ["--json"]):
        assert cli.main(["outcomes", "correct", label_id, *extra]) == 2
        captured = capsys.readouterr()
        assert captured.out == ""
        assert captured.err.strip() == (
            "pitwall agents: outcomes correct requires --retract or at least one of --verdict, "
            "--source, --class, --difficulty, --reason, --evidence, --fix-rounds, --minutes"
        )
    assert path.read_bytes() == before

    assert cli.main(["outcomes", "correct", label_id, "--retract"]) == 0
    assert capsys.readouterr().out.strip() == f"{label_id} retracted"
    assert outcome_labels.current_view(env) == {"labels": [], "outcomes": []}
    after = path.read_bytes()
    assert after.startswith(before)  # a retraction appends; nothing is rewritten
    assert len(after) > len(before)


def test_correct_refuses_a_correction_that_changes_nothing(
    env: dict[str, str], capsys: pytest.CaptureFixture[str]
) -> None:
    run = _run(_state(env))
    label_id = _label(capsys, env, run, "--difficulty", "high", "--minutes", "12")
    before = outcome_labels.labels_path(env).read_bytes()

    assert cli.main(["outcomes", "correct", label_id, "--difficulty", "high"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "pitwall agents: a correction must change at least one label field\n"
    assert outcome_labels.labels_path(env).read_bytes() == before

    # --minutes 12.0 parses to the float 12.0; the label holds integer 12; both are the same number.
    assert cli.main(["outcomes", "correct", label_id, "--minutes", "12.0"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "pitwall agents: a correction must change at least one label field\n"
    assert outcome_labels.labels_path(env).read_bytes() == before


def test_reverse_records_the_reversal(
    env: dict[str, str], capsys: pytest.CaptureFixture[str]
) -> None:
    run = _run(_state(env))
    label_id = _label(capsys, env, run)

    assert cli.main(["outcomes", "reverse", run.name, "--reason", "rollback"]) == 0
    assert capsys.readouterr().out.strip() == f"{label_id} reversed: rollback"
    assert _entry(env, run)["excludedBecause"] == "reversal:rollback"

    assert cli.main(["outcomes", "reverse", run.name[:8], "--reason", "reopened", "--json"]) == 0
    reversal = json.loads(capsys.readouterr().out)
    assert reversal == {
        "schemaVersion": 1,
        "kind": "reversal",
        "labelId": label_id,
        "dispatchId": run.name,
        "reason": "reopened",
        "recordedAt": reversal["recordedAt"],
    }


def test_report_prints_totals_then_one_row_per_group_with_its_sample_size(
    env: dict[str, str], capsys: pytest.CaptureFixture[str]
) -> None:
    state = _state(env)
    verified = _run(state)
    _run(state, provider="claude", requested_model="opus")  # never labelled
    _run(state, versioned=False)  # a legacy result is not eligible and prints no row
    _label(capsys, env, verified)

    assert cli.main(["outcomes", "report"]) == 0
    lines = capsys.readouterr().out.splitlines()

    assert lines == [
        "eligible=2 audited=1 unaudited=1 coverage=50.0% verified=1 accepted-unaudited=0 "
        "rejected=0 unresolved=0 reversed=0 invalid=0 invalidLines=0",
        "class       harness model   eligible audited unaudited coverage verified "
        "accepted-unaudited rejected unresolved reversed invalid",
        "code-repair codex   gpt-5.4 1        1       0         100.0%   1        0                  "
        "0        0          0        0",
        "unlabeled   claude  opus    1        0       1         0.0%     0        0                  "
        "0        0          0        0",
    ]

    assert cli.main(["outcomes", "report", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == outcome_labels.report(env)

    late = _run(state, finished_at=LATER)
    _label(capsys, env, late, "--class", "extraction")

    assert cli.main(["outcomes", "report", "--since", "2026-12-15"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == (
        "eligible=1 audited=1 unaudited=0 coverage=100.0% verified=1 accepted-unaudited=0 "
        "rejected=0 unresolved=0 reversed=0 invalid=0 invalidLines=0"
    )
    assert lines[2].split() == [
        "extraction",
        "codex",
        "gpt-5.4",
        "1",
        "1",
        "0",
        "100.0%",
        "1",
        "0",
        "0",
        "0",
        "0",
        "0",
    ]
    assert cli.main(["outcomes", "report", "--since", "2026-12-15", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == outcome_labels.report(env, since="2026-12-15")


def test_report_on_an_empty_state_has_no_coverage_and_creates_nothing(
    env: dict[str, str], capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["outcomes", "report", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload == outcome_labels.report(env)
    assert (payload["eligible"], payload["coverage"], payload["groups"]) == (0, None, [])

    assert cli.main(["outcomes", "report"]) == 0
    lines = capsys.readouterr().out.splitlines()

    assert lines[0] == EMPTY_TOTALS
    assert lines[1:] == [HEADER]
    assert not _state(env).exists()


def test_report_never_counts_a_transport_only_success_as_verified(
    env: dict[str, str], capsys: pytest.CaptureFixture[str]
) -> None:
    run = _run(_state(env), expected="transport", stdout=b"copied 3 files\n")
    _label(capsys, env, run)

    assert cli.main(["outcomes", "report", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert (payload["verified"], payload["acceptedUnaudited"], payload["audited"]) == (0, 1, 1)
    assert payload["coverage"] == 1.0

    assert cli.main(["outcomes", "report"]) == 0
    assert " verified=0 accepted-unaudited=1 " in capsys.readouterr().out.splitlines()[0]


def test_report_writes_nothing_under_the_state_root(
    env: dict[str, str], capsys: pytest.CaptureFixture[str]
) -> None:
    state = _state(env)
    accepted = _run(state)
    rejected = _run(state)
    _label(capsys, env, accepted)
    rejected_id = _label(capsys, env, rejected)
    assert (
        cli.main(["outcomes", "correct", rejected_id, "--verdict", "rejected", "--reason", "x"])
        == 0
    )
    assert cli.main(["outcomes", "reverse", accepted.name, "--reason", "regression"]) == 0
    capsys.readouterr()
    before = _snapshot(state)
    assert before  # the state holds the runs and the records before the report reads them

    for argv in (("report",), ("report", "--json"), ("report", "--since", "2026-12-01")):
        assert cli.main(["outcomes", *argv]) == 0
        capsys.readouterr()

    assert _snapshot(state) == before


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (("label", UNKNOWN, *ACCEPTED), f"run '{UNKNOWN}' not found"),
        (("label", "", *ACCEPTED), "dispatch id must be a non-empty string"),
        (
            ("correct", UNKNOWN, "--verdict", "rejected", "--reason", "typo"),
            f"unknown label '{UNKNOWN}'",
        ),
        (
            ("reverse", UNKNOWN, "--reason", "rollback"),
            f"dispatch '{UNKNOWN}' has no label to reverse",
        ),
        (("report", "--since", "last week"), "since must be an ISO-8601 time, got 'last week'"),
    ],
)
def test_errors_exit_one_with_the_message_on_stderr(
    env: dict[str, str],
    capsys: pytest.CaptureFixture[str],
    argv: tuple[str, ...],
    message: str,
) -> None:
    assert cli.main(["outcomes", *argv]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == f"pitwall agents: {message}\n"
    assert not outcome_labels.labels_path(env).exists()


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        (
            ("--verdict", "rejected", "--source", "human", "--class", "code-repair"),
            "a rejected label requires a reason",
        ),
        (
            (*ACCEPTED, "--evidence", "https://user:pass@example.com/review/1"),
            "evidence_ref must not embed credentials (user:password@)",
        ),
        ((*ACCEPTED, "--minutes", "nan"), "minutes must be a finite non-negative number or null"),
        (
            (*ACCEPTED, "--reason", "two\nlines"),
            "reason must be a single line of at most 200 characters",
        ),
    ],
)
def test_a_refused_label_exits_one_and_records_nothing(
    env: dict[str, str],
    capsys: pytest.CaptureFixture[str],
    extra: tuple[str, ...],
    message: str,
) -> None:
    run = _run(_state(env))

    assert cli.main(["outcomes", "label", run.name, *extra]) == 1
    assert capsys.readouterr().err == f"pitwall agents: {message}\n"
    assert not outcome_labels.labels_path(env).exists()


def test_an_unwritable_store_exits_one_without_a_traceback(
    env: dict[str, str], capsys: pytest.CaptureFixture[str]
) -> None:
    run = _run(_state(env))
    (_state(env) / "outcomes").write_text("not a directory", encoding="utf-8")

    assert cli.main(["outcomes", "label", run.name, *ACCEPTED, "--json"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.startswith("pitwall agents: ")
    assert "labels.jsonl" in captured.err
    assert "Traceback" not in captured.err


@pytest.mark.parametrize(
    "argv",
    [
        (),
        ("label", UNKNOWN),
        ("label", UNKNOWN, "--verdict", "maybe", "--source", "human", "--class", "code-repair"),
        ("label", UNKNOWN, "--verdict", "accepted", "--source", "peer", "--class", "code-repair"),
        ("label", UNKNOWN, "--verdict", "accepted", "--source", "human", "--class", "bug-fix"),
        ("label", UNKNOWN, *ACCEPTED, "--difficulty", "trivial"),
        ("label", UNKNOWN, *ACCEPTED, "--fix-rounds", "two"),
        ("label", UNKNOWN, *ACCEPTED, "--minutes", "soon"),
        ("reverse", UNKNOWN),
        ("reverse", UNKNOWN, "--reason", "changed-my-mind"),
    ],
)
def test_usage_errors_exit_two_before_anything_is_recorded(
    env: dict[str, str], capsys: pytest.CaptureFixture[str], argv: tuple[str, ...]
) -> None:
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["outcomes", *argv])

    assert excinfo.value.code == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "usage: pitwall agents outcomes" in captured.err
    assert not _state(env).exists()


@pytest.mark.parametrize(("leaf", "options"), sorted(OPTIONS.items()))
def test_help_names_every_option(
    env: dict[str, str], capsys: pytest.CaptureFixture[str], leaf: str, options: tuple[str, ...]
) -> None:
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["outcomes", leaf, "--help"])

    assert excinfo.value.code == 0
    help_text = capsys.readouterr().out
    assert help_text.startswith(f"usage: pitwall agents outcomes {leaf} ")
    for option in options:
        assert option in help_text


def test_cli_choices_are_the_outcome_store_constants() -> None:
    assert cli._OUTCOME_VERDICTS == outcome_labels.VERDICTS
    assert cli._OUTCOME_SOURCES == outcome_labels.SOURCES
    assert cli._OUTCOME_CLASSES == outcome_labels.TASK_CLASSES
    assert cli._OUTCOME_DIFFICULTY == outcome_labels.DIFFICULTY
    assert cli._OUTCOME_REVERSAL_REASONS == outcome_labels.REVERSAL_REASONS


def test_the_outcome_store_is_imported_only_inside_a_function() -> None:
    tree = ast.parse((ROOT / "src/pitwall/agents/cli.py").read_text(encoding="utf-8"))
    imported: set[str] = set()
    at_module_level: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names = {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            names = {node.module or "", *(alias.name for alias in node.names)}
        else:
            continue
        imported |= names
        if node.col_offset == 0:
            at_module_level |= names

    assert "outcome_labels" in imported  # the handlers import it
    assert "outcome_labels" not in at_module_level
