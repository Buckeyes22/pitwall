"""Regression tests for bounded memory in response inspection and adapter parsing."""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import subprocess
import sys
import threading
import time
import tracemalloc
import uuid
from pathlib import Path
from typing import Any, NamedTuple

import pytest

from pitwall.agents import dispatch
from pitwall.agents.harnesses import get_adapter
from pitwall.agents.harnesses.base import iter_unescaped_str_chunks, scan_json_with_spans
from pitwall.agents.response import inspect_response
from pitwall.agents.result import EVIDENCE_FILE

_PINNED_SHA256_PREFIXES = {
    128: "0f646b10a09f8525",
    8 * 1024 * 1024: "355596b6a34663b6",
    64 * 1024 * 1024: "8b2f487efc451953",
}
_R17B_128B_PEAK_BYTES = 206_029
# Program of the measuring interpreter: this module, imported from the repo root, run on argv.
_CHILD_PROGRAM = """\
import sys
from pathlib import Path
from tests.agents.test_response_memory import _measure_qwen_response_memory_peak
_measure_qwen_response_memory_peak(Path(sys.argv[1]), int(sys.argv[2]))
"""


class _CaptureStdout(io.TextIOWrapper):
    """Text stdout wrapper exposing a BytesIO `.buffer` for _emit_sentinel."""

    def __init__(self) -> None:
        self._raw = io.BytesIO()
        super().__init__(self._raw, encoding="utf-8")


class _MemoryPeak(NamedTuple):
    """What the measuring interpreter traced, decoded from the JSON line it printed."""

    peak_bytes: int
    current_bytes: int
    elapsed: float
    exit_code: int
    run_dir: Path


def _answer_text(answer_size: int) -> str:
    return "a" * (answer_size - 1)


def _prepare_qwen_dispatch(root: Path, answer_size: int) -> dispatch._LegacyDispatch:
    text = _answer_text(answer_size)
    payload_path = root / "payload.jsonl"
    payload_path.write_text(
        json.dumps(
            [
                {
                    "type": "result",
                    "result": text,
                    "usage": {"input_tokens": 10, "output_tokens": 20},
                }
            ]
        ),
        encoding="utf-8",
    )
    del text

    bin_dir = root / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    fake_qwen = bin_dir / "qwen"
    fake_qwen.write_text(
        "#!/usr/bin/env python3\n"
        "import os, shutil, sys\n"
        "with open(os.environ['FAKE_PAYLOAD'], 'rb') as src:\n"
        "    shutil.copyfileobj(src, sys.stdout.buffer)\n",
        encoding="utf-8",
    )
    fake_qwen.chmod(0o755)
    prompt = root / "prompt.md"
    prompt.write_text("memory bounds prompt\n", encoding="utf-8")
    (root / "home").mkdir(parents=True, exist_ok=True)

    env = {
        "HOME": str(root / "home"),
        "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
        "XDG_STATE_HOME": str(root / "state"),
        "PITWALL_AGENTS_LEDGER": str(root / "ledger" / "observations.jsonl"),
        "PITWALL_AGENTS_DISPATCH_ID": str(uuid.uuid4()),
        "PITWALL_AGENTS_UNRESTRICTED": "1",
        "PITWALL_AGENTS_MANAGED_LAUNCH": "1",
        "FAKE_PAYLOAD": str(payload_path),
    }
    run = dispatch._LegacyDispatch(
        "qwen",
        [str(prompt)],
        env,
        None,
        threading.Event(),
        [],
        clock=dispatch._ensure_clock(None),
        wall_started_at=dispatch._wall_now(),
    )
    for step in (
        run.parse_request,
        run.open_run,
        run.check_rest,
        run.check_binary,
        run.load_prompt,
        run.deliver_prompt,
    ):
        assert step() is None
    assert run.prepare_workspace() is None
    run.launch_child()
    return run


def _measure_qwen_response_memory_peak(root: Path, answer_size: int) -> None:
    """Trace render_output() through finish() of one qwen dispatch and print one JSON line.

    Runs only in the interpreter started by _response_memory_peak, never under pytest.
    """

    run = _prepare_qwen_dispatch(root, answer_size)

    t0 = time.monotonic()
    with contextlib.redirect_stdout(_CaptureStdout()), contextlib.redirect_stderr(io.StringIO()):
        tracemalloc.start()
        try:
            run.render_output()
            run.apply_soft_denial()
            run.check_response()
            current_bytes, peak_bytes = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        exit_code = run.finish()
    elapsed = time.monotonic() - t0

    print(
        json.dumps(
            {
                "peak_bytes": peak_bytes,
                "current_bytes": current_bytes,
                "elapsed": elapsed,
                "exit_code": exit_code,
                "run_dir": str(run.store.path.resolve()),
            }
        )
    )


def _response_memory_peak(root: Path, answer_size: int) -> _MemoryPeak:
    """Measure one qwen dispatch in a fresh interpreter and return what it traced.

    tracemalloc counts the allocations of every thread in its process, so a thread an earlier test
    left alive in the same pytest worker would inflate the peak; a child interpreter has none. The
    child inherits this process's environment (the isolated HOME, XDG and PATH fixtures set it
    through os.environ) and writes only under ``root``.
    """

    completed = subprocess.run(
        [sys.executable, "-B", "-c", _CHILD_PROGRAM, str(root), str(answer_size)],
        cwd=Path(__file__).resolve().parents[2],
        env=dict(os.environ),
        capture_output=True,
        text=True,
    )
    assert completed.returncode == 0, completed.stderr
    lines = completed.stdout.splitlines()
    assert len(lines) == 1, f"stdout:\n{completed.stdout}\nstderr:\n{completed.stderr}"
    reading: dict[str, Any] = json.loads(lines[0])
    return _MemoryPeak(
        peak_bytes=reading["peak_bytes"],
        current_bytes=reading["current_bytes"],
        elapsed=reading["elapsed"],
        exit_code=reading["exit_code"],
        run_dir=Path(reading["run_dir"]),
    )


@pytest.mark.parametrize(
    ("answer_size", "peak_limit"),
    [
        (128, _R17B_128B_PEAK_BYTES),
        (8 * 1024 * 1024, 3 * 8 * 1024 * 1024),
        (64 * 1024 * 1024, 3 * 64 * 1024 * 1024),
    ],
)
def test_qwen_render_through_check_response_memory_peak(
    tmp_path: Path, answer_size: int, peak_limit: int
) -> None:
    text = _answer_text(answer_size)
    expected_answer = (text + "\n").encode("utf-8")
    expected_sha = hashlib.sha256(expected_answer).hexdigest()
    assert expected_sha.startswith(_PINNED_SHA256_PREFIXES[answer_size])

    peak_bytes, current_bytes, elapsed, exit_code, run_dir = _response_memory_peak(
        tmp_path, answer_size
    )

    assert elapsed < 5.0
    assert exit_code == 0
    assert peak_bytes <= peak_limit
    # Large buffers must be dropped before finish() runs.
    assert current_bytes < 256 * 1024

    stdout_hasher = hashlib.sha256()
    with (run_dir / "stdout.log").open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            stdout_hasher.update(chunk)
    assert stdout_hasher.hexdigest() == expected_sha

    result_doc = json.loads((run_dir / "result.json").read_text(encoding="utf-8"))
    evidence_doc = json.loads((run_dir / EVIDENCE_FILE).read_text(encoding="utf-8"))
    assert result_doc["output"]["stdout"] == {"bytes": answer_size, "sha256": expected_sha}
    assert evidence_doc["answerDigest"] == expected_sha
    assert evidence_doc["response"] == "valid"


@pytest.mark.parametrize("harness", ["qwen", "claude", "agy", "grok", "mcode"])
def test_inspect_response_structured_bounded_incremental_memory(harness: str) -> None:
    size = 8 * 1024 * 1024
    text = "x" * (size - 1)
    if harness in ("qwen", "claude"):
        raw = json.dumps([{"type": "result", "result": text, "model": "m1"}]).encode("utf-8")
    elif harness == "agy":
        raw = json.dumps({"status": "OK", "response": text, "model": "m1"}).encode("utf-8")
    elif harness == "grok":
        raw = json.dumps({"text": text, "model": "m1"}).encode("utf-8")
    else:
        raw = json.dumps({"status": "succeeded", "output": text, "model": "m1"}).encode("utf-8")
    answer = (text + "\n").encode("utf-8")
    del text

    tracemalloc.start()
    try:
        status, model, identity = inspect_response(harness, raw, answer, "m1")
        _cur, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert (status, model, identity) == ("valid", "m1", "match")
    assert peak < 1024 * 1024


@pytest.mark.parametrize("harness", ["codex", "opencode", "pi"])
def test_stream_parse_and_inspect_bounded_memory(harness: str) -> None:
    size = 4 * 1024 * 1024
    chunk_text = "z" * (size - 1)
    if harness == "codex":
        raw = (
            b'{"type":"turn.started","model":"m1"}\n'
            + json.dumps(
                {"type": "item.completed", "item": {"type": "agent_message", "text": chunk_text}}
            ).encode("utf-8")
            + b'\n{"type":"turn.completed","usage":{"input_tokens":3,"output_tokens":5}}\n'
        )
    elif harness == "opencode":
        raw = (
            b'{"type":"step_start"}\n'
            + json.dumps({"type": "text", "part": {"text": chunk_text}}).encode("utf-8")
            + b'\n{"type":"step_finish","part":{"modelID":"m1","tokens":{"input":3,"output":5}}}\n'
        )
    else:
        raw = (
            b'{"type":"agent_start"}\n'
            + json.dumps(
                {
                    "type": "message_end",
                    "message": {
                        "role": "assistant",
                        "model": "m1",
                        "content": [{"type": "text", "text": chunk_text}],
                    },
                }
            ).encode("utf-8")
            + b'\n{"type":"turn_end","usage":{"input":3,"output":5}}\n{"type":"agent_end"}\n'
        )
    del chunk_text

    tracemalloc.start()
    try:
        parsed = get_adapter(harness).parse_output(raw)
        _cur, parse_peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert len(parsed.answer) == size
    assert parsed.usage is not None
    assert parse_peak <= 2 * size

    tracemalloc.start()
    try:
        status, model, identity = inspect_response(harness, raw, parsed.answer, "m1")
        _cur, inspect_peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert (status, model, identity) == ("valid", "m1", "match")
    assert inspect_peak < 1024 * 1024


def test_large_escaped_strings_and_duplicate_keys_preserve_semantics() -> None:
    escaped_body = ('line\nwith "quotes" and 🚀 ' * 4000).strip()
    raw = json.dumps(
        [{"type": "result", "result": escaped_body, "model": "chosen"}],
        ensure_ascii=True,
    ).encode("utf-8")
    parsed = get_adapter("qwen").parse_output(raw)
    assert parsed.answer == (escaped_body + "\n").encode("utf-8")
    assert inspect_response("qwen", raw, parsed.answer, "chosen") == ("valid", "chosen", "match")
    assert inspect_response("qwen", raw, b"wrong\n", "chosen") == ("unparseable", "chosen", "match")

    big_key = "k" * 5000
    dup_raw = (
        f'[{{"type":"result","result":"{"a" * 70000}","{big_key}":1,"{big_key}":2}}]'
    ).encode()
    assert inspect_response("qwen", dup_raw, ("a" * 70000 + "\n").encode("utf-8"), "chosen") == (
        "unparseable",
        None,
        "unknown",
    )


def test_continuation_bytes_span_fails_promptly_and_matches_legacy_empty_answer() -> None:
    grok_raw = b'{"text":"' + (b"\x80" * 70000) + b'"}'
    qwen_raw = b'[{"type":"result","result":"' + (b"\x80" * 70000) + b'"}]'
    for harness, raw in (("grok", grok_raw), ("qwen", qwen_raw)):
        t0 = time.monotonic()
        with pytest.raises(ValueError):
            scan_json_with_spans(raw, 0, len(raw))
        assert time.monotonic() - t0 < 1.0
        assert inspect_response(harness, raw, b"", "m1") == ("unparseable", None, "unknown")
        assert get_adapter(harness).parse_output(raw).answer == b""

    # Small chunk sizes must still decode valid 4-byte UTF-8 characters without failing.
    assert "".join(iter_unescaped_str_chunks(b"\xf0\x9f\x98\x80ok", 0, 6, chunk_size=2)) == "😀ok"


@pytest.mark.parametrize("harness", ["codex", "opencode", "pi"])
def test_stream_jsonl_skips_unicode_blank_lines(harness: str) -> None:
    blanks = b"\xc2\xa0\n\xc2\x85\n\xef\xbb\xbf\n\xe2\x80\x83\n  \xc2\xa0\t\n"
    if harness == "codex":
        raw = (
            b'{"type":"turn.started","model":"m1"}\n'
            + blanks
            + b'{"type":"item.completed","item":{"type":"agent_message","text":"hi"}}\n'
            + blanks
            + b'{"type":"turn.completed","usage":{"input_tokens":3,"output_tokens":5}}\n'
        )
    elif harness == "opencode":
        raw = (
            b'{"type":"step_start"}\n'
            + blanks
            + b'{"type":"text","part":{"text":"hi"}}\n'
            + blanks
            + b'{"type":"step_finish","part":{"modelID":"m1","tokens":{"input":3,"output":5}}}\n'
        )
    else:
        raw = (
            b'{"type":"agent_start"}\n'
            + blanks
            + b'{"type":"message_end","message":{"role":"assistant","model":"m1","content":[{"type":"text","text":"hi"}]}}\n'
            + blanks
            + b'{"type":"turn_end","usage":{"input":3,"output_tokens":5}}\n'
            + b'{"type":"turn_end","usage":{"input":3,"output":5}}\n'
            + b'{"type":"agent_end"}\n'
        )
    parsed = get_adapter(harness).parse_output(raw)
    assert parsed.answer == b"hi\n"
    assert inspect_response(harness, raw, parsed.answer, "m1") == ("valid", "m1", "match")


def test_large_subtype_error_in_response_is_resolved() -> None:
    raw = json.dumps(
        [
            {
                "type": "result",
                "subtype": "error_" + ("x" * 5000),
                "result": "ok",
                "model": "m1",
                "pad": "p" * 70000,
            }
        ]
    ).encode("utf-8")
    assert inspect_response("qwen", raw, b"ok\n", "m1") == ("provider-error", "m1", "match")
