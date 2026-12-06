"""`pitwall agents worktrees list` (audit item C06).

Every case drives the real CLI in a temp repository and state root. The
command is read-only: the last test snapshots the repository registration and
the whole state tree and compares them afterwards.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

from pitwall.agents.queue_store import QueueStore
from pitwall.agents.workspace import prepare_isolated_worktree
from tests.agents.shim_test_support import PITWALL

BASE_BRANCH = "main"
DISPATCH_ID = "11111111-1111-4111-8111-111111111111"
SECOND_ID = "22222222-2222-4222-8222-222222222222"
FOREIGN_ID = "33333333-3333-4333-8333-333333333333"

HEADER = "ID  STATE  TASK  CHANGED  MERGED  PATH"
ROW_KEYS = {
    "id",
    "kind",
    "state",
    "task",
    "branch",
    "path",
    "changed",
    "present",
    "owned",
    "merged",
}


def git(repo: Path, *args: str) -> str:
    result = subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True)
    return result.stdout.strip()


def make_repo(path: Path) -> Path:
    path.mkdir(parents=True)
    git(path, "init", "-q", "-b", BASE_BRANCH)
    git(path, "config", "user.email", "worktrees-tests@example.invalid")
    git(path, "config", "user.name", "Worktrees Tests")
    (path / "file.txt").write_text("base\n", encoding="utf-8")
    git(path, "add", "file.txt")
    git(path, "commit", "-q", "-m", "initial")
    return path


def make_env(tmp_path: Path) -> dict[str, str]:
    return {
        "HOME": str(tmp_path / "home"),
        "PITWALL_AGENTS_STATE_HOME": str(tmp_path / "state" / "agents"),
        "PYTHONPYCACHEPREFIX": str(tmp_path / "pycache"),
        "PATH": os.environ.get("PATH", ""),
        "GIT_CONFIG_NOSYSTEM": "1",
    }


def cli(repo: Path, env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(PITWALL), "agents", "worktrees", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        env=env,
        check=False,
        timeout=120,
    )


def list_json(repo: Path, env: dict[str, str]) -> list[dict[str, object]]:
    result = cli(repo, env, "list", "--json")
    assert result.returncode == 0, result.stderr
    document = json.loads(result.stdout)
    assert set(document) == {"worktrees"}
    return document["worktrees"]


def add_run_state(env: dict[str, str], dispatch_id: str, state: str = "succeeded") -> Path:
    run_dir = Path(env["PITWALL_AGENTS_STATE_HOME"]) / "runs" / dispatch_id
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "run.json").write_text(
        json.dumps({"schemaVersion": 1, "dispatchId": dispatch_id, "state": state}),
        encoding="utf-8",
    )
    return run_dir


def add_changeset(env: dict[str, str], dispatch_id: str, final_sha: str) -> None:
    run_dir = add_run_state(env, dispatch_id)
    (run_dir / "changeset.json").write_text(
        json.dumps({"schemaVersion": 1, "dispatchId": dispatch_id, "finalSha": final_sha}),
        encoding="utf-8",
    )


def make_worktree(repo: Path, env: dict[str, str], dispatch_id: str) -> Path:
    metadata = prepare_isolated_worktree(env, dispatch_id, repo)
    add_run_state(env, dispatch_id)
    return Path(metadata.path)


def commit_in_worktree(worktree: Path, name: str, text: str, message: str) -> str:
    (worktree / name).write_text(text, encoding="utf-8")
    git(worktree, "add", name)
    git(worktree, "commit", "-q", "-m", message)
    return git(worktree, "rev-parse", "HEAD")


def row_for(rows: list[dict[str, object]], dispatch_id: str) -> dict[str, object]:
    return next(row for row in rows if row["id"] == dispatch_id)


def snapshot_state(root: Path) -> list[tuple[str, str, int]]:
    entries: list[tuple[str, str, int]] = []
    if not root.exists():
        return entries
    for current, directories, files in os.walk(root):
        base = Path(current)
        for name in directories:
            path = base / name
            entries.append((str(path.relative_to(root)), "dir", path.stat().st_mtime_ns))
        for name in files:
            path = base / name
            entries.append((str(path.relative_to(root)), "file", path.stat().st_size))
    return sorted(entries)


def test_clean_owned_dispatch_worktree(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)
    worktree = make_worktree(repo, env, DISPATCH_ID)

    text = cli(repo, env, "list")
    assert text.returncode == 0, text.stderr
    lines = text.stdout.splitlines()
    assert lines[0].split() == HEADER.split()
    assert len(lines) == 2, text.stdout
    assert DISPATCH_ID in lines[1]
    assert "succeeded" in lines[1]
    assert str(worktree) in lines[1]
    assert "(missing)" not in lines[1]

    row = row_for(list_json(repo, env), DISPATCH_ID)
    assert row == {
        "id": DISPATCH_ID,
        "kind": "dispatch",
        "state": "succeeded",
        "task": None,
        "branch": f"pitwall-agents/{DISPATCH_ID}",
        "path": str(worktree),
        "changed": 0,
        "present": True,
        "owned": True,
        "merged": False,
    }


def test_dirty_worktree_counts_modified_and_untracked(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)
    worktree = make_worktree(repo, env, DISPATCH_ID)
    (worktree / "file.txt").write_text("changed\n", encoding="utf-8")
    (worktree / "new.txt").write_text("new\n", encoding="utf-8")

    row = row_for(list_json(repo, env), DISPATCH_ID)
    assert row["changed"] == 2

    text = cli(repo, env, "list")
    assert text.returncode == 0, text.stderr
    assert f"{DISPATCH_ID} [2]" in text.stdout


def test_registered_but_missing_directory(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)
    worktree = make_worktree(repo, env, DISPATCH_ID)
    shutil.rmtree(worktree)

    row = row_for(list_json(repo, env), DISPATCH_ID)
    assert row["present"] is False
    assert row["changed"] is None
    assert row["path"] == str(worktree)

    text = cli(repo, env, "list")
    assert text.returncode == 0, text.stderr
    assert "(missing)" in text.stdout
    assert str(worktree) not in text.stdout


def test_branch_without_workspace_is_foreign(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)
    foreign = tmp_path / "foreign"
    git(repo, "worktree", "add", "-q", "-b", f"pitwall-agents/{FOREIGN_ID}", str(foreign))

    row = row_for(list_json(repo, env), FOREIGN_ID)
    assert row["kind"] == "foreign"
    assert row["owned"] is False
    assert row["present"] is True
    assert row["state"] is None
    assert row["task"] is None

    text = cli(repo, env, "list")
    assert text.returncode == 0, text.stderr
    assert f"{FOREIGN_ID} (foreign)" in text.stdout


def test_ownership_requires_the_workspace_record_to_name_this_dispatch(
    tmp_path: Path,
) -> None:
    """A clean owned dispatch is owned; a record naming another owner is foreign.

    This pins both halves of the ownership rule without relying on any other
    test: forcing ``owned`` False anywhere in the report must flip the first
    row to ``foreign``, and ignoring the recorded owner must flip the second.
    """
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)
    owned_tree = make_worktree(repo, env, DISPATCH_ID)
    foreign_tree = make_worktree(repo, env, SECOND_ID)
    record = Path(env["PITWALL_AGENTS_STATE_HOME"]) / "runs" / SECOND_ID / "workspace.json"
    metadata = json.loads(record.read_text(encoding="utf-8"))
    metadata["ownerDispatchId"] = FOREIGN_ID
    record.write_text(json.dumps(metadata), encoding="utf-8")

    rows = list_json(repo, env)

    owned_row = row_for(rows, DISPATCH_ID)
    assert owned_row["owned"] is True
    assert owned_row["kind"] == "dispatch"
    assert owned_row["path"] == str(owned_tree)

    foreign_row = row_for(rows, SECOND_ID)
    assert foreign_row["owned"] is False
    assert foreign_row["kind"] == "foreign"
    assert foreign_row["path"] == str(foreign_tree)


def test_merged_delivery_sha_versus_unmerged(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)

    merged_tree = make_worktree(repo, env, DISPATCH_ID)
    merged_sha = commit_in_worktree(merged_tree, "merged.txt", "merged\n", "merged work")
    add_changeset(env, DISPATCH_ID, merged_sha)
    git(repo, "merge", "-q", "--ff-only", merged_sha)

    open_tree = make_worktree(repo, env, SECOND_ID)
    open_sha = commit_in_worktree(open_tree, "open.txt", "open\n", "open work")
    add_changeset(env, SECOND_ID, open_sha)

    rows = list_json(repo, env)
    assert row_for(rows, DISPATCH_ID)["merged"] is True
    assert row_for(rows, SECOND_ID)["merged"] is False


def test_queue_task_reference_is_reported(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)
    worktree = make_worktree(repo, env, DISPATCH_ID)
    sha = commit_in_worktree(worktree, "queued.txt", "queued\n", "queued work")

    store = QueueStore(env, repo)
    (task_id,) = store.add([{"title": "queued"}])
    store.set(task_id, attempts=[{"dispatchId": DISPATCH_ID}], deliverySha=sha)

    row = row_for(list_json(repo, env), DISPATCH_ID)
    assert row["task"] == task_id
    assert row["merged"] is False

    git(repo, "merge", "-q", "--ff-only", sha)
    row = row_for(list_json(repo, env), DISPATCH_ID)
    assert row["task"] == task_id
    assert row["merged"] is True


def test_integration_worktree_kind(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)
    integration = tmp_path / "integration"
    git(repo, "worktree", "add", "-q", "-b", "pitwall-queue/queue-1", str(integration))

    rows = list_json(repo, env)
    assert len(rows) == 1
    row = rows[0]
    assert row["id"] == "pitwall-queue/queue-1"
    assert row["kind"] == "integration"
    assert row["branch"] == "pitwall-queue/queue-1"
    assert row["owned"] is False
    assert row["state"] is None
    assert row["task"] is None


def test_empty_state_prints_no_worktrees(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)

    text = cli(repo, env, "list")
    assert text.returncode == 0, text.stderr
    assert text.stdout == "no worktrees\n"
    assert list_json(repo, env) == []


def test_outside_a_repository_exits_1_with_the_reason(tmp_path: Path) -> None:
    elsewhere = tmp_path / "not-a-repo"
    elsewhere.mkdir()
    env = make_env(tmp_path)

    result = cli(elsewhere, env, "list")

    assert result.returncode == 1
    assert result.stdout == ""
    assert "not inside a Git repository" in result.stderr


def test_json_rows_carry_every_field(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)
    make_worktree(repo, env, DISPATCH_ID)
    make_worktree(repo, env, SECOND_ID)

    result = cli(repo, env, "list", "--json")
    assert result.returncode == 0, result.stderr
    document = json.loads(result.stdout)
    assert set(document) == {"worktrees"}
    assert len(document["worktrees"]) == 2
    for row in document["worktrees"]:
        assert set(row) == ROW_KEYS


def test_command_modifies_nothing(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    env = make_env(tmp_path)
    worktree = make_worktree(repo, env, DISPATCH_ID)
    (worktree / "file.txt").write_text("dirty\n", encoding="utf-8")
    (worktree / "new.txt").write_text("new\n", encoding="utf-8")

    before_list = git(repo, "worktree", "list", "--porcelain")
    before_tree = snapshot_state(Path(env["PITWALL_AGENTS_STATE_HOME"]))

    assert cli(repo, env, "list").returncode == 0
    assert cli(repo, env, "list", "--json").returncode == 0

    assert git(repo, "worktree", "list", "--porcelain") == before_list
    assert snapshot_state(Path(env["PITWALL_AGENTS_STATE_HOME"])) == before_tree
