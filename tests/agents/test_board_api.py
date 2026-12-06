"""The board's read-only JSON endpoints (plan Task 28b, part 1)."""

from __future__ import annotations

import http.client
import json
import os
import subprocess
import sys
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from pitwall.agents import board
from pitwall.agents.board import BoardRequestError
from pitwall.agents.board_api import board_routes
from pitwall.agents.checks import build_report
from pitwall.agents.decisions import open_decisions, park
from pitwall.agents.evidence import GateRunLog
from pitwall.agents.queue_store import QueueStore
from pitwall.agents.resources import ResourceError
from pitwall.agents.run_store import utc_now
from pitwall.agents.since import render_text


@dataclass
class ApiFixture:
    root: Path
    repo: Path
    env: dict[str, str]
    served: list[str] = field(default_factory=list)

    @property
    def store(self) -> QueueStore:
        return QueueStore(self.env, self.repo)

    def routes(self) -> board.Routes:
        return board_routes(self.env, self.repo)

    def get(self, path: str) -> dict[str, Any]:
        return self.routes()[("GET", path)]({})


@pytest.fixture
def fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ApiFixture:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
    (repo / "seed.txt").write_text("seed\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "seed.txt"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "seed"], check=True)
    env = {
        "PITWALL_AGENTS_STATE_HOME": str(tmp_path / "state"),
        "HOME": str(tmp_path / "home"),
        "PATH": os.environ.get("PATH", ""),
    }
    monkeypatch.chdir(repo)
    return ApiFixture(tmp_path, repo, env)


def task(title: str, **overrides: Any) -> dict[str, Any]:
    value: dict[str, Any] = {
        "title": title,
        "brief": f"Do {title}.",
        "route": {"provider": "opencode", "model": "test/model-1"},
        "mode": "write",
    }
    value.update(overrides)
    return value


def _snapshot(root: Path) -> dict[str, tuple[bytes, int]]:
    found: dict[str, tuple[bytes, int]] = {}
    for path in sorted(root.rglob("*")):
        if path.is_file() and not path.is_symlink():
            found[str(path.relative_to(root))] = (
                path.read_bytes(),
                path.stat().st_mtime_ns,
            )
    return found


def _registry(entry_overrides: dict[str, Any] | None = None) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "id": "gate-1",
        "title": "Gate one",
        "explanation": "Catches a broken test.",
        "kind": "gate",
        "guards": {"signature": "sig-1", "class": None, "area": None},
        "gate": {"argv": ["pytest", "-q"], "test": "test_one"},
        "taskId": "T-001",
        "date": "2020-01-01T00:00:00Z",
        "state": "active",
    }
    if entry_overrides:
        entry.update(entry_overrides)
    return {"schemaVersion": 1, "guards": [entry]}


def _write_registry(fixture: ApiFixture, document: Any) -> Path:
    path = fixture.repo / ".pitwall" / "guards.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


def test_queue_endpoint_lists_tasks_with_dependencies_and_empty_without_a_queue(
    fixture: ApiFixture,
) -> None:
    assert fixture.get("/api/queue") == {"tasks": [], "queueId": None, "base": None}

    fixture.store.add([task("first"), task("second", dependsOn=["T-001"])])
    payload = fixture.get("/api/queue")

    assert [item["id"] for item in payload["tasks"]] == ["T-001", "T-002"]
    assert payload["tasks"][0]["title"] == "first"
    assert payload["tasks"][0]["state"] == "pending"
    assert payload["tasks"][0]["route"] == {"provider": "opencode", "model": "test/model-1"}
    assert payload["tasks"][1]["dependsOn"] == ["T-001"]
    assert payload["queueId"] is None
    assert payload["base"] is None


def test_decisions_endpoint_equals_open_decisions(fixture: ApiFixture) -> None:
    fixture.store.add([task("first"), task("second", options=["retry", "cancel"])])

    def hold(state: dict[str, Any]) -> None:
        park(state, "T-002", "base_red", detail="base is red")

    fixture.store.edit(hold)

    expected = [
        {
            "taskId": decision.task_id,
            "title": "second",
            "reason": decision.reason,
            "evidence": decision.evidence,
            "recommendation": decision.recommendation,
            "unblocks": decision.unblocks,
            "options": ["retry", "cancel"],
        }
        for decision in open_decisions(fixture.store.read(), now=utc_now(), env=fixture.env)
    ]
    assert fixture.get("/api/decisions") == {"decisions": expected}


def test_checks_endpoint_has_report_guards_repeated_and_did_not_hold(fixture: ApiFixture) -> None:
    fixture.store.add(
        [
            task("repeat", source="inspection", state="proposed"),
            task("ordinary"),
        ]
    )
    _write_registry(fixture, _registry())
    GateRunLog(fixture.store.directory).append(
        {
            "at": utc_now(),
            "green": False,
            "command": "pytest -q",
            "signature": "sig-1",
            "taskId": "T-001",
            "error": "test_one failed",
            "pathCounts": {"src": 1},
        }
    )

    payload = fixture.get("/api/checks")

    assert payload["report"] == build_report(fixture.env, fixture.repo)
    assert len(payload["guards"]) == 1
    guard = payload["guards"][0]
    assert guard["id"] == "gate-1"
    assert guard["kind"] == "gate"
    assert guard["state"] == "active"
    assert guard["measures"]["caughtSinceBuilt"] == 1
    assert guard["measures"]["runsSinceBuilt"] == 1
    assert payload["repeated"] == [
        {"taskId": "T-001", "title": "repeat", "state": "proposed", "source": "inspection"}
    ]
    assert [item["guardId"] for item in payload["didNotHold"]] == ["gate-1"]


def test_corrupt_registry_is_a_409_with_restore_hint_on_checks_only(fixture: ApiFixture) -> None:
    fixture.store.add([task("first")])
    path = _write_registry(fixture, {"schemaVersion": "broken"})

    with pytest.raises(BoardRequestError) as error:
        fixture.get("/api/checks")
    assert error.value.status == 409
    assert "corrupt guard registry" in error.value.message
    assert "restore" in error.value.message
    assert str(path) in error.value.message

    assert fixture.get("/api/queue")["tasks"][0]["id"] == "T-001"
    assert fixture.get("/api/decisions") == {"decisions": []}
    assert fixture.get("/api/since")["text"]


def test_since_endpoint_does_not_mark_anything_read(fixture: ApiFixture) -> None:
    fixture.store.add([task("first")])
    before = _snapshot(fixture.store.directory)
    queue_before = fixture.store.path.read_bytes()

    payload = fixture.get("/api/since")

    assert payload["report"]["window"] == "last-seen"
    assert "cost" not in payload["report"]
    assert payload["text"] == render_text(payload["report"])
    assert _snapshot(fixture.store.directory) == before
    assert fixture.store.path.read_bytes() == queue_before


def test_read_endpoints_write_nothing(fixture: ApiFixture) -> None:
    fixture.store.add([task("first")])
    _write_registry(fixture, _registry())
    before = _snapshot(fixture.root)

    for path in ("/api/queue", "/api/decisions", "/api/checks", "/api/since"):
        fixture.get(path)

    assert _snapshot(fixture.root) == before


def test_no_cost_fields_in_any_response(fixture: ApiFixture) -> None:
    fixture.store.add([task("first", cost={"total": {"costUsd": 12.5}})])

    def planted(env: Any, root: Any, **_kwargs: Any) -> dict[str, Any]:
        return {
            "window": "last-seen",
            "since": None,
            "now": utc_now(),
            "merged": [],
            "stuck": [],
            "waiting_on_you": [],
            "cost": {"tasks": {"T-001": {"costUsd": 12.5}}, "total": {"costUsd": 12.5}},
            "pushed": False,
            "latest_events": [],
        }

    responses = [fixture.get(path) for path in ("/api/queue", "/api/decisions", "/api/checks")]
    with pytest.MonkeyPatch.context() as patch:
        from pitwall.agents import board_api

        patch.setattr(board_api, "since_report", planted)
        responses.append(fixture.get("/api/since"))

    def walk(value: Any) -> None:
        if isinstance(value, dict):
            for key, item in value.items():
                lowered = key.lower()
                assert "cost" not in lowered, key
                assert "spend" not in lowered, key
                assert "price" not in lowered, key
                walk(item)
        elif isinstance(value, list):
            for item in value:
                walk(item)

    for response in responses:
        walk(response)


def test_endpoints_serve_through_a_real_board_server(fixture: ApiFixture) -> None:
    fixture.store.add([task("first")])
    served: list[str] = []

    def assets(name: str) -> bytes:
        served.append(name)
        if name not in {"index.html", "board.css", "board.js"}:
            raise ResourceError(f"no board asset {name!r}")
        return b"asset"

    server = board.create_server(fixture.routes(), port=0, assets=assets)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = server.server_address[1]
        host = f"127.0.0.1:{port}"
        for path in ("/api/queue", "/api/decisions", "/api/checks", "/api/since"):
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            try:
                connection.request("GET", path, headers={"X-Board-Key": server.key, "Host": host})
                response = connection.getresponse()
                body = response.read()
            finally:
                connection.close()
            assert response.status == 200, path
            assert json.loads(body) and isinstance(json.loads(body), dict)
        assert served == []
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_board_api_not_imported_by_shim_or_startup_paths() -> None:
    code = (
        "import sys\n"
        "import pitwall.agents.dispatch\n"
        "import pitwall.agents.queue_cli\n"
        "import pitwall.agents.cli\n"
        "print('pitwall.agents.board_api' in sys.modules)\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    )
    assert result.stdout.strip() == "False"
