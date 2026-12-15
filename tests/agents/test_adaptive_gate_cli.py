"""CLI tests for `pitwall agents adaptive`: the gate and the recorded decisions."""

from __future__ import annotations

import ast
import hashlib
import json
import stat
import subprocess
import sys
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from pitwall.agents import adaptive_gate, cli
from tests.agents.test_adaptive_gate import (
    AUDIT,
    CLASS,
    COMPARISON,
    REPORT,
    SUITE_V1_CLASSES,
    _changed,
    suite_v1_report,
)

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "tests" / "fixtures" / "adaptive"
STATE_HOME = "PITWALL_AGENTS_STATE_HOME"
#: sysexits.h EX_DATAERR: an input file was missing, unreadable or malformed.
EX_DATAERR = 65
UNAUDITED = "false-acceptance-unaudited,safety-unaudited"
#: What the real suite v1 report holds every class for: 6 pairs and no audit.
SUITE_V1_REASONS = "false-acceptance-unaudited,insufficient-benefit,safety-unaudited,underpowered"
# Every option of each leaf command, as the parser declares it.
OPTIONS = {
    "gate": ("--report", "--audit", "--record", "--json"),
    "decisions": ("--json",),
    "status": ("--json",),
    "enable": (),
    "disable": (),
}
RECORD_KEYS = {
    "schemaVersion",
    "decisionId",
    "decidedAt",
    "gateVersion",
    "policyRevision",
    "class",
    "verdict",
    "reasons",
    "evidence",
    "limitations",
    "reportDigest",
    "auditDigest",
    "rollbackCommand",
}


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """Point the CLI at a state root that does not exist yet."""

    state = tmp_path / "state"
    monkeypatch.setenv(STATE_HOME, str(state))
    return {STATE_HOME: str(state)}


@pytest.fixture
def report() -> Path:
    return FIXTURES / "report-promote.json"


@pytest.fixture
def audit() -> Path:
    return FIXTURES / "audit-clean.json"


def _state(env: dict[str, str]) -> Path:
    return Path(env[STATE_HOME])


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _derived(tmp_path: Path, name: str, path: tuple[Any, ...], value: Any) -> Path:
    """A report derived from the controlled one by one changed field, written to a file."""

    target = tmp_path / name
    target.write_text(json.dumps(_changed(REPORT, path, value)), encoding="utf-8")
    return target


def _stable(record: Mapping[str, Any]) -> dict[str, Any]:
    """A record without the two fields every run decides afresh: its id and its time."""

    return {key: value for key, value in record.items() if key not in {"decisionId", "decidedAt"}}


def test_gate_prints_one_line_per_class(
    capsys: pytest.CaptureFixture[str], env: dict[str, str], report: Path, audit: Path
) -> None:
    assert cli.main(["adaptive", "gate", "--report", str(report), "--audit", str(audit)]) == 0
    assert capsys.readouterr().out == "code-repair PROMOTE -\n"
    assert not _state(env).exists()  # the gate writes nothing unless asked to record


def test_gate_exits_zero_when_every_class_holds(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    env: dict[str, str],
    report: Path,
    audit: Path,
) -> None:
    held = _derived(tmp_path, "held.json", (*COMPARISON, "p95TimeRatio"), 1.2)

    assert cli.main(["adaptive", "gate", "--report", str(held), "--audit", str(audit)]) == 0
    assert capsys.readouterr().out == "code-repair HOLD p95-regression\n"


def test_gate_without_an_audit_holds_the_class_as_unaudited(
    capsys: pytest.CaptureFixture[str], env: dict[str, str], report: Path
) -> None:
    assert cli.main(["adaptive", "gate", "--report", str(report)]) == 0
    assert capsys.readouterr().out == f"code-repair HOLD {UNAUDITED}\n"


def test_gate_json_prints_the_records(
    capsys: pytest.CaptureFixture[str], env: dict[str, str], report: Path, audit: Path
) -> None:
    assert (
        cli.main(["adaptive", "gate", "--report", str(report), "--audit", str(audit), "--json"])
        == 0
    )
    [record] = json.loads(capsys.readouterr().out)

    assert set(record) == RECORD_KEYS
    assert uuid.UUID(record["decisionId"]).version == 4
    assert record["decidedAt"].endswith("Z")
    report_digest, audit_digest = _digest(report), _digest(audit)
    [expected] = adaptive_gate.evaluate_report(
        REPORT,
        AUDIT,
        report_digest=report_digest,
        audit_digest=audit_digest,
        now=record["decidedAt"],
    )
    assert _stable(record) == _stable(expected.to_record())
    assert (record["reportDigest"], record["auditDigest"]) == (report_digest, audit_digest)
    assert record["policyRevision"] == adaptive_gate.policy_revision(report_digest, audit_digest)
    assert record["rollbackCommand"] == "pitwall agents adaptive disable"


def test_an_empty_report_decides_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], env: dict[str, str], report: Path
) -> None:
    empty = tmp_path / "empty.json"
    empty.write_text('{"protocolVersion": 1, "classes": {}}', encoding="utf-8")

    for extra in ([], ["--json"], ["--record"]):
        assert cli.main(["adaptive", "gate", "--report", str(empty), *extra]) == 0
        assert capsys.readouterr().out == ("[]\n" if extra == ["--json"] else "")
    assert not _state(env).exists()


def test_gate_records_then_decisions_shows_the_latest(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    env: dict[str, str],
    report: Path,
    audit: Path,
) -> None:
    assert (
        cli.main(["adaptive", "gate", "--report", str(report), "--audit", str(audit), "--record"])
        == 0
    )
    assert capsys.readouterr().out == "code-repair PROMOTE -\n"
    path = adaptive_gate.decisions_path(env)
    assert path == _state(env) / "adaptive" / "decisions.jsonl"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    [stored] = adaptive_gate.load_decisions(env)
    assert (stored.verdict, stored.report_digest, stored.audit_digest) == (
        "PROMOTE",
        _digest(report),
        _digest(audit),
    )

    assert cli.main(["adaptive", "decisions"]) == 0
    assert capsys.readouterr().out == "code-repair PROMOTE -\nrecords=1\n"

    held = _derived(tmp_path, "held.json", (*COMPARISON, "p95TimeRatio"), 1.2)
    assert cli.main(["adaptive", "gate", "--report", str(held), "--record", "--json"]) == 0
    [record] = json.loads(capsys.readouterr().out)
    assert (record["verdict"], record["reasons"], record["auditDigest"]) == (
        "HOLD",
        ["false-acceptance-unaudited", "p95-regression", "safety-unaudited"],
        None,
    )

    assert cli.main(["adaptive", "decisions"]) == 0
    assert capsys.readouterr().out == (
        "code-repair HOLD false-acceptance-unaudited,p95-regression,safety-unaudited\nrecords=2\n"
    )

    assert cli.main(["adaptive", "decisions", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert set(payload) == {"current", "records"}
    assert payload["records"] == 2
    assert payload["current"] == [adaptive_gate.current_verdicts(env)[CLASS].to_record()]
    assert payload["current"][0]["verdict"] == "HOLD"


def test_gate_writes_nothing_without_record(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    env: dict[str, str],
    report: Path,
    audit: Path,
) -> None:
    for argv in (
        ["--report", str(report)],
        ["--report", str(report), "--audit", str(audit), "--json"],
    ):
        assert cli.main(["adaptive", "gate", *argv]) == 0
    capsys.readouterr()
    assert not _state(env).exists()


def test_decisions_on_an_empty_state_prints_a_count_of_zero(
    capsys: pytest.CaptureFixture[str], env: dict[str, str]
) -> None:
    assert cli.main(["adaptive", "decisions"]) == 0
    assert capsys.readouterr().out == "records=0\n"
    assert cli.main(["adaptive", "decisions", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {"current": [], "records": 0}
    assert not _state(env).exists()


@pytest.mark.parametrize(
    ("kind", "message"),
    [
        pytest.param("protocol", "report.protocolVersion must be 1, got 2", id="wrong-protocol"),
        pytest.param("json", "{path} is not a JSON document", id="not-json"),
        pytest.param("audit", "audit.schemaVersion must be 1, got None", id="malformed-audit"),
        pytest.param(
            "missing", "{path} cannot be read: No such file or directory", id="missing-file"
        ),
        pytest.param("directory", "{path} cannot be read: Is a directory", id="directory"),
    ],
)
def test_malformed_input_exits_65_and_records_nothing(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    env: dict[str, str],
    report: Path,
    audit: Path,
    kind: str,
    message: str,
) -> None:
    bad = tmp_path / "bad.json"
    contents = {
        "protocol": '{"protocolVersion": 2}',
        "json": "{",
        "audit": '{"classes": {}}',
    }
    if kind in contents:
        bad.write_text(contents[kind], encoding="utf-8")
    elif kind == "directory":
        bad.mkdir()
    argv = ["adaptive", "gate", "--report", str(bad), "--audit", str(audit), "--record"]
    if kind == "audit":
        argv = ["adaptive", "gate", "--report", str(report), "--audit", str(bad), "--record"]

    assert cli.main(argv) == EX_DATAERR

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == f"pitwall agents: {message.format(path=bad)}\n"
    assert not _state(env).exists()


@pytest.mark.parametrize(
    ("path", "value"),
    [
        pytest.param((*COMPARISON, "acceptanceDifference", "low"), None, id="ok-null-bound"),
        pytest.param(
            (*COMPARISON, "costBounds"),
            {"low": 0.5, "high": 1.5, "sameDirection": True},
            id="bounds-straddle",
        ),
        pytest.param(
            (*COMPARISON, "costBounds"),
            {"low": None, "high": 0.4, "sameDirection": True},
            id="bounds-null",
        ),
        pytest.param((*COMPARISON, "p95TimeRatio"), -3.0, id="negative-ratio"),
        pytest.param(
            ("classes", CLASS, "policies", "recommendation", "costPerAccepted", "value"),
            -0.01,
            id="negative-cost",
        ),
        pytest.param(
            (*COMPARISON, "acceptanceDifference", "low"),
            0.9,
            id="low-above-high",
        ),
    ],
)
def test_incoherent_measures_exit_65(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    env: dict[str, str],
    audit: Path,
    path: tuple[Any, ...],
    value: Any,
) -> None:
    report_path = tmp_path / "report.json"
    report_path.write_text(json.dumps(_changed(REPORT, path, value)), encoding="utf-8")

    assert (
        cli.main(
            ["adaptive", "gate", "--report", str(report_path), "--audit", str(audit), "--record"]
        )
        == EX_DATAERR
    )

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.startswith("pitwall agents: ")
    assert "Traceback" not in captured.err
    assert not _state(env).exists()


def test_an_unwritable_store_exits_one_without_a_traceback(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], env: dict[str, str], report: Path
) -> None:
    (_state(env) / "adaptive").parent.mkdir(parents=True)
    (_state(env) / "adaptive").write_text("not a directory", encoding="utf-8")

    assert cli.main(["adaptive", "gate", "--report", str(report), "--record"]) == 1
    captured = capsys.readouterr()
    assert (
        captured.out == f"code-repair HOLD {UNAUDITED}\n"
    )  # the gate ran before the store refused
    assert captured.err.startswith("pitwall agents: ")
    assert "Traceback" not in captured.err


def test_decisions_on_a_malformed_store_exits_one(
    capsys: pytest.CaptureFixture[str], env: dict[str, str]
) -> None:
    path = adaptive_gate.decisions_path(env)
    path.parent.mkdir(parents=True)
    path.write_text("garbage\n", encoding="utf-8")

    assert cli.main(["adaptive", "decisions"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == f"pitwall agents: decision record {path}:1 is not JSON\n"


@pytest.mark.parametrize(
    "argv",
    [
        (),
        ("gate",),
        ("gate", "--report"),
        ("no-such",),
        ("gate", "--report", "x", "--audit"),
    ],
)
def test_usage_errors_exit_two_before_anything_runs(
    env: dict[str, str], capsys: pytest.CaptureFixture[str], argv: tuple[str, ...]
) -> None:
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["adaptive", *argv])

    assert excinfo.value.code == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "usage: pitwall agents adaptive" in captured.err
    assert not _state(env).exists()


@pytest.mark.parametrize(("leaf", "options"), sorted(OPTIONS.items()))
def test_help_names_every_option(
    env: dict[str, str], capsys: pytest.CaptureFixture[str], leaf: str, options: tuple[str, ...]
) -> None:
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["adaptive", leaf, "--help"])

    assert excinfo.value.code == 0
    help_text = capsys.readouterr().out
    assert help_text.startswith(f"usage: pitwall agents adaptive {leaf} ")
    for option in options:
        assert option in help_text


def test_the_group_has_exactly_gate_and_decisions(
    env: dict[str, str], capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["adaptive", "--help"])

    assert excinfo.value.code == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == (
        "usage: pitwall agents adaptive [-h] {gate,decisions,status,enable,disable} ..."
    )


def test_the_real_suite_v1_report_through_the_cli(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], env: dict[str, str]
) -> None:
    report, digest = suite_v1_report()
    path = tmp_path / "report.json"
    path.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    assert cli.main(["adaptive", "gate", "--report", str(path), "--record"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines == [f"{name} HOLD {SUITE_V1_REASONS}" for name in SUITE_V1_CLASSES]

    assert cli.main(["adaptive", "decisions"]) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[:-1] == lines
    assert out[-1] == "records=8"
    stored = adaptive_gate.load_decisions(env)
    assert {decision.report_digest for decision in stored} == {digest}
    assert {decision.verdict for decision in stored} == {"HOLD"}


# Import weight


def test_the_gate_is_imported_only_inside_a_function() -> None:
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

    assert "adaptive_gate" in imported  # the handler imports it
    assert "adaptive" in imported  # status, enable and disable import it inside the handler
    assert "adaptive_gate" not in at_module_level
    assert "adaptive" not in at_module_level


def test_building_the_parser_and_printing_help_does_not_import_the_gate(tmp_path: Path) -> None:
    """A fresh interpreter answers from ``sys.modules``; this module has already imported the gate."""

    probe = """
import sys
from pitwall.agents import cli
for argv, code in (
    (["adaptive", "--help"], 0),
    (["adaptive", "gate", "--help"], 0),
    (["adaptive", "decisions", "--help"], 0),
    (["adaptive", "status", "--help"], 0),
    (["adaptive", "enable", "--help"], 0),
    (["adaptive", "disable", "--help"], 0),
    (["adaptive"], 2),
):
    try:
        cli.main(argv)
    except SystemExit as exc:
        assert exc.code == code, (argv, exc.code)
    else:
        raise AssertionError(f"{argv} did not exit")
print("pitwall.agents.adaptive_gate" in sys.modules)
print("pitwall.agents.adaptive" in sys.modules)
"""
    result = subprocess.run(
        [sys.executable, "-c", probe],
        env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path)},
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stderr[-600:]
    # argparse writes --help to stdout, ahead of the probe's two answers.
    assert result.stdout.strip().splitlines()[-2:] == ["False", "False"]
