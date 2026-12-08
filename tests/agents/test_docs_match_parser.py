"""Documented ``pitwall agents`` invocations must match the real parser.

The queue, worktree, shell and completion docs are written by hand, so a
command or flag can drift away from ``build_parser()`` without anyone noticing.
This test reads the fenced command blocks and inline code spans of
``docs/agents/queue.md`` and ``docs/agents/delivery.md``, resolves every
documented command path in the live argparse tree and checks the flags in both
directions: documented flags must exist, and every leaf command and its long
options must be documented somewhere.
"""

from __future__ import annotations

import re
import unittest
from dataclasses import dataclass
from pathlib import Path

from pitwall.agents.cli import build_parser
from pitwall.agents.completion import Node, _walk

_ROOT = Path(__file__).resolve().parents[2]
_DOCS = (
    _ROOT / "docs" / "agents" / "queue.md",
    _ROOT / "docs" / "agents" / "delivery.md",
)

# Docs other than these two describe the remaining top-level groups, and their
# own tests cover them.
_TARGET_GROUPS = frozenset({"runs", "worktrees", "queue", "shell-init", "completion"})

# Long options that would be noise to document. Empty: every option of a
# covered leaf is currently in the docs, so nothing is excused.
_UNDOCUMENTED_OK: dict[tuple[str, ...], frozenset[str]] = {}

_FENCE = re.compile(r"^\s*```")
_INLINE = re.compile(r"`([^`\n]+)`")


@dataclass(frozen=True)
class Invocation:
    """One documented command: its resolved path, its flags and its text."""

    path: tuple[str, ...]
    flags: tuple[str, ...]
    origin: str
    unknown: str | None = None


def _is_flag(word: str) -> bool:
    return word.startswith("--") or (len(word) == 2 and word[0] == "-" and word[1].isalpha())


def _clean(word: str) -> str:
    return word.strip("[]()")


def _is_placeholder(raw: str) -> bool:
    cleaned = _clean(raw)
    return raw.startswith(("<", "[", "{")) or "|" in cleaned or cleaned.isupper()


def _command_words(raw_words: list[str]) -> list[str] | None:
    tokens = raw_words
    if len(tokens) < 2 or tokens[0] != "pitwall" or tokens[1] != "agents":
        return None
    return tokens[2:]


def _invocation(
    raw_words: list[str], origin: str, nodes: dict[tuple[str, ...], Node]
) -> Invocation | None:
    words = _command_words(raw_words)
    if words is None:
        return None
    flags: list[str] = []
    nonflag: list[tuple[str, str]] = []
    for raw in words:
        word = _clean(raw)
        if not word:
            continue
        if _is_flag(word):
            flags.append(word.split("=", 1)[0])
        else:
            nonflag.append((raw, word))

    path: tuple[str, ...] = ()
    unknown: str | None = None
    index = 0
    while index < len(nonflag):
        raw, word = nonflag[index]
        node = nodes[path]
        if not node.subcommands:
            break  # positional arguments of a leaf command
        if word in node.subcommands:
            path = (*path, word)
            index += 1
            continue
        if _is_placeholder(raw):
            break
        unknown = word
        break
    return Invocation(path=path, flags=tuple(flags), origin=origin, unknown=unknown)


def _fenced_lines(text: str) -> list[str]:
    fenced: list[str] = []
    pending = ""
    in_fence = False
    for raw in text.splitlines():
        if _FENCE.match(raw):
            in_fence = not in_fence
            continue
        if not in_fence:
            continue
        line = raw.strip()
        if line.endswith("\\"):
            pending += line[:-1].rstrip() + " "
            continue
        pending += line
        if pending:
            fenced.append(pending)
        pending = ""
    if pending:
        fenced.append(pending)
    return fenced


def _without_fences(text: str) -> str:
    kept: list[str] = []
    in_fence = False
    for raw in text.splitlines():
        if _FENCE.match(raw):
            in_fence = not in_fence
            continue
        if not in_fence:
            kept.append(raw)
    return "\n".join(kept)


def documented_invocations(text: str) -> list[Invocation]:
    """Return every ``pitwall agents ...`` invocation the docs show."""

    nodes = {node.path: node for node in _walk(build_parser())}
    invocations: list[Invocation] = []
    for line in _fenced_lines(text):
        invocation = _invocation(line.split(), line, nodes)
        if invocation is not None:
            invocations.append(invocation)
    for span in _INLINE.findall(_without_fences(text)):
        invocation = _invocation(span.split(), span, nodes)
        if invocation is not None:
            invocations.append(invocation)
    return invocations


def _parser_nodes() -> dict[tuple[str, ...], Node]:
    return {node.path: node for node in _walk(build_parser())}


def check_invocations(text: str) -> list[str]:
    """Problems where a documented path or flag does not exist in the parser."""

    nodes = _parser_nodes()
    problems: list[str] = []
    for invocation in documented_invocations(text):
        if not invocation.path:
            if invocation.unknown is not None:
                problems.append(f"unknown command {invocation.unknown!r} in {invocation.origin!r}")
            continue
        if invocation.path[0] not in _TARGET_GROUPS:
            continue
        if invocation.unknown is not None:
            shown = " ".join(invocation.path)
            problems.append(f"unknown subcommand {invocation.unknown!r} after {shown!r}")
            continue
        allowed = set(nodes[invocation.path].options)
        for flag in invocation.flags:
            if flag not in allowed:
                problems.append(f"unknown flag {flag!r} for {' '.join(invocation.path)!r}")
    return problems


def check_coverage(text: str) -> list[str]:
    """Problems where a leaf command or one of its long options is undocumented."""

    nodes = _parser_nodes()
    invocations = documented_invocations(text)
    documented = {invocation.path for invocation in invocations if invocation.unknown is None}
    problems: list[str] = []
    for path in sorted(nodes):
        node = nodes[path]
        if not path or path[0] not in _TARGET_GROUPS or node.subcommands:
            continue
        shown = " ".join(path)
        if path not in documented:
            problems.append(f"no documented invocation for 'pitwall agents {shown}'")
        documented_flags = {
            flag
            for invocation in invocations
            if invocation.path == path and invocation.unknown is None
            for flag in invocation.flags
        }
        for option in sorted(node.options):
            if not option.startswith("--") or option == "--help":
                continue
            if option in documented_flags or option in _UNDOCUMENTED_OK.get(path, frozenset()):
                continue
            problems.append(f"undocumented option {option!r} for 'pitwall agents {shown}'")
    return problems


def _docs_text() -> str:
    return "\n".join(path.read_text(encoding="utf-8") for path in _DOCS)


class DocsMatchParserTests(unittest.TestCase):
    def test_documented_commands_and_flags_exist(self) -> None:
        self.assertEqual([], check_invocations(_docs_text()))

    def test_every_leaf_command_and_option_is_documented(self) -> None:
        self.assertEqual([], check_coverage(_docs_text()))

    def test_checker_detects_a_renamed_flag_and_a_renamed_command(self) -> None:
        text = _docs_text()
        self.assertIn("--abort", text)
        self.assertIn("pitwall agents queue doctor", text)
        mutated = text.replace("--abort", "--abort-all").replace(
            "pitwall agents queue doctor", "pitwall agents queue docter"
        )
        problems = check_invocations(mutated)
        self.assertEqual(2, len(problems), problems)
        self.assertTrue(any("--abort-all" in problem for problem in problems), problems)
        self.assertTrue(any("docter" in problem for problem in problems), problems)

    def test_coverage_detects_a_removed_documented_flag(self) -> None:
        text = _docs_text()
        self.assertIn(" [--trust]", text)
        problems = check_coverage(text.replace(" [--trust]", ""))
        self.assertEqual(1, len(problems), problems)
        self.assertIn("--trust", problems[0])


if __name__ == "__main__":
    unittest.main()
