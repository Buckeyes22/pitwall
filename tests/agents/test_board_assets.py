"""The static board page ships in the package and stays dependency-free (Task 29)."""

from __future__ import annotations

import tomllib
from importlib.resources import files
from pathlib import Path

ASSETS = ("index.html", "board.css", "board.js")
VIEWS = ("view-board", "view-graph", "view-decisions", "view-checks", "view-since")
READ_ENDPOINTS = ("/api/queue", "/api/decisions", "/api/checks", "/api/since")
WRITE_ENDPOINTS = (
    "/api/answer",
    "/api/approve",
    "/api/cancel",
    "/api/checks/dismiss",
    "/api/checks/restore",
    "/api/inspection/snooze",
)
DANGEROUS_TOKENS = (
    "innerhtml",
    "outerhtml",
    "insertadjacenthtml",
    "document.write",
    "eval(",
    "new function",
)

ROOT = Path(__file__).resolve().parents[2]


def _asset(name: str) -> str:
    resource = files("pitwall.agents").joinpath("resources", "board", name)
    assert resource.is_file(), f"missing packaged board asset: {name}"
    return resource.read_text(encoding="utf-8")


def test_assets_ship_in_the_package() -> None:
    for name in ASSETS:
        assert _asset(name).strip(), f"empty board asset: {name}"


def test_page_has_the_five_views() -> None:
    page = _asset("index.html")
    for view in VIEWS:
        assert f'id="{view}"' in page, f"missing view element: {view}"


def test_no_external_urls_in_assets() -> None:
    for name in ASSETS:
        text = _asset(name)
        assert "http://" not in text, f"external URL in {name}"
        assert "https://" not in text, f"external URL in {name}"


def test_no_dangerous_dom_sinks_in_js() -> None:
    script = _asset("board.js").lower()
    for token in DANGEROUS_TOKENS:
        assert token not in script, f"dangerous DOM sink in board.js: {token}"


def test_js_sends_the_key_header_and_clears_the_fragment() -> None:
    script = _asset("board.js")
    assert "X-Board-Key" in script
    assert "location.hash" in script
    assert "history.replaceState" in script


def test_js_calls_every_documented_endpoint() -> None:
    script = _asset("board.js")
    for endpoint in READ_ENDPOINTS + WRITE_ENDPOINTS:
        assert f'"{endpoint}"' in script, f"board.js never calls {endpoint}"


def test_no_cost_view() -> None:
    for name in ASSETS:
        assert "cost" not in _asset(name).lower(), f"cost view text in {name}"


def test_pyproject_ships_the_board_assets() -> None:
    config = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    wheel = config["tool"]["hatch"]["build"]["targets"]["wheel"]
    sdist = config["tool"]["hatch"]["build"]["targets"]["sdist"]
    wheel_covers = "src/pitwall" in wheel.get("packages", []) or any(
        "resources/board" in source for source in wheel.get("force-include", {})
    )
    sdist_covers = any(
        "resources/board" in entry or entry.rstrip("/") == "/src/pitwall"
        for entry in sdist.get("include", [])
    )
    assert wheel_covers, "the wheel configuration does not ship the board assets"
    assert sdist_covers, "the sdist configuration does not ship the board assets"


def test_files_stay_under_600_lines() -> None:
    for name in ASSETS:
        lines = _asset(name).count("\n") + 1
        assert lines < 600, f"{name} is {lines} lines"
