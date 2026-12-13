"""Carry the checkout revision through both direct and sdist-based wheel builds."""

from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from hatchling.builders.hooks.plugin.interface import BuildHookInterface


class RevisionHook(BuildHookInterface[Any]):
    _scratch: tempfile.TemporaryDirectory[str] | None = None

    def initialize(self, version: str, build_data: dict[str, Any]) -> None:
        # A wheel built from the sdist already contains its stamp. Do not borrow
        # a revision from a containing project or stamp an editable install.
        root = Path(self.root)
        git = shutil.which("git")
        if version == "editable" or not (root / ".git").exists() or not git:
            return
        try:
            head = subprocess.run(  # noqa: S603  # reason: resolved Git executable and fixed revision arguments
                [git, "rev-parse", "--verify", "HEAD"],
                cwd=root,
                capture_output=True,
                timeout=5,
                check=True,
            ).stdout.strip()
        except OSError, subprocess.SubprocessError:
            return
        if not re.fullmatch(rb"[0-9a-f]{40}|[0-9a-f]{64}", head):
            return
        self._scratch = tempfile.TemporaryDirectory()
        stamp = Path(self._scratch.name) / "REVISION"
        stamp.write_bytes(head + b"\n")
        prefix = "src/" if self.target_name == "sdist" else ""
        build_data["force_include"][str(stamp)] = prefix + "pitwall/REVISION"

    def finalize(self, version: str, build_data: dict[str, Any], artifact_path: str) -> None:
        if self._scratch is not None:
            self._scratch.cleanup()
