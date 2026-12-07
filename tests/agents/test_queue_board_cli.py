"""``pitwall agents queue board``: start, print, open, stop (plan Task 30)."""

from __future__ import annotations

import http.client
import json
import os
import socket
import subprocess
import threading
import time
import webbrowser
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from pitwall.agents.cli import build_parser
from pitwall.agents.queue_cli import handle_queue


@dataclass
class Fixture:
    root: Path
    repo: Path
    env: dict[str, str]


@pytest.fixture
def fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Fixture:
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
    return Fixture(tmp_path, repo, env)


def run_cli(argv: list[str], env: dict[str, str]) -> int:
    return handle_queue(build_parser().parse_args(argv), env)


def interrupt_on_serve(server: Any) -> None:
    def serve_forever(poll_interval: float = 0.5) -> None:
        raise KeyboardInterrupt

    server.serve_forever = serve_forever


def wrap_create_server(monkeypatch: pytest.MonkeyPatch, on_server: Any) -> list[Any]:
    """Patch ``board.create_server`` and hand each new server to *on_server*."""

    from pitwall.agents import board

    real_create = board.create_server
    servers: list[Any] = []

    def create(routes: Any, *, port: int = 0, assets: Any = None) -> Any:
        server = real_create(routes, port=port, assets=assets)
        servers.append(server)
        on_server(server)
        return server

    monkeypatch.setattr(board, "create_server", create)
    return servers


def test_board_prints_address_without_the_key(
    fixture: Fixture,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    opened: list[str] = []
    monkeypatch.setattr(webbrowser, "open", lambda url: opened.append(url) or True)
    servers = wrap_create_server(monkeypatch, interrupt_on_serve)

    assert run_cli(["queue", "board"], fixture.env) == 0
    output = capsys.readouterr().out
    server = servers[0]
    key = server.key

    assert server.address in output
    assert key not in output
    assert opened == [f"{server.address}#key={key}"]


def test_no_browser_says_so_and_print_key_is_opt_in(
    fixture: Fixture,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail_if_called(url: str) -> bool:
        raise AssertionError(f"webbrowser.open must not run: {url}")

    monkeypatch.setattr(webbrowser, "open", fail_if_called)
    servers = wrap_create_server(monkeypatch, interrupt_on_serve)

    assert run_cli(["queue", "board", "--no-browser"], fixture.env) == 0
    output = capsys.readouterr().out
    assert "board: browser not opened (--no-browser)" in output
    assert servers[0].key not in output
    assert "board key:" not in output

    assert run_cli(["queue", "board", "--no-browser", "--print-key"], fixture.env) == 0
    output = capsys.readouterr().out
    key = servers[1].key
    assert "board: browser not opened (--no-browser)" in output
    assert f"board key: {key}" in output


def test_browser_failure_is_reported_and_does_not_stop_the_board(
    fixture: Fixture,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    served: list[bool] = []
    calls: list[str] = []

    def no_browser(url: str) -> bool:
        calls.append(url)
        return False

    def on_server(server: Any) -> None:
        def serve_forever(poll_interval: float = 0.5) -> None:
            served.append(True)
            raise KeyboardInterrupt

        server.serve_forever = serve_forever

    monkeypatch.setattr(webbrowser, "open", no_browser)
    servers = wrap_create_server(monkeypatch, on_server)

    assert run_cli(["queue", "board"], fixture.env) == 0
    output = capsys.readouterr().out
    assert "board: no browser could be opened; open the address above yourself" in output
    assert served == [True]
    assert len(calls) == 1
    assert servers[0].key not in output

    def raise_from_browser(url: str) -> bool:
        raise OSError("browser probe failed")

    monkeypatch.setattr(webbrowser, "open", raise_from_browser)
    served.clear()
    assert run_cli(["queue", "board", "--print-key"], fixture.env) == 0
    output = capsys.readouterr().out
    assert "board: no browser could be opened; open the address above yourself" in output
    assert served == [True]
    assert f"board key: {servers[1].key}" in output


def test_board_stops_cleanly_on_interrupt_with_exit_0(
    fixture: Fixture,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(webbrowser, "open", lambda url: True)
    servers = wrap_create_server(monkeypatch, interrupt_on_serve)

    assert run_cli(["queue", "board"], fixture.env) == 0
    output = capsys.readouterr().out
    assert "board: stopped" in output
    port = servers[0].server_address[1]

    with pytest.raises(OSError):
        socket.create_connection(("127.0.0.1", port), timeout=1)


def test_board_refuses_outside_a_git_repo(tmp_path: Path) -> None:
    repo = Path(__file__).resolve().parents[2]
    workdir = tmp_path / "not-a-repo"
    workdir.mkdir()
    env = {
        **os.environ,
        "HOME": str(tmp_path / "home"),
        "PITWALL_AGENTS_STATE_HOME": str(tmp_path / "state"),
    }
    result = subprocess.run(
        ["uv", "run", "--project", str(repo), "pitwall", "agents", "queue", "board"],
        cwd=workdir,
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert result.returncode == 1, result.stderr[-800:]
    assert result.stderr.startswith("pitwall agents:"), result.stderr[-800:]
    assert len(result.stderr.strip().splitlines()) == 1, result.stderr[-800:]
    assert "Traceback" not in result.stderr, result.stderr[-800:]
    assert "http://127.0.0.1" not in result.stdout


def test_board_serves_the_page_and_api_while_running(
    fixture: Fixture,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pitwall.agents import board

    observed: dict[str, Any] = {}
    real_serve = board.BoardServer.serve_forever

    def request(port: int, host: str, headers: dict[str, str]) -> tuple[int, Any, bytes]:
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            connection.request("GET", "/", headers=headers)
            response = connection.getresponse()
            return response.status, response.getheader("Content-Security-Policy"), response.read()
        finally:
            connection.close()

    def exercise(server: Any) -> None:
        port = server.server_address[1]
        host = f"127.0.0.1:{port}"
        try:
            time.sleep(0.05)
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            try:
                connection.request("GET", "/api/queue", headers={"Host": host})
                denied = connection.getresponse()
                observed["no_key_status"] = denied.status
                denied.read()
            finally:
                connection.close()

            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            try:
                connection.request(
                    "GET", "/api/queue", headers={"Host": host, "X-Board-Key": server.key}
                )
                payload = connection.getresponse()
                observed["queue_status"] = payload.status
                observed["queue_body"] = json.loads(payload.read())
            finally:
                connection.close()

            status, csp, _ = request(port, host, {"Host": host})
            observed["home_status"] = status
            observed["csp"] = csp
        finally:
            server.shutdown()

    def on_server(server: Any) -> None:
        def serve_forever(poll_interval: float = 0.5) -> None:
            worker = threading.Thread(target=exercise, args=(server,))
            worker.start()
            real_serve(server, poll_interval)
            worker.join(timeout=10)

        server.serve_forever = serve_forever

    wrap_create_server(monkeypatch, on_server)
    monkeypatch.setattr(webbrowser, "open", lambda url: True)

    assert run_cli(["queue", "board", "--no-browser"], fixture.env) == 0
    capsys.readouterr()

    assert observed["home_status"] == 200
    assert "default-src 'self'" in observed["csp"]
    assert observed["queue_status"] == 200
    assert observed["queue_body"]["tasks"] == []
    assert observed["no_key_status"] == 403


def test_bad_port_is_a_clean_error(
    fixture: Fixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    for raw in ("-1", "70000"):
        assert run_cli(["queue", "board", "--port", raw, "--no-browser"], fixture.env) == 1
        captured = capsys.readouterr()
        assert captured.err.startswith("pitwall agents:"), captured.err
        assert len(captured.err.strip().splitlines()) == 1, captured.err
        assert "Traceback" not in captured.err

    occupied = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        occupied.bind(("127.0.0.1", 0))
        occupied.listen(1)
        port = occupied.getsockname()[1]
        assert run_cli(["queue", "board", "--port", str(port), "--no-browser"], fixture.env) == 1
        captured = capsys.readouterr()
        assert captured.err.startswith("pitwall agents:"), captured.err
        assert len(captured.err.strip().splitlines()) == 1, captured.err
        assert "Traceback" not in captured.err
    finally:
        occupied.close()
