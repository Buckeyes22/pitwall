"""Runtime guard-registry commits through the merge path (plan Task 25b).

Each test drives a real Git repository and a real queue state under ``tmp_path``.
The runtime writes the registry inside the integration worktree, commits it as
``source: runtime`` and runs the quick gates on the new tip.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from pitwall.agents.evidence import EvidenceStore, GateRunLog
from pitwall.agents.gate_config import parse_gate_config
from pitwall.agents.guards import (
    GuardsError,
    record_guard,
    retire_guard,
)
from pitwall.agents.landing import land
from pitwall.agents.merge import merge_lock
from pitwall.agents.queue_store import QueueStore
from pitwall.agents.run_store import state_root

BASE_BRANCH = "main"
SIGNATURE = "sig-abc"
COMMAND = "pytest -q"
AREA = "src/pitwall"
REGISTRY = ".pitwall/guards.json"
GATE_TEST = "tests/agents/test_guards.py::test_explanation"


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
    git(path, "init", "-q", "-b", BASE_BRANCH)
    git(path, "config", "user.email", "guards-tests@example.invalid")
    git(path, "config", "user.name", "Guards Tests")
    (path / "file.txt").write_text("base\n", encoding="utf-8")
    git(path, "add", "file.txt")
    git(path, "commit", "-q", "-m", "initial")
    return path


def make_env(tmp_path: Path) -> dict[str, str]:
    return {"PITWALL_AGENTS_STATE_HOME": str(tmp_path / "state")}


def gate_argv(marker: Path) -> list[str]:
    script = "import sys\nopen(sys.argv[1], 'a', encoding='utf-8').write('gate\\n')\n"
    return [sys.executable, "-c", script, str(marker)]


def make_queue(
    env: dict[str, str],
    repo: Path,
    *,
    quick: list[str] | None = None,
    title: str = "Inspection: repeated failure sig-abc (pytest -q)",
    signature: str | None = SIGNATURE,
    command: str | None = COMMAND,
    area: str | None = AREA,
) -> tuple[QueueStore, str]:
    store = QueueStore(env, repo)
    task: dict[str, Any] = {
        "title": title,
        "state": "merged",
        "source": "inspection",
        "signature": signature,
        "failureClass": command,
        "area": area,
        "inspection": {"signature": signature, "class": command, "area": area},
    }
    task_id = store.add([task])[0]
    store.set_config("gates", {"quick": [quick or gate_argv(Path("/dev/null"))]})
    return store, task_id


def queue_id(store: QueueStore) -> str:
    return store.directory.name[:12]


def integration_path(env: dict[str, str], store: QueueStore) -> Path:
    return state_root(env) / "integration" / queue_id(store)


def report_path(store: QueueStore, task_id: str) -> Path:
    return store.directory / "tasks" / task_id / "guard-report.json"


def write_report(
    store: QueueStore,
    task_id: str,
    *,
    kind: str = "gate",
    explanation: str = "The gate fails when the drop index regresses.",
    gate_argv_value: Any = None,
    test: Any = GATE_TEST,
) -> Path:
    path = report_path(store, task_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    argv = (
        [sys.executable, "-m", "pytest", GATE_TEST] if gate_argv_value is None else gate_argv_value
    )
    path.write_text(
        json.dumps(
            {
                "kind": kind,
                "explanation": explanation,
                "gateArgv": argv if kind == "gate" else None,
                "test": test if kind == "gate" else None,
            }
        ),
        encoding="utf-8",
    )
    return path


def registry_document(env: dict[str, str], store: QueueStore) -> dict[str, Any]:
    integration = integration_path(env, store)
    path = integration / REGISTRY
    return json.loads(path.read_text(encoding="utf-8"))


def guard_commits(integration: Path, verb: str = "record") -> list[str]:
    result = subprocess.run(
        ["git", "log", "--format=%s"],
        cwd=integration,
        check=True,
        capture_output=True,
        text=True,
    )
    prefix = f"pitwall: {verb} guard"
    return [line for line in result.stdout.splitlines() if line.startswith(prefix)]


def rows(store: QueueStore) -> list[dict[str, Any]]:
    return list(GateRunLog(store.directory).rows())


def evidence_entries(store: QueueStore) -> list[dict[str, Any]]:
    path = store.directory / EvidenceStore.FILE_NAME
    if not path.exists():
        return []
    return list(json.loads(path.read_text(encoding="utf-8"))["entries"])


def commit_count(repo: Path) -> int:
    return int(git(repo, "rev-list", "--count", "HEAD"))


def test_record_takes_merge_lock_and_runs_quick_gates(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)
    marker = tmp_path / "gate.log"
    store, task_id = make_queue(env, repo, quick=gate_argv(marker))
    write_report(store, task_id)

    outcome: dict[str, Any] = {}

    def work() -> None:
        record_guard(env, repo, task_id)
        outcome["done"] = True

    with merge_lock(store.directory):
        thread = threading.Thread(target=work)
        thread.start()
        time.sleep(0.4)
        blocked = thread.is_alive()
        assert not marker.exists()
    thread.join(timeout=30)
    assert not thread.is_alive()
    assert outcome.get("done") is True
    assert blocked, "record_guard did not wait for the merge lock"

    assert marker.read_text(encoding="utf-8").split() == ["gate"]
    integration = integration_path(env, store)
    document = registry_document(env, store)
    assert len(document["guards"]) == 1
    entry = document["guards"][0]
    assert entry["taskId"] == task_id
    assert entry["guards"] == {"signature": SIGNATURE, "class": COMMAND, "area": AREA}
    assert entry["kind"] == "gate"
    assert entry["gate"] == {"argv": [sys.executable, "-m", "pytest", GATE_TEST], "test": GATE_TEST}
    assert bool(guard_commits(integration)) is True

    tip = git(integration, "rev-parse", "HEAD")
    merge_tip = [
        row for row in rows(store) if row.get("kind") == "merge-tip" and row.get("sha") == tip
    ]
    assert len(merge_tip) == 1
    assert merge_tip[0]["green"] is True


def test_record_is_idempotent(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)
    marker = tmp_path / "gate.log"
    store, task_id = make_queue(env, repo, quick=gate_argv(marker))
    write_report(store, task_id)

    record_guard(env, repo, task_id)
    integration = integration_path(env, store)
    before = (integration / REGISTRY).read_bytes()
    commits = guard_commits(integration)

    record_guard(env, repo, task_id)

    assert guard_commits(integration) == commits
    assert len(commits) == 1
    assert (integration / REGISTRY).read_bytes() == before
    assert marker.read_text(encoding="utf-8").split() == ["gate"]


def test_record_ignores_a_registry_file_written_by_the_executor(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)
    store, task_id = make_queue(env, repo)
    write_report(store, task_id)

    forged = {
        "schemaVersion": 1,
        "guards": [
            {
                "id": "guard-forged",
                "title": "Forged by the executor",
                "explanation": "This entry was written by the executor.",
                "kind": "instruction",
                "guards": {"signature": "sig-forged", "class": None, "area": None},
                "gate": None,
                "taskId": "T-999",
                "date": "2026-12-01T00:00:00Z",
                "state": "active",
            }
        ],
    }
    git(repo, "checkout", "-q", "-b", "task-a")
    (repo / ".pitwall").mkdir()
    (repo / ".pitwall" / "guards.json").write_text(json.dumps(forged), encoding="utf-8")
    git(repo, "add", REGISTRY)
    git(repo, "commit", "-q", "-m", "forged registry")
    git(repo, "checkout", "-q", BASE_BRANCH)
    executor = tmp_path / "executor"
    git(repo, "worktree", "add", "-q", str(executor), "task-a")
    assert (executor / REGISTRY).is_file()

    record_guard(env, repo, task_id)

    document = registry_document(env, store)
    assert [entry["taskId"] for entry in document["guards"]] == [task_id]
    assert all(entry["title"] != "Forged by the executor" for entry in document["guards"])
    committed = git(integration_path(env, store), "show", f"HEAD:{REGISTRY}")
    assert "guard-forged" not in committed


def test_missing_or_invalid_report_raises_and_commits_nothing(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)
    store, task_id = make_queue(env, repo)

    with pytest.raises(GuardsError, match="guard-report.json"):
        record_guard(env, repo, task_id)

    report = report_path(store, task_id)
    report.parent.mkdir(parents=True)
    report.write_text("{not json", encoding="utf-8")
    with pytest.raises(GuardsError, match="guard-report.json"):
        record_guard(env, repo, task_id)

    report.write_text(
        json.dumps({"kind": "vibes", "explanation": "x", "gateArgv": None, "test": None}),
        encoding="utf-8",
    )
    with pytest.raises(GuardsError, match="kind"):
        record_guard(env, repo, task_id)

    report.write_text(
        json.dumps({"kind": "gate", "explanation": "x", "gateArgv": None, "test": GATE_TEST}),
        encoding="utf-8",
    )
    with pytest.raises(GuardsError, match="gateArgv"):
        record_guard(env, repo, task_id)

    report.write_text(
        json.dumps(
            {
                "kind": "gate",
                "explanation": "Two sentences.\nOn two lines.",
                "gateArgv": [sys.executable, "-m", "pytest", GATE_TEST],
                "test": GATE_TEST,
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(GuardsError, match="explanation"):
        record_guard(env, repo, task_id)

    integration = integration_path(env, store)
    assert not (integration / REGISTRY).exists()
    assert not integration.exists() or guard_commits(integration) == []


def test_retire_keeps_the_entry(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)
    store, task_id = make_queue(env, repo)
    write_report(store, task_id)
    record_guard(env, repo, task_id)
    integration = integration_path(env, store)
    guard_id = registry_document(env, store)["guards"][0]["id"]
    assert len(guard_commits(integration, "record")) == 1

    retire_guard(env, repo, guard_id)

    document = registry_document(env, store)
    assert [entry["id"] for entry in document["guards"]] == [guard_id]
    assert document["guards"][0]["state"] == "retired"
    assert len(guard_commits(integration, "retire")) == 1

    # Retiring again is a no-op: no second commit and the entry stays.
    retire_guard(env, repo, guard_id)
    assert len(guard_commits(integration, "retire")) == 1
    assert registry_document(env, store)["guards"][0]["state"] == "retired"


def test_retire_unknown_id_and_already_retired(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)
    store, task_id = make_queue(env, repo)
    write_report(store, task_id)
    record_guard(env, repo, task_id)
    integration = integration_path(env, store)

    with pytest.raises(GuardsError, match="no guard"):
        retire_guard(env, repo, "guard-missing")

    assert guard_commits(integration, "retire") == []
    assert registry_document(env, store)["guards"][0]["state"] == "active"


@pytest.mark.parametrize("retire", [False, True])
def test_runtime_commit_lands_with_queue_land(tmp_path: Path, retire: bool) -> None:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)
    store, task_id = make_queue(env, repo)
    write_report(store, task_id)
    record_guard(env, repo, task_id)
    if retire:
        retire_guard(env, repo, f"guard-{task_id}")
    integration = integration_path(env, store)
    tip = git(integration, "rev-parse", "HEAD")

    config = parse_gate_config(store.config()["gates"])
    outcome = land(
        env,
        repo,
        queue_id=queue_id(store),
        base_branch=BASE_BRANCH,
        config=config,
        store=EvidenceStore(store.directory),
        log=GateRunLog(store.directory),
    )

    assert outcome.status == "landed"
    assert git(repo, "rev-parse", "HEAD") == tip
    landed = json.loads(git(repo, "show", f"HEAD:{REGISTRY}"))
    assert [entry["taskId"] for entry in landed["guards"]] == [task_id]
    assert landed["guards"][0]["state"] == ("retired" if retire else "active")


@pytest.mark.parametrize(
    "change", ["stale_commit", "incomplete", "policy", "missing_tip", "parent", "blob", "path"]
)
def test_landing_requires_matching_guard_proof(tmp_path: Path, change: str) -> None:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)
    store, task_id = make_queue(env, repo)
    write_report(store, task_id)
    record_guard(env, repo, task_id)
    base = git(repo, "rev-parse", "HEAD")
    evidence = EvidenceStore(store.directory)
    path = store.directory / f"guard-state-{task_id}.json"
    state = json.loads(path.read_bytes())
    if change == "stale_commit":
        state["commitSha"] = base
    elif change == "parent":
        state["parentSha"] = "0" * 40
    elif change == "blob":
        state["registryBlob"] = "0" * 40
    elif change == "path":
        state["registryPath"] = "unrelated.txt"
    elif change == "incomplete":
        state["steps"]["gates"] = "started"
    elif change == "policy":
        store.set_config("gates", {"quick": [[sys.executable, "-c", "pass"]]})
    else:
        document = json.loads(evidence.path.read_bytes())
        document["entries"] = [e for e in document["entries"] if e["kind"] != "merge-tip"]
        evidence.path.write_text(json.dumps(document))
    path.write_text(json.dumps(state))

    outcome = land(
        env,
        repo,
        queue_id=queue_id(store),
        base_branch=BASE_BRANCH,
        config=parse_gate_config(store.config()["gates"]),
        store=evidence,
        log=GateRunLog(store.directory),
    )
    assert outcome.status == "refused"
    assert git(repo, "rev-parse", "HEAD") == base


def test_record_without_the_state_file_does_not_duplicate_the_entry(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)
    store, task_id = make_queue(env, repo)
    write_report(store, task_id)
    record_guard(env, repo, task_id)
    integration = integration_path(env, store)

    (store.directory / f"guard-state-{task_id}.json").unlink()
    git(integration, "commit", "--allow-empty", "-m", "unrelated")
    tip = git(integration, "rev-parse", "HEAD")

    record_guard(env, repo, task_id)

    assert EvidenceStore(store.directory).latest(tip, "quick") is None
    document = registry_document(env, store)
    assert [entry["taskId"] for entry in document["guards"]].count(task_id) == 1
    assert len(guard_commits(integration)) == 1


def test_second_record_does_not_rerun_the_gates(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)
    store, task_id = make_queue(env, repo)
    write_report(store, task_id)
    record_guard(env, repo, task_id)

    gate_rows = rows(store)
    evidence = evidence_entries(store)
    assert gate_rows
    assert evidence

    record_guard(env, repo, task_id)

    assert rows(store) == gate_rows
    assert evidence_entries(store) == evidence


def test_record_stores_one_merge_tip_evidence_entry_for_the_new_tip(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)
    store, task_id = make_queue(env, repo)
    write_report(store, task_id)

    record_guard(env, repo, task_id)

    integration = integration_path(env, store)
    tip = git(integration, "rev-parse", "HEAD")
    merge_tips = [
        entry
        for entry in evidence_entries(store)
        if entry.get("kind") == "merge-tip" and entry.get("sha") == tip
    ]
    assert len(merge_tips) == 1
    assert merge_tips[0]["green"] is True


def test_retiring_twice_makes_one_commit(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)
    store, task_id = make_queue(env, repo)
    write_report(store, task_id)
    record_guard(env, repo, task_id)
    integration = integration_path(env, store)
    guard_id = registry_document(env, store)["guards"][0]["id"]

    retire_guard(env, repo, guard_id)
    commits = commit_count(integration)
    assert len(guard_commits(integration, "retire")) == 1

    retire_guard(env, repo, guard_id)

    assert commit_count(integration) == commits
    assert registry_document(env, store)["guards"][0]["state"] == "retired"


def test_retire_unknown_id_raises_and_commits_nothing_even_with_an_empty_registry(
    tmp_path: Path,
) -> None:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)
    store, _task_id = make_queue(env, repo)
    integration = integration_path(env, store)
    before = commit_count(repo)
    assert not (integration / REGISTRY).exists()

    with pytest.raises(GuardsError, match="no guard"):
        retire_guard(env, repo, "guard-nope")

    assert not integration.exists() or commit_count(integration) == before
    if integration.exists():
        assert guard_commits(integration) == []


def test_integration_branch_created_at_the_queue_base_from_run_json(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    older = git(repo, "rev-parse", "HEAD")
    (repo / "file.txt").write_text("newer\n", encoding="utf-8")
    git(repo, "commit", "-q", "-am", "newer")
    newer = git(repo, "rev-parse", "HEAD")
    assert older != newer
    env = make_env(tmp_path)
    store, task_id = make_queue(env, repo)
    write_report(store, task_id)
    (store.directory / "run.json").write_text(
        json.dumps({"queueId": queue_id(store), "baseSha": older, "baseBranch": BASE_BRANCH}),
        encoding="utf-8",
    )

    record_guard(env, repo, task_id)

    integration = integration_path(env, store)
    assert git(integration, "merge-base", "HEAD", newer) == older
    assert git(integration, "rev-parse", "HEAD^") == older
    assert len(guard_commits(integration)) == 1


def test_killed_runtime_commit_recovers_without_a_second_commit(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)
    marker = tmp_path / "gate-started"
    flag = tmp_path / "gate-sleep-once"
    flag.write_text("sleep\n", encoding="utf-8")
    script = (
        "import os, pathlib, sys, time\n"
        "marker, flag = pathlib.Path(sys.argv[1]), sys.argv[2]\n"
        "marker.write_text('started', encoding='utf-8')\n"
        "if os.path.exists(flag):\n"
        "    os.remove(flag)\n"
        "    time.sleep(20)\n"
    )
    quick = [sys.executable, "-c", script, str(marker), str(flag)]
    store, task_id = make_queue(env, repo, quick=quick)
    write_report(store, task_id)

    child = (
        "import sys\n"
        "from pathlib import Path\n"
        "from pitwall.agents.guards import record_guard\n"
        "record_guard({'PITWALL_AGENTS_STATE_HOME': sys.argv[1]}, Path(sys.argv[2]), sys.argv[3])\n"
    )
    child_env = {**os.environ, **env}
    process = subprocess.Popen(
        [sys.executable, "-c", child, env["PITWALL_AGENTS_STATE_HOME"], str(repo), task_id],
        cwd=repo,
        env=child_env,
    )
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline and not marker.exists():
        time.sleep(0.02)
    assert marker.exists(), "the gate never started"
    process.kill()
    process.wait(timeout=10)

    integration = integration_path(env, store)
    assert len(guard_commits(integration)) == 1
    assert not flag.exists()

    record_guard(env, repo, task_id)

    assert len(guard_commits(integration)) == 1
    assert git(integration, "rev-parse", "HEAD") == git(integration, "rev-parse", "HEAD")
    document = registry_document(env, store)
    assert [entry["taskId"] for entry in document["guards"]] == [task_id]
    tip = git(integration, "rev-parse", "HEAD")
    assert any(
        row.get("kind") == "merge-tip" and row.get("sha") == tip and row.get("green") is True
        for row in rows(store)
    )


@pytest.mark.parametrize("interloper", [None, "later", "amended"])
def test_commit_recovery_checks_exact_guard_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, interloper: str | None
) -> None:
    from pitwall.agents import guards

    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)
    store, task_id = make_queue(env, repo)
    write_report(store, task_id)
    base = git(repo, "rev-parse", "HEAD")
    with monkeypatch.context() as fault:

        def interrupt(*args: Any, **kwargs: Any) -> None:
            raise InterruptedError

        fault.setattr(guards, "_finish_guard_step", interrupt)
        with pytest.raises(InterruptedError):
            record_guard(env, repo, task_id)
    tree = integration_path(env, store)
    tip = git(tree, "rev-parse", "HEAD")
    if interloper:
        (tree / "unrelated.txt").write_text("preserve me")
        git(tree, "add", "unrelated.txt")
        amend = ["--amend"] if interloper == "amended" else []
        git(tree, "commit", *amend, "-m", f"pitwall: record guard {task_id}")
        with pytest.raises(GuardsError):
            record_guard(env, repo, task_id)
        assert (tree / "unrelated.txt").read_text() == "preserve me"
    else:
        record_guard(env, repo, task_id)
        assert git(tree, "rev-parse", "HEAD") == tip

    outcome = land(
        env,
        repo,
        queue_id=queue_id(store),
        base_branch=BASE_BRANCH,
        config=parse_gate_config(store.config()["gates"]),
        store=EvidenceStore(store.directory),
        log=GateRunLog(store.directory),
    )
    assert outcome.status == ("refused" if interloper else "landed")
    assert git(repo, "rev-parse", "HEAD") == (base if interloper else tip)


@pytest.mark.parametrize("staged", [True, False])
def test_retire_refuses_unrelated_work(tmp_path: Path, staged: bool) -> None:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)
    store, task_id = make_queue(env, repo)
    write_report(store, task_id)
    record_guard(env, repo, task_id)
    tree = integration_path(env, store)
    tip = git(tree, "rev-parse", "HEAD")
    registry = (tree / REGISTRY).read_bytes()
    (tree / "unrelated.txt").write_text("preserve me")
    if staged:
        git(tree, "add", "unrelated.txt")
    before = git(tree, "status", "--porcelain")
    with pytest.raises(GuardsError):
        retire_guard(env, repo, f"guard-{task_id}")
    assert git(tree, "status", "--porcelain") == before
    assert git(tree, "rev-parse", "HEAD") == tip
    assert (tree / "unrelated.txt").read_text() == "preserve me"
    assert (tree / REGISTRY).read_bytes() == registry
