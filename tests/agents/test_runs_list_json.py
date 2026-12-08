"""``runs list --json`` (audit item C22).

The tab-separated listing is a stable contract; ``--json`` adds the fields the
run already recorded without changing that contract. The CLI reads its state
from ``os.environ``, so every test drives the real ``pitwall`` command in a
subprocess with an isolated state root.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

from pitwall.agents.run_store import state_root
from pitwall.agents.workspace import prepare_isolated_worktree, worktree_path
from tests.agents.shim_test_support import PITWALL

ISOLATED_ID = "11111111-1111-4111-8111-111111111111"
SHARED_ID = "22222222-2222-4222-8222-222222222222"
CORRUPT_ID = "33333333-3333-4333-8333-333333333333"
MERGED_ID = "44444444-4444-4444-8444-444444444444"
UNMERGED_ID = "55555555-5555-4555-8555-555555555555"


def make_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
    (repo / "seed.txt").write_text("seed\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "seed.txt"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "seed"], check=True)
    return repo


def make_env(tmp_path: Path) -> dict[str, str]:
    return {
        "PITWALL_AGENTS_STATE_HOME": str(tmp_path / "state"),
        "HOME": str(tmp_path / "home"),
        "PYTHONPYCACHEPREFIX": str(tmp_path / "pycache"),
        "PATH": os.environ.get("PATH", ""),
    }


def run_cli(repo: Path, env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(PITWALL), "agents", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        env=env,
        check=False,
        timeout=120,
    )


def write_run(
    env: dict[str, str],
    run_id: str,
    document: object,
    *,
    age: float = 0.0,
) -> Path:
    """Write a run directory with a controlled mtime so list order is fixed."""

    path = state_root(env) / "runs" / run_id
    path.mkdir(parents=True, exist_ok=True)
    (path / "run.json").write_text(
        document if isinstance(document, str) else json.dumps(document), encoding="utf-8"
    )
    stamp = time.time() - age
    os.utime(path, (stamp, stamp))
    return path


def test_empty_store_prints_an_empty_array(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    result = run_cli(repo, make_env(tmp_path), "runs", "list", "--json")

    assert result.returncode == 0, result.stderr
    assert result.stdout == "[]\n"


def test_json_describes_a_worktree_run_and_a_shared_run(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    env = make_env(tmp_path)
    worktree = prepare_isolated_worktree(env, ISOLATED_ID, repo)
    write_run(
        env,
        ISOLATED_ID,
        {
            "provider": "opencode",
            "model": "test/model-1",
            "state": "succeeded",
            "status": "succeeded",
        },
        age=10,
    )
    write_run(
        env,
        SHARED_ID,
        {
            "provider": "codex",
            "model": "gpt-5",
            "state": "succeeded",
            "status": "succeeded",
        },
        age=100,
    )

    result = run_cli(repo, env, "runs", "list", "--json")

    assert result.returncode == 0, result.stderr
    rows = json.loads(result.stdout)
    assert [row["id"] for row in rows] == [ISOLATED_ID, SHARED_ID]
    for row in rows:
        assert set(row) == {
            "id",
            "provider",
            "model",
            "status",
            "state",
            "workspace",
            "branch",
            "merged",
            "corrupt",
        }
    assert rows[0] == {
        "id": ISOLATED_ID,
        "provider": "opencode",
        "model": "test/model-1",
        "status": "succeeded",
        "state": "succeeded",
        "workspace": worktree.path,
        "branch": f"pitwall-agents/{ISOLATED_ID}",
        "merged": False,
        "corrupt": False,
    }
    assert rows[1] == {
        "id": SHARED_ID,
        "provider": "codex",
        "model": "gpt-5",
        "status": "succeeded",
        "state": "succeeded",
        "workspace": None,
        "branch": None,
        "merged": False,
        "corrupt": False,
    }
    assert Path(rows[0]["workspace"]) == worktree_path(env, ISOLATED_ID)


def test_corrupt_run_record_is_reported_without_guessing(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    env = make_env(tmp_path)
    write_run(env, CORRUPT_ID, "{not json")

    result = run_cli(repo, env, "runs", "list", "--json")

    assert result.returncode == 0, result.stderr
    [row] = json.loads(result.stdout)
    assert row["id"] == CORRUPT_ID
    assert row["corrupt"] is True
    assert row["provider"] is None
    assert row["model"] is None
    assert row["status"] is None
    assert row["workspace"] is None
    assert row["branch"] is None
    assert row["merged"] is False


def test_default_text_output_is_unchanged(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    env = make_env(tmp_path)
    prepare_isolated_worktree(env, ISOLATED_ID, repo)
    write_run(
        env,
        ISOLATED_ID,
        {"provider": "opencode", "model": "test/model-1", "state": "running"},
        age=10,
    )
    write_run(
        env,
        SHARED_ID,
        {"provider": "codex", "model": "gpt-5", "state": "succeeded"},
        age=100,
    )
    write_run(env, CORRUPT_ID, "{not json", age=1000)

    result = run_cli(repo, env, "runs", "list")

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [
        f"{ISOLATED_ID}\topencode\ttest/model-1\trunning",
        f"{SHARED_ID}\tcodex\tgpt-5\tsucceeded",
        f"{CORRUPT_ID}\t-\t-\tcorrupt",
    ]


def git(repo: Path, *args: str) -> str:
    result = subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True)
    return result.stdout.strip()


def commit_in_worktree(worktree: Path, name: str, text: str, message: str) -> str:
    (worktree / name).write_text(text, encoding="utf-8")
    git(worktree, "add", name)
    git(worktree, "commit", "-q", "-m", message)
    return git(worktree, "rev-parse", "HEAD")


def record_delivery(env: dict[str, str], run_id: str, final_sha: str, *, age: float = 0.0) -> Path:
    """Write a run directory whose changeset records *final_sha* as delivered."""

    path = write_run(
        env,
        run_id,
        {"provider": "opencode", "model": "test/model-1", "state": "succeeded"},
        age=age,
    )
    (path / "changeset.json").write_text(
        json.dumps({"schemaVersion": 1, "dispatchId": run_id, "finalSha": final_sha}),
        encoding="utf-8",
    )
    return path


def test_merged_delivery_is_reported_per_run(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    env = make_env(tmp_path)

    merged_worktree = Path(prepare_isolated_worktree(env, MERGED_ID, repo).path)
    merged_sha = commit_in_worktree(merged_worktree, "merged.txt", "merged\n", "merged work")
    record_delivery(env, MERGED_ID, merged_sha, age=10)
    git(repo, "merge", "-q", "--ff-only", merged_sha)

    open_worktree = Path(prepare_isolated_worktree(env, UNMERGED_ID, repo).path)
    open_sha = commit_in_worktree(open_worktree, "open.txt", "open\n", "open work")
    record_delivery(env, UNMERGED_ID, open_sha, age=100)

    result = run_cli(repo, env, "runs", "list", "--json")

    assert result.returncode == 0, result.stderr
    rows = {row["id"]: row for row in json.loads(result.stdout)}
    assert rows[MERGED_ID]["merged"] is True
    assert rows[UNMERGED_ID]["merged"] is False


def test_json_output_is_exactly_one_document(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    env = make_env(tmp_path)
    write_run(env, SHARED_ID, {"provider": "codex", "model": "gpt-5", "state": "succeeded"})

    result = run_cli(repo, env, "runs", "list", "--json")

    assert result.returncode == 0, result.stderr
    document, end = json.JSONDecoder().raw_decode(result.stdout)
    assert isinstance(document, list) and len(document) == 1
    assert result.stdout[end:].strip() == ""
