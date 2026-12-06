"""Loopback-only HTTP transport and security core for the queue board.

The board is a companion to the queue commands: it serves one static page from the
package's resources and calls the same functions the commands use. This module owns
only the transport (sockets, routing, headers), the request checks and the handler
table; the queue endpoints themselves are registered by the caller.
"""

from __future__ import annotations

import hmac
import json
import secrets
import socketserver
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from pitwall.agents.resources import ResourceError, board_asset

Handler = Callable[[dict[str, Any]], dict[str, Any]]
"""One API endpoint: the parsed JSON body in, a JSON-able mapping out."""

Routes = dict[tuple[str, str], Handler]
"""A handler per ``(METHOD, path)`` pair, such as ``("GET", "/api/queue")``."""

_MAX_BODY = 65_536
_FAVICON = "/favicon.ico"
_ASSET_NAMES = frozenset({"index.html", "board.css", "board.js"})
_CONTENT_TYPES = {
    "index.html": "text/html; charset=utf-8",
    "board.css": "text/css",
    "board.js": "text/javascript",
}
_SECURITY_HEADERS = (
    (
        "Content-Security-Policy",
        "default-src 'self'; connect-src 'self'; object-src 'none'; base-uri 'none'",
    ),
    ("X-Content-Type-Options", "nosniff"),
    ("Cache-Control", "no-store"),
)
_GENERIC_ERROR = "internal server error"


class BoardRequestError(ValueError):
    """A handler refuses a request with a specific status and message."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


class BoardServer(ThreadingHTTPServer):
    """A board server bound to ``127.0.0.1`` with one fresh key per start."""

    daemon_threads = True

    def __init__(
        self,
        routes: Routes,
        assets: Callable[[str], bytes],
        port: int,
    ) -> None:
        self.routes = routes
        self.assets = assets
        self.key = secrets.token_urlsafe(32)
        super().__init__(("127.0.0.1", port), _BoardHandler)

    def server_bind(self) -> None:
        # ``HTTPServer.server_bind`` resolves the host's FQDN, which the board never
        # exposes; bind the socket without a name lookup so starting stays fast.
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = str(host)
        self.server_port = int(port)

    @property
    def address(self) -> str:
        """The page address, without the key."""

        return f"http://127.0.0.1:{self.server_address[1]}/"


class _BoardHandler(BaseHTTPRequestHandler):
    server: BoardServer

    def log_message(self, format: str, *args: Any) -> None:
        """Request logging is off: a logged key would be a leak."""

    def do_GET(self) -> None:
        self._handle("GET")

    def do_POST(self) -> None:
        self._handle("POST")

    def do_PUT(self) -> None:
        self._handle("PUT")

    def do_PATCH(self) -> None:
        self._handle("PATCH")

    def do_DELETE(self) -> None:
        self._handle("DELETE")

    def do_HEAD(self) -> None:
        self._handle("HEAD")

    def _handle(self, method: str) -> None:
        raw = self.path
        if not raw.startswith("/") or raw.startswith("//"):
            # Absolute-form and network-path request targets are never served.
            self._send_json(404, {"error": "not found"})
            return
        path, _, query = raw.partition("?")
        if path.startswith("/api/"):
            self._handle_api(method, path)
        elif query:
            self._send_json(404, {"error": "not found"})
        else:
            self._handle_static(method, path)

    def _handle_api(self, method: str, path: str) -> None:
        host = f"127.0.0.1:{self.server.server_address[1]}"
        if self.headers.get("Host") != host:
            self._send_json(403, {"error": "forbidden"})
            return
        supplied = self.headers.get("X-Board-Key", "").encode("utf-8", "surrogateescape")
        if not hmac.compare_digest(supplied, self.server.key.encode("ascii")):
            self._send_json(403, {"error": "forbidden"})
            return
        body: dict[str, Any] = {}
        if method == "POST":
            if self.headers.get("Origin") != f"http://{host}":
                self._send_json(403, {"error": "forbidden"})
                return
            content_type = self.headers.get("Content-Type", "")
            if content_type.split(";", 1)[0].strip().lower() != "application/json":
                self._send_json(415, {"error": "content type must be application/json"})
                return
            length_header = self.headers.get("Content-Length")
            if length_header is None:
                self._send_json(411, {"error": "content length required"})
                return
            try:
                length = int(length_header)
            except ValueError:
                self._send_json(411, {"error": "invalid content length"})
                return
            if length < 0:
                self._send_json(411, {"error": "invalid content length"})
                return
            if length > _MAX_BODY:
                self._send_json(413, {"error": "request body too large"})
                return
            parsed = self._parse_body(self.rfile.read(length))
            if parsed is None:
                return
            body = parsed
        handler = self.server.routes.get((method, path))
        if handler is None:
            if any(candidate == path for _, candidate in self.server.routes):
                self._send_json(405, {"error": "method not allowed"})
            else:
                self._send_json(404, {"error": "not found"})
            return
        try:
            result = handler(body)
        except BoardRequestError as exc:
            self._send_json(exc.status, {"error": exc.message})
            return
        except ValueError as exc:
            self._send_json(400, {"error": str(exc)})
            return
        except Exception:  # reason: unknown failures must answer 500 without leaking a traceback
            # Never leak a traceback or an exception repr for an unknown failure.
            self._send_json(500, {"error": _GENERIC_ERROR})
            return
        if not isinstance(result, dict):
            self._send_json(500, {"error": _GENERIC_ERROR})
            return
        self._send_json(200, result)

    def _parse_body(self, raw: bytes) -> dict[str, Any] | None:
        try:
            parsed = json.loads(raw)
        except ValueError:
            self._send_json(400, {"error": "invalid JSON body"})
            return None
        if not isinstance(parsed, dict):
            self._send_json(400, {"error": "request body must be a JSON object"})
            return None
        return parsed

    def _handle_static(self, method: str, path: str) -> None:
        if method == "GET" and path == _FAVICON:
            # The page declares no icon, so browsers probe this path; answer with an
            # empty response instead of a 404 console error. It is not an asset.
            self.send_response(204)
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            return
        name = "index.html" if path == "/" else path[1:]
        if method != "GET" or name not in _ASSET_NAMES:
            self._send_json(404, {"error": "not found"})
            return
        try:
            payload = self.server.assets(name)
        except ResourceError:
            self._send_json(404, {"error": "not found"})
            return
        except OSError:
            self._send_json(500, {"error": _GENERIC_ERROR})
            return
        self.send_response(200)
        self.send_header("Content-Type", _CONTENT_TYPES[name])
        self.send_header("Content-Length", str(len(payload)))
        for header, value in _SECURITY_HEADERS:
            self.send_header(header, value)
        self.end_headers()
        self.wfile.write(payload)

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)


def create_server(
    routes: Routes,
    *,
    port: int = 0,
    assets: Callable[[str], bytes] | None = None,
) -> BoardServer:
    """Create a board server on the loopback interface; there is no host option."""

    return BoardServer(routes, board_asset if assets is None else assets, port)
