"""The board's transport and security core: loopback only, keyed, no leaks."""

from __future__ import annotations

import http.client
import inspect
import json
import logging
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from pitwall.agents import board, resources
from pitwall.agents.resources import ResourceError

FAKE_ASSETS = {
    "index.html": b"<!doctype html><title>board</title>",
    "board.css": b"body { color: #000; }",
    "board.js": b"// board",
}


def _fake_assets(name: str) -> bytes:
    try:
        return FAKE_ASSETS[name]
    except KeyError as exc:
        raise ResourceError(f"no board asset {name!r}") from exc


def _ping(body: dict[str, Any]) -> dict[str, Any]:
    return {"ok": True, "body": body}


def _boom(body: dict[str, Any]) -> dict[str, Any]:
    raise RuntimeError("secret detail")


def _refuse(body: dict[str, Any]) -> dict[str, Any]:
    raise board.BoardRequestError(409, "already answered")


def _bad_input(body: dict[str, Any]) -> dict[str, Any]:
    raise ValueError("task id is required")


def _crash(body: dict[str, Any]) -> dict[str, Any]:
    raise OSError("disk is on fire")


ROUTES: board.Routes = {
    ("GET", "/api/ping"): _ping,
    ("POST", "/api/echo"): _ping,
    ("GET", "/api/boom"): _boom,
    ("POST", "/api/refuse"): _refuse,
    ("POST", "/api/bad"): _bad_input,
    ("GET", "/api/crash"): _crash,
}


@contextmanager
def _running(
    routes: board.Routes | None = None,
    assets: Callable[[str], bytes] = _fake_assets,
) -> Iterator[board.BoardServer]:
    server = board.create_server(ROUTES if routes is None else routes, assets=assets)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _request(
    server: board.BoardServer,
    method: str,
    path: str,
    *,
    key: str | None = None,
    host: str | None = None,
    origin: str | None = "auto",
    content_type: str | None = "application/json",
    body: bytes | None = None,
    extra_headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], Any]:
    port = server.server_address[1]
    headers: dict[str, str] = {}
    if key is not None:
        headers["X-Board-Key"] = key
    if host is not None:
        headers["Host"] = host
    if origin == "auto":
        origin = f"http://127.0.0.1:{port}"
    if origin is not None:
        headers["Origin"] = origin
    if content_type is not None:
        headers["Content-Type"] = content_type
    headers.update(extra_headers or {})
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        connection.request(method, path, body=body, headers=headers)
        response = connection.getresponse()
        raw = response.read()
        status = response.status
        response_headers = {name.lower(): value for name, value in response.getheaders()}
    finally:
        connection.close()
    try:
        parsed: Any = json.loads(raw) if raw else {}
    except ValueError:
        parsed = raw
    return status, response_headers, parsed


def _status(response: tuple[int, dict[str, str], Any]) -> int:
    return response[0]


def _raw(port: int, request: bytes) -> tuple[int, bytes]:
    with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
        sock.sendall(request)
        data = b""
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                break
            data += chunk
    head, _, body = data.partition(b"\r\n\r\n")
    return int(head.split(b" ", 2)[1]), body


def test_binds_loopback_only() -> None:
    parameters = inspect.signature(board.create_server).parameters
    assert "host" not in parameters
    server = board.create_server({}, assets=_fake_assets)
    try:
        assert server.server_address[0] == "127.0.0.1"
        assert server.address.startswith("http://127.0.0.1:")
    finally:
        server.server_close()


def test_address_never_contains_the_key() -> None:
    server = board.create_server({}, assets=_fake_assets)
    try:
        port = server.server_address[1]
        assert server.address == f"http://127.0.0.1:{port}/"
        assert server.key not in server.address
    finally:
        server.server_close()


def test_api_without_key_or_with_wrong_key_is_403() -> None:
    with _running() as server:
        missing = _request(server, "GET", "/api/ping")
        wrong = _request(server, "GET", "/api/ping", key="not-the-key")
    assert _status(missing) == 403
    assert missing[2] == {"error": "forbidden"}
    assert _status(wrong) == 403
    assert missing[1]["cache-control"] == "no-store"


def test_post_without_origin_is_refused_even_with_the_key() -> None:
    with _running() as server:
        response = _request(server, "POST", "/api/echo", key=server.key, origin=None, body=b"{}")
    assert _status(response) == 403
    assert response[2] == {"error": "forbidden"}


def test_post_with_a_foreign_origin_is_refused() -> None:
    with _running() as server:
        response = _request(
            server,
            "POST",
            "/api/echo",
            key=server.key,
            origin="http://evil.example",
            body=b"{}",
        )
    assert _status(response) == 403


def test_wrong_host_header_is_refused() -> None:
    with _running() as server:
        response = _request(server, "GET", "/api/ping", key=server.key, host="evil.example")
    assert _status(response) == 403
    assert response[2] == {"error": "forbidden"}


def test_post_needs_json_content_type() -> None:
    with _running() as server:
        plain = _request(
            server,
            "POST",
            "/api/echo",
            key=server.key,
            content_type="text/plain",
            body=b"{}",
        )
        missing = _request(
            server,
            "POST",
            "/api/echo",
            key=server.key,
            content_type=None,
            body=b"{}",
        )
        with_parameters = _request(
            server,
            "POST",
            "/api/echo",
            key=server.key,
            content_type="application/json; charset=utf-8",
            body=b"{}",
        )
    assert _status(plain) == 415
    assert _status(missing) == 415
    assert _status(with_parameters) == 200


def test_body_over_64_kib_is_413_and_missing_length_is_411() -> None:
    with _running() as server:
        port = server.server_address[1]
        too_large = _request(
            server,
            "POST",
            "/api/echo",
            key=server.key,
            extra_headers={"Content-Length": "65537"},
        )
        missing_length = _raw(
            port,
            (
                f"POST /api/echo HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
                f"X-Board-Key: {server.key}\r\nOrigin: http://127.0.0.1:{port}\r\n"
                "Content-Type: application/json\r\nConnection: close\r\n\r\n"
            ).encode("ascii"),
        )
    assert _status(too_large) == 413
    assert missing_length[0] == 411


def test_non_object_json_is_400() -> None:
    with _running() as server:
        array = _request(server, "POST", "/api/echo", key=server.key, body=b"[1, 2, 3]")
        string = _request(server, "POST", "/api/echo", key=server.key, body=b'"hello"')
        invalid = _request(server, "POST", "/api/echo", key=server.key, body=b"{not json")
        empty = _request(server, "POST", "/api/echo", key=server.key, body=b"")
    for response in (array, string, invalid, empty):
        assert _status(response) == 400
        assert "error" in response[2]


@pytest.mark.parametrize(
    "path",
    [
        "/../etc/passwd",
        "/%2e%2e/etc/passwd",
        "/%252e%252e/etc/passwd",
        "/..%2f..%2fetc%2fpasswd",
        "/..\\..\\etc\\passwd",
        "/etc/passwd",
        "/index.html/../../etc/passwd",
        "/board.css/..%2f..%2fsecret",
        "//evil.example/index.html",
        "http://evil.example/index.html",
        "/?../../etc/passwd",
        "/index.html?x=/../..",
        "/?name=..%2f..%2fetc%2fpasswd",
        "/index.htm",
        "/board.png",
    ],
)
def test_static_whitelist_only_and_traversal_404s(path: str) -> None:
    with _running() as server:
        response = _request(server, "GET", path)
    assert _status(response) == 404, path


def test_static_needs_no_key_and_has_security_headers() -> None:
    with _running() as server:
        root = _request(server, "GET", "/")
        css = _request(server, "GET", "/board.css")
        javascript = _request(server, "GET", "/board.js")
    assert _status(root) == 200
    assert root[1]["content-type"] == "text/html; charset=utf-8"
    assert root[1]["content-security-policy"] == (
        "default-src 'self'; connect-src 'self'; object-src 'none'; base-uri 'none'"
    )
    assert root[1]["x-content-type-options"] == "nosniff"
    assert root[1]["cache-control"] == "no-store"
    assert css[1]["content-type"] == "text/css"
    assert javascript[1]["content-type"] == "text/javascript"
    assert root[2] == FAKE_ASSETS["index.html"]
    assert css[2] == FAKE_ASSETS["board.css"]


def test_provider_is_only_asked_for_whitelisted_names() -> None:
    whitelist = {"index.html", "board.css", "board.js"}
    asked: list[str] = []

    def recording_assets(name: str) -> bytes:
        asked.append(name)
        return b"x"

    with _running(assets=recording_assets) as server:
        for path in ("/", "/index.html", "/board.css", "/board.js"):
            response = _request(server, "GET", path)
            assert _status(response) == 200, path
            assert response[2] == b"x", path
        # ``/`` resolves to index.html; nothing else is asked for.
        assert asked == ["index.html", "index.html", "board.css", "board.js"]
        assert set(asked) <= whitelist
        served_count = len(asked)
        for path in (
            "/secret.txt",
            "/../x",
            "/%2e%2e/x",
            "/%252e%252e/x",
            "/..%5cx",
            "/a/b",
            "/board.js/",
            "/BOARD.JS",
            "/index.html%00",
            "/.env",
        ):
            response = _request(server, "GET", path)
            assert _status(response) == 404, path
            assert response[2] == {"error": "not found"}, path
            assert len(asked) == served_count, path
    assert set(asked) <= whitelist


def test_favicon_is_204_without_a_key_and_nothing_else_is_served() -> None:
    asked: list[str] = []

    def recording_assets(name: str) -> bytes:
        asked.append(name)
        return b"x"

    with _running(assets=recording_assets) as server:
        port = server.server_address[1]
        status, headers, parsed = _request(server, "GET", "/favicon.ico")
        raw_status, raw_body = _raw(
            port,
            (
                f"GET /favicon.ico HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\n\r\n"
            ).encode("ascii"),
        )
        variants = {
            "/favicon.ico/": _request(server, "GET", "/favicon.ico/"),
            "/favicon.ico?x=1": _request(server, "GET", "/favicon.ico?x=1"),
            "/FAVICON.ICO": _request(server, "GET", "/FAVICON.ICO"),
        }
        methods = {
            "POST": _request(server, "POST", "/favicon.ico"),
            "HEAD": _request(server, "HEAD", "/favicon.ico"),
            "DELETE": _request(server, "DELETE", "/favicon.ico"),
        }
    assert status == 204
    assert parsed == {}
    assert headers["cache-control"] == "no-store"
    assert headers["x-content-type-options"] == "nosniff"
    assert raw_status == 204
    assert raw_body == b""
    for path, response in variants.items():
        assert _status(response) == 404, path
        assert response[2] == {"error": "not found"}, path
    for method, response in methods.items():
        assert _status(response) == 404, method
        if method != "HEAD":
            assert response[2] == {"error": "not found"}, method
    # A HEAD reply carries the 404 headers but, by protocol, no body.
    assert methods["HEAD"][1]["content-type"].startswith("application/json")
    assert asked == [], "the favicon was requested from the asset provider"


def test_board_asset_accepts_only_the_three_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    package = tmp_path / "pitwall.agents"
    board_dir = package / "resources" / "board"
    board_dir.mkdir(parents=True)
    for name, payload in FAKE_ASSETS.items():
        (board_dir / name).write_bytes(payload)
    monkeypatch.setattr(resources, "files", lambda *_: package)
    for name, payload in FAKE_ASSETS.items():
        assert resources.board_asset(name) == payload
    for bad in (
        "",
        ".",
        "..",
        "../index.html",
        "/index.html",
        "\\index.html",
        "%2e%2e/index.html",
        "index.html/..",
        "config/queue.json",
        "board.png",
        "INDEX.HTML",
        "index.html\x00",
    ):
        with pytest.raises(ResourceError):
            resources.board_asset(bad)


def test_handler_error_becomes_json_never_a_traceback() -> None:
    with _running() as server:
        response = _request(server, "GET", "/api/boom", key=server.key)
        crash = _request(server, "GET", "/api/crash", key=server.key)
    assert _status(response) == 500
    assert _status(crash) == 500
    text = json.dumps(response[2]) + json.dumps(crash[2])
    assert "secret detail" not in text
    assert "disk is on fire" not in text
    assert "Traceback" not in text
    assert response[2] == {"error": "internal server error"}
    assert response[1]["content-type"].startswith("application/json")


def test_board_request_error_status_is_used() -> None:
    with _running() as server:
        refused = _request(server, "POST", "/api/refuse", key=server.key, body=b"{}")
        invalid = _request(server, "POST", "/api/bad", key=server.key, body=b"{}")
    assert _status(refused) == 409
    assert refused[2] == {"error": "already answered"}
    assert _status(invalid) == 400
    assert invalid[2] == {"error": "task id is required"}


def test_unknown_route_404_and_wrong_method_405() -> None:
    with _running() as server:
        unknown = _request(server, "GET", "/api/missing", key=server.key)
        wrong_method = _request(server, "DELETE", "/api/ping", key=server.key)
        wrong_post = _request(server, "POST", "/api/ping", key=server.key, body=b"{}")
    assert _status(unknown) == 404
    assert unknown[2] == {"error": "not found"}
    assert wrong_method[2] == {"error": "method not allowed"}
    assert _status(wrong_method) == 405
    assert _status(wrong_post) == 405


def test_key_is_never_in_stdout_stderr_or_logs(
    capsysbinary: pytest.CaptureFixture[bytes],
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.DEBUG), _running() as server:
        assert _status(_request(server, "GET", "/api/ping", key=server.key)) == 200
        _request(server, "GET", "/api/ping", key="wrong")
        _request(server, "GET", "/../../etc/passwd")
    captured = capsysbinary.readouterr()
    assert server.key.encode("ascii") not in captured.out
    assert server.key.encode("ascii") not in captured.err
    assert all(server.key not in record.getMessage() for record in caplog.records)
    assert server.key not in repr(caplog.records)


def test_each_server_gets_a_new_key() -> None:
    first = board.create_server({}, assets=_fake_assets)
    second = board.create_server({}, assets=_fake_assets)
    try:
        assert first.key != second.key
        assert len(first.key) >= 32
        assert " " not in first.key
    finally:
        first.server_close()
        second.server_close()


def test_shutdown_stops_serving_and_leaves_no_thread() -> None:
    before = set(threading.enumerate())
    server = board.create_server(ROUTES, assets=_fake_assets)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        assert _status(_request(server, "GET", "/api/ping", key=server.key)) == 200
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
    assert not thread.is_alive()
    leftover: list[threading.Thread] = []
    for _ in range(50):
        leftover = [
            item for item in threading.enumerate() if item not in before and item.is_alive()
        ]
        if not leftover:
            break
        time.sleep(0.02)
    assert leftover == []


def test_board_module_not_imported_by_shim_or_startup_paths(tmp_path: Path) -> None:
    from tests.agents import test_dispatch_import_weight

    assert "pitwall.agents.board" in test_dispatch_import_weight.MODULES
    result = subprocess.run(
        [sys.executable, "-X", "importtime", "-m", "pitwall", "agents", "_shim", "--help"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=120,
        env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path)},
        check=False,
    )
    modules = {
        line.rsplit("|", 1)[1].strip()
        for line in result.stderr.splitlines()
        if line.startswith("import time:") and "|" in line
    }
    assert "pitwall.agents.dispatch" in modules, result.stderr[-800:]
    assert "pitwall.agents.board" not in modules
