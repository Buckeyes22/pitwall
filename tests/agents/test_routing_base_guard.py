"""A `--routing-base` value is a ref, never a git option (audit item C25).

``git rev-parse`` treats a token that starts with ``-`` as an option, so a base
such as ``-x`` or ``--output=/tmp/f`` could change git's behaviour. The routing
parser rejects it before any git child process exists.
"""

from __future__ import annotations

import subprocess
from typing import Any

import pytest

from pitwall.agents.dispatch import _strip_routing_args
from pitwall.agents.errors import UsageError


@pytest.fixture
def no_git(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("no git child process may start for an injected option")

    monkeypatch.setattr(subprocess, "run", fail)
    monkeypatch.setattr(subprocess, "Popen", fail)


@pytest.mark.parametrize(
    ("argv", "value"),
    [
        (["prompt.md", "--routing-base=-x"], "-x"),
        (["prompt.md", "--routing-base", "-x"], "-x"),
        (["prompt.md", "--routing-base", "--output=/tmp/x"], "--output=/tmp/x"),
        (["prompt.md", "--routing-base=--output=/tmp/x"], "--output=/tmp/x"),
    ],
)
def test_option_like_base_is_rejected_without_a_git_process(
    argv: list[str], value: str, no_git: None
) -> None:
    with pytest.raises(UsageError) as caught:
        _strip_routing_args(argv)

    assert str(caught.value) == (
        f"--routing-base must be a commit or ref, not an option (got {value!r})"
    )


@pytest.mark.parametrize("value", ["main", "0" * 40, "v1.2.3", "origin/main"])
def test_ordinary_refs_and_shas_still_parse(value: str, no_git: None) -> None:
    forwarded, options = _strip_routing_args(["prompt.md", f"--routing-base={value}"])

    assert forwarded == ["prompt.md"]
    assert options.base == value
