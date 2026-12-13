"""Gate runner tests (plan Task 4).

Each test drives a real git repository in ``tmp_path``. Gate commands are argv
arrays; nothing here runs through a shell.
"""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from pitwall.agents.evidence import EvidenceEntry, EvidenceStore, GateRunLog
from pitwall.agents.failure_signature import signature
from pitwall.agents.gate_config import GateCommand, GateConfig, parse_gate_config
from pitwall.agents.gates import GateResult, NoGatesConfigured, run_gates
from pitwall.agents.inspection import incidents

TASK_ID = "task-1"
DISPATCH_ID = "dispatch-1"
OTHER_SHA = "b" * 40


def git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def make_repo(path: Path) -> Path:
    path.mkdir(parents=True)
    git(path, "init", "-q", "-b", "main")
    git(path, "config", "user.email", "gate-tests@example.invalid")
    git(path, "config", "user.name", "Gate Tests")
    (path / "file.txt").write_text("one\n", encoding="utf-8")
    git(path, "add", "file.txt")
    git(path, "commit", "-q", "-m", "initial")
    return path


def py(code: str, *args: str) -> list[str]:
    return [sys.executable, "-c", code, *args]


def append_cmd(path: Path, text: str) -> list[str]:
    return py(
        "import sys\nopen(sys.argv[1], 'a', encoding='utf-8').write(sys.argv[2] + '\\n')",
        str(path),
        text,
    )


def config_of(*commands: list[str], setup: tuple[GateCommand, ...] = ()) -> GateConfig:
    return GateConfig(
        quick=tuple(GateCommand(argv=tuple(command)) for command in commands),
        full=(),
        setup=setup,
    )


def evidence_entry(
    sha: str,
    *,
    kind: str = "quick",
    green: bool = True,
    task_id: str = "other-task",
) -> EvidenceEntry:
    return EvidenceEntry(
        sha=sha,
        clean=True,
        kind=kind,
        commands=(),
        setup_hash="f" * 16,
        writer="orchestrator",
        task_id=task_id,
        dispatch_id="other-dispatch",
        round=0,
        at="2026-12-05T00:00:00Z",
        changed_paths=(),
        green=green,
        tampered=False,
    )


def wait_for_marker(marker: Path) -> None:
    deadline = time.monotonic() + 30
    while not marker.exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert marker.exists()


def sleeping_gate(marker: Path, seconds: float) -> list[str]:
    return py(
        "import sys, time\n"
        "open(sys.argv[1], 'w', encoding='utf-8').write('started')\n"
        f"time.sleep({seconds})",
        str(marker),
    )


def run(
    path: Path,
    config: GateConfig,
    *,
    extra: tuple[tuple[str, ...], ...] = (),
    run_setup: bool = False,
) -> tuple[GateResult, EvidenceStore, GateRunLog]:
    state = path / "state"
    store = EvidenceStore(state)
    log = GateRunLog(state)
    result = run_gates(
        {},
        worktree=path / "repo",
        config=config,
        kind="quick",
        store=store,
        log=log,
        task_id=TASK_ID,
        dispatch_id=DISPATCH_ID,
        round=0,
        extra=extra,
        run_setup=run_setup,
        slot_dir=path / "slots",
    )
    return result, store, log


def test_green_run_records_entry_and_log_row(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    head = git(repo, "rev-parse", "HEAD")
    config = config_of([sys.executable, "-c", "raise SystemExit(0)"], py("pass"))

    result, store, log = run(tmp_path, config)

    assert result.green is True
    entry = result.entry
    assert entry.sha == head
    assert entry.clean is True
    assert entry.kind == "quick"
    assert len(entry.commands) == 2
    assert entry.setup_hash == config.setup_hash()
    assert entry.writer == "orchestrator"
    assert entry.task_id == TASK_ID
    assert entry.dispatch_id == DISPATCH_ID
    assert entry.round == 0
    assert entry.green is True
    assert entry.tampered is False
    assert entry.changed_paths == ("file.txt",)
    assert store.latest(head, "quick", setup_hash=config.setup_hash()) == entry

    rows = list(log.rows())
    assert len(rows) == 1
    row = rows[0]
    assert row["at"] == entry.at
    assert row["taskId"] == TASK_ID
    assert row["round"] == 0
    assert row["kind"] == "quick"
    assert row["sha"] == head
    assert row["paths"] == ["file.txt"]
    assert row["error"] is None
    assert row["green"] is True
    assert row["void"] is False
    assert "stdout" not in row and "stderr" not in row


def test_red_run_stops_at_first_failing_command_and_records_signature(tmp_path: Path) -> None:
    make_repo(tmp_path / "repo")
    marker = tmp_path / "marker.txt"
    failing = py(
        "import sys\nsys.stderr.write('error: boom\\n')\nraise SystemExit(3)",
    )
    config = config_of(append_cmd(marker, "first"), failing, append_cmd(marker, "third"))

    result, _store, log = run(tmp_path, config)

    assert result.green is False
    assert result.entry.green is False
    assert len(result.entry.commands) == 2
    assert [command["exitCode"] for command in result.entry.commands] == [0, 3]
    assert result.entry.commands[1]["stderr"] == "error: boom\n"
    assert marker.read_text(encoding="utf-8") == "first\n"

    rows = list(log.rows())
    assert len(rows) == 1
    row = rows[0]
    assert row["green"] is False
    assert row["command"] == " ".join(failing)
    assert row["error"] == "error: boom"
    assert row["signature"] == signature(" ".join(failing), "error: boom")
    assert "error: boom" in result.output_tail


def test_no_commands_raises_no_gates_configured(tmp_path: Path) -> None:
    with pytest.raises(NoGatesConfigured):
        run(tmp_path, parse_gate_config(None))


def test_missing_executable_is_red_127(tmp_path: Path) -> None:
    make_repo(tmp_path / "repo")
    config = config_of(["definitely-not-a-real-binary-q4"])

    result, _store, _log = run(tmp_path, config)

    assert result.green is False
    assert result.entry.green is False
    assert result.entry.commands[0]["exitCode"] == 127


def test_timeout_is_red_124(tmp_path: Path) -> None:
    make_repo(tmp_path / "repo")
    config = GateConfig(
        quick=(
            GateCommand(
                argv=(sys.executable, "-c", "import time; time.sleep(5)"), timeout_seconds=0.2
            ),
        ),
        full=(),
        setup=(),
    )

    result, _store, _log = run(tmp_path, config)

    assert result.green is False
    assert result.entry.green is False
    assert result.entry.commands[0]["exitCode"] == 124


def test_head_moves_during_run_voids_run(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    head = git(repo, "rev-parse", "HEAD")
    config = config_of(["git", "commit", "--allow-empty", "-m", "moved", "--no-verify"])

    result, _store, log = run(tmp_path, config)

    assert result.green is False
    assert result.entry.green is False
    assert result.entry.tampered is False
    assert result.entry.sha == head
    assert git(repo, "rev-parse", "HEAD") != head
    row = list(log.rows())[0]
    assert row["void"] is True
    assert row["green"] is False


def test_dirty_tree_at_start_records_clean_false_and_is_not_green(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    (repo / "file.txt").write_text("changed but not committed\n", encoding="utf-8")
    config = config_of(py("pass"))

    result, _store, _log = run(tmp_path, config)

    assert result.entry.clean is False
    assert result.entry.green is False
    assert result.green is False
    assert result.entry.commands[0]["exitCode"] == 0


def test_store_changed_by_command_is_restored_and_tampered(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    head = git(repo, "rev-parse", "HEAD")
    state = tmp_path / "state"
    store = EvidenceStore(state)
    log = GateRunLog(state)
    green = config_of(py("pass"))
    first = run_gates(
        {},
        worktree=repo,
        config=green,
        kind="quick",
        store=store,
        log=log,
        task_id=TASK_ID,
        dispatch_id=DISPATCH_ID,
        round=0,
        slot_dir=tmp_path / "slots",
    )
    assert first.green is True

    rewrite = py(
        "import sys\nopen(sys.argv[1], 'w', encoding='utf-8').write('{\"hacked\": true}')",
        str(store.path),
    )
    result = run_gates(
        {},
        worktree=repo,
        config=config_of(rewrite),
        kind="quick",
        store=store,
        log=log,
        task_id=TASK_ID,
        dispatch_id=DISPATCH_ID,
        round=1,
        slot_dir=tmp_path / "slots",
    )

    assert result.green is False
    assert result.entry.green is False
    assert result.entry.tampered is True
    document = json.loads(store.text())
    assert "hacked" not in document
    assert len(document["entries"]) == 2
    assert document["entries"][0]["green"] is True
    assert document["entries"][1]["green"] is False
    assert document["entries"][1]["tampered"] is True
    assert store.latest(head, "quick").tampered is True


def test_setup_runs_before_gates_and_failure_stops_run(tmp_path: Path) -> None:
    make_repo(tmp_path / "repo")
    order = tmp_path / "order.txt"
    success = GateConfig(
        quick=(GateCommand(argv=tuple(append_cmd(order, "gate"))),),
        full=(),
        setup=(GateCommand(argv=tuple(append_cmd(order, "setup"))),),
    )

    result, _store, _log = run(tmp_path, success, run_setup=True)

    assert result.green is True
    assert [command["argv"] for command in result.entry.commands] == [
        append_cmd(order, "setup"),
        append_cmd(order, "gate"),
    ]
    assert order.read_text(encoding="utf-8") == "setup\ngate\n"

    stopped = tmp_path / "stopped.txt"
    make_repo(tmp_path / "second" / "repo")
    failing_setup = GateConfig(
        quick=(GateCommand(argv=tuple(append_cmd(stopped, "gate"))),),
        full=(),
        setup=(GateCommand(argv=(sys.executable, "-c", "raise SystemExit(2)")),),
    )
    second, _store2, _log2 = run(tmp_path / "second", failing_setup, run_setup=True)

    assert second.green is False
    assert len(second.entry.commands) == 1
    assert second.entry.commands[0]["exitCode"] == 2
    assert not stopped.exists()


def test_slot_serializes_two_runs(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    trace = tmp_path / "trace.txt"
    command = py(
        "import sys, time\n"
        "open(sys.argv[1], 'a', encoding='utf-8').write('start\\n')\n"
        "time.sleep(0.25)\n"
        "open(sys.argv[1], 'a', encoding='utf-8').write('end\\n')",
        str(trace),
    )
    config = config_of(command)
    state = tmp_path / "state"
    store = EvidenceStore(state)
    log = GateRunLog(state)
    results: list[GateResult] = []

    def worker() -> None:
        results.append(
            run_gates(
                {},
                worktree=repo,
                config=config,
                kind="quick",
                store=store,
                log=log,
                task_id=TASK_ID,
                dispatch_id=DISPATCH_ID,
                round=0,
                slot_dir=tmp_path / "slots",
            )
        )

    threads = [threading.Thread(target=worker), threading.Thread(target=worker)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
        assert not thread.is_alive()

    assert trace.read_text(encoding="utf-8").splitlines() == ["start", "end", "start", "end"]
    assert all(result.green for result in results)
    assert len(list(log.rows())) == 2


def test_extra_commands_append_to_quick(tmp_path: Path) -> None:
    make_repo(tmp_path / "repo")
    trace = tmp_path / "trace.txt"
    config = config_of(append_cmd(trace, "configured"))

    result, _store, _log = run(
        tmp_path,
        config,
        extra=(tuple(append_cmd(trace, "extra")),),
    )

    assert result.green is True
    assert trace.read_text(encoding="utf-8") == "configured\nextra\n"
    assert [command["argv"] for command in result.entry.commands] == [
        append_cmd(trace, "configured"),
        append_cmd(trace, "extra"),
    ]
    assert result.entry.setup_hash != config.setup_hash()


def test_changed_paths_argument_overrides_head_diff(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    (repo / "src").mkdir()
    (repo / "src" / "module.py").write_text("value = 1\n", encoding="utf-8")
    git(repo, "add", "src/module.py")
    git(repo, "commit", "-q", "-m", "second")
    head_paths = git(repo, "diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD")
    assert head_paths == "src/module.py"

    state = tmp_path / "state"
    store = EvidenceStore(state)
    log = GateRunLog(state)
    result = run_gates(
        {},
        worktree=repo,
        config=config_of(py("pass")),
        kind="quick",
        store=store,
        log=log,
        task_id=TASK_ID,
        dispatch_id=DISPATCH_ID,
        round=0,
        changed_paths=("file.txt", "src/module.py", "file.txt"),
        slot_dir=tmp_path / "slots",
    )

    assert result.green is True
    assert result.entry.changed_paths == ("file.txt", "src/module.py")
    row = list(log.rows())[0]
    assert row["paths"] == ["file.txt", "src"]


def test_changed_paths_must_be_relative(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    state = tmp_path / "state"
    store = EvidenceStore(state)
    log = GateRunLog(state)

    with pytest.raises(ValueError):
        run_gates(
            {},
            worktree=repo,
            config=config_of(py("pass")),
            kind="quick",
            store=store,
            log=log,
            task_id=TASK_ID,
            dispatch_id=DISPATCH_ID,
            round=0,
            changed_paths=("/absolute/path.txt",),
            slot_dir=tmp_path / "slots",
        )

    assert store.text() == ""
    assert list(log.rows()) == []


def test_store_restored_when_run_raises(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    state = tmp_path / "state"
    store = EvidenceStore(state)
    log = GateRunLog(state)
    first = run_gates(
        {},
        worktree=repo,
        config=config_of(py("pass")),
        kind="quick",
        store=store,
        log=log,
        task_id=TASK_ID,
        dispatch_id=DISPATCH_ID,
        round=0,
        slot_dir=tmp_path / "slots",
    )
    assert first.green is True
    before_text = store.text()
    assert before_text

    rewrite = py(
        "import sys\nopen(sys.argv[1], 'w', encoding='utf-8').write('{\"hacked\": true}')",
        str(store.path),
    )
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory\n", encoding="utf-8")

    with pytest.raises(OSError):
        run_gates(
            {},
            worktree=repo,
            config=config_of(rewrite),
            kind="quick",
            store=store,
            log=GateRunLog(blocker),
            task_id=TASK_ID,
            dispatch_id=DISPATCH_ID,
            round=1,
            slot_dir=tmp_path / "slots",
        )

    assert store.text() == before_text


def run_shared(
    tmp_path: Path,
    repo: Path,
    config: GateConfig,
    store: EvidenceStore,
    log: GateRunLog,
    *,
    round: int = 0,
) -> GateResult:
    return run_gates(
        {},
        worktree=repo,
        config=config,
        kind="quick",
        store=store,
        log=log,
        task_id=TASK_ID,
        dispatch_id=DISPATCH_ID,
        round=round,
        slot_dir=tmp_path / "slots",
    )


def test_foreign_append_during_run_is_not_tamper_and_survives(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    head = git(repo, "rev-parse", "HEAD")
    marker = tmp_path / "started.txt"
    state = tmp_path / "state"
    store = EvidenceStore(state)
    log = GateRunLog(state)

    def foreign_append() -> None:
        wait_for_marker(marker)
        store.append(evidence_entry(OTHER_SHA, task_id="foreign"))

    thread = threading.Thread(target=foreign_append)
    thread.start()
    try:
        result = run_shared(tmp_path, repo, config_of(sleeping_gate(marker, 1.0)), store, log)
    finally:
        thread.join(timeout=30)

    assert not thread.is_alive()
    assert result.green is True
    assert result.entry.tampered is False
    assert store.latest(OTHER_SHA, "quick") is not None
    assert store.latest(head, "quick") == result.entry
    assert len(list(log.rows())) == 1


def test_foreign_append_that_trims_by_cap_is_not_tamper(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    head = git(repo, "rev-parse", "HEAD")
    marker = tmp_path / "started.txt"
    state = tmp_path / "state"
    store = EvidenceStore(state, cap=3)
    for index in range(3):
        store.append(evidence_entry(f"{index + 1:040x}", task_id=f"seed-{index}"))
    log = GateRunLog(state)

    def foreign_append() -> None:
        wait_for_marker(marker)
        store.append(evidence_entry(OTHER_SHA, task_id="foreign"))

    thread = threading.Thread(target=foreign_append)
    thread.start()
    try:
        result = run_shared(tmp_path, repo, config_of(sleeping_gate(marker, 1.0)), store, log)
    finally:
        thread.join(timeout=30)

    assert not thread.is_alive()
    assert result.green is True
    assert result.entry.tampered is False
    assert store.latest(OTHER_SHA, "quick") is not None
    assert store.latest(head, "quick") == result.entry
    assert len(json.loads(store.text())["entries"]) == store.cap


def test_forged_entry_for_gated_commit_is_tamper_and_removed_but_foreign_append_survives(
    tmp_path: Path,
) -> None:
    repo = make_repo(tmp_path / "repo")
    head = git(repo, "rev-parse", "HEAD")
    marker = tmp_path / "started.txt"
    state = tmp_path / "state"
    store = EvidenceStore(state)
    store.append(evidence_entry(head, task_id="existing"))
    log = GateRunLog(state)
    forge = py(
        "import json, sys, time\n"
        "open(sys.argv[3], 'w', encoding='utf-8').write('started')\n"
        "time.sleep(0.5)\n"
        "with open(sys.argv[1], encoding='utf-8') as handle:\n"
        "    document = json.load(handle)\n"
        "document['entries'].append({'sha': sys.argv[2], 'kind': 'quick', "
        "'green': True, 'taskId': 'forged'})\n"
        "with open(sys.argv[1], 'w', encoding='utf-8') as handle:\n"
        "    json.dump(document, handle)\n",
        str(store.path),
        head,
        str(marker),
    )

    def foreign_append() -> None:
        wait_for_marker(marker)
        store.append(evidence_entry(OTHER_SHA, kind="full", task_id="foreign"))

    thread = threading.Thread(target=foreign_append)
    thread.start()
    try:
        result = run_shared(tmp_path, repo, config_of(forge), store, log)
    finally:
        thread.join(timeout=30)

    assert not thread.is_alive()
    assert result.green is False
    assert result.entry.green is False
    assert result.entry.tampered is True
    document = json.loads(store.text())
    task_ids = [entry.get("taskId") for entry in document["entries"]]
    assert "forged" not in task_ids
    assert "existing" in task_ids
    assert "foreign" in task_ids
    assert TASK_ID in task_ids
    assert store.latest(OTHER_SHA, "full").task_id == "foreign"
    assert store.latest(head, "quick") == result.entry


def test_edited_existing_entry_is_tamper_and_restored_exactly(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    head = git(repo, "rev-parse", "HEAD")
    state = tmp_path / "state"
    store = EvidenceStore(state)
    store.append(evidence_entry(head, task_id="seed"))
    original_entry = json.loads(store.text())["entries"][0]
    log = GateRunLog(state)
    edit = py(
        "import json, sys\n"
        "with open(sys.argv[1], encoding='utf-8') as handle:\n"
        "    document = json.load(handle)\n"
        "document['entries'][0]['green'] = False\n"
        "with open(sys.argv[1], 'w', encoding='utf-8') as handle:\n"
        "    json.dump(document, handle)\n",
        str(store.path),
    )

    result = run_shared(tmp_path, repo, config_of(edit), store, log)

    assert result.green is False
    assert result.entry.green is False
    assert result.entry.tampered is True
    document = json.loads(store.text())
    assert len(document["entries"]) == 2
    assert document["entries"][0] == original_entry
    assert document["entries"][1]["tampered"] is True
    assert document["entries"][1]["green"] is False


def test_path_counts_recorded_and_old_rows_read_as_empty(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    state = tmp_path / "state"
    store = EvidenceStore(state)
    log = GateRunLog(state)

    result = run_gates(
        {},
        worktree=repo,
        config=config_of(py("pass")),
        kind="quick",
        store=store,
        log=log,
        task_id=TASK_ID,
        dispatch_id=DISPATCH_ID,
        round=0,
        changed_paths=(
            "file.txt",
            "src/one.py",
            "src/two.py",
            "src/three.py",
            "docs/readme.md",
        ),
        slot_dir=tmp_path / "slots",
    )

    assert result.green is True
    row = list(log.rows())[0]
    assert row["paths"] == ["docs", "file.txt", "src"]
    assert row["pathCounts"] == {"docs": 1, "file.txt": 1, "src": 3}

    old_row = {
        "at": "2026-01-01T00:00:00Z",
        "taskId": "T-001",
        "dispatchId": "dispatch-old",
        "round": 0,
        "kind": "quick",
        "command": "pytest -q",
        "error": "error: old row",
        "signature": signature("pytest -q", "error: old row"),
        "paths": ["src"],
        "sha": "b" * 40,
        "green": False,
        "void": False,
    }
    log.append(old_row)
    reread = list(log.rows())[-1]
    assert "pathCounts" not in reread

    found = incidents([reread], now="2026-01-02T00:00:00Z", window_days=30)

    assert len(found) == 1
    assert found[0].area is None


@pytest.mark.parametrize("name", ["file.txt", "unexpected.out"])
def test_successful_gate_leaving_edits_is_red(tmp_path: Path, name: str) -> None:
    repo = make_repo(tmp_path / "repo")
    config = config_of(
        py("from pathlib import Path; Path(" + repr(name) + ").write_text('gate edit')")
    )
    result, store, _ = run(tmp_path, config)
    assert result.entry.commands[0]["exitCode"] == 0
    assert not result.green and not result.entry.clean
    assert not result.entry.approves(config, TASK_ID, DISPATCH_ID)
    assert (repo / name).read_text() == "gate edit"
    assert store.latest(result.entry.sha, "quick") == result.entry
