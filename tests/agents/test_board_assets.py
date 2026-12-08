"""The static board page ships in the package and stays dependency-free (Task 29)."""

from __future__ import annotations

import re
import tomllib
from importlib.resources import files
from pathlib import Path

from pitwall.agents.queue_store import QUEUE_STATES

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


def test_every_queue_state_has_a_column() -> None:
    script = _asset("board.js")
    table = re.search(r"var COLUMNS = \[(.*?)\];", script, re.S)
    assert table, "board.js has no COLUMNS table"
    state_lists = re.findall(r"states: \[([^\]]*)\]", table.group(1))
    assert len(state_lists) == 5, f"expected five columns, found {len(state_lists)}"
    seen: dict[str, int] = {}
    for text in state_lists:
        for state in re.findall(r'"([^"]+)"', text):
            seen[state] = seen.get(state, 0) + 1
    for state in QUEUE_STATES:
        assert seen.get(state) == 1, f"queue state {state!r} is not in exactly one column"
    extra = sorted(set(seen) - set(QUEUE_STATES))
    assert extra == [], f"columns list states the queue does not use: {extra}"


def test_page_has_no_data_url_blocked_by_the_csp() -> None:
    page = _asset("index.html")
    assert "data:" not in page, "the page uses a data: URL the CSP blocks"
    assert '<link rel="icon"' not in page, "the page declares a favicon link"


def test_graph_uses_arrow_markers_and_curved_edges() -> None:
    script = _asset("board.js")
    assert 'svg("marker"' in script, "board.js does not create an SVG marker"
    assert 'svg("path"' in script, "board.js does not create SVG path elements"
    assert " Q " in script, "board.js has no quadratic curve for multi-layer edges"
    assert "from.level - to.level > 1" in script, "multi-layer edges are not detected"


def test_graph_labels_set_a_contrasting_fill() -> None:
    stylesheet = _asset("board.css")
    labels = re.findall(r"\.graph-label \{([^}]*)\}", stylesheet)
    assert labels, "graph labels have no style rule"
    assert all(re.search(r"fill:\s*#[0-9a-fA-F]{3,6}", part) for part in labels), (
        "graph labels have no explicit fill colour"
    )
    assert len(labels) >= 2, "graph labels only have one colour scheme"
    assert "prefers-color-scheme: dark" in stylesheet


def test_existing_checks_are_not_rendered_as_json() -> None:
    script = _asset("board.js")
    section = script[script.index("var existing = el(") : script.index("var guards = el(")]
    assert "JSON.stringify" not in section, "existing checks are dumped as JSON"
    assert "textOf(item)" not in section, "existing checks are printed as raw objects"
    assert '" (" + kind + ")"' in script, "existing check lines do not show the kind"
    assert '" - from "' in script, "existing check lines do not show the source"
