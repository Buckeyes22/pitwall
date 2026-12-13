"""A rest refusal parks the queue task as route down, with the refusal in the detail."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from pitwall.agents.queue_runner import _park_detail, _park_reason

REFUSAL = (
    "codex-shim: resting: codex-0123456789ab ran out (quota) and rests until "
    "2026-12-06T01:00:00+00:00; source: reported. To dispatch anyway, delete "
    "/tmp/state/rests/codex-0123456789ab.json."
)


def test_rest_refusal_parks_as_route_down(tmp_path: Path) -> None:
    stderr = tmp_path / "stderr.log"
    stderr.write_text(REFUSAL + "\n", encoding="utf-8")
    record: dict[str, Any] = {
        "id": "task-1",
        "attempts": [{"status": "preflight_failed", "exitCode": 69, "stderrPath": str(stderr)}],
    }

    reason = _park_reason(record, "failed", None)
    detail = _park_detail(
        "route_down", record, task_id="task-1", env={}, repo_root=tmp_path, failure=None
    )

    assert reason == "route_down"
    assert detail.startswith("attempt ended preflight_failed (exit 69)")
    assert "resting:" in detail
