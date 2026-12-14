"""Tests for bounded output reads, tail reading, Unicode boundaries, and ENOSPC handling."""

from __future__ import annotations

import builtins
import contextlib
import errno
import hashlib
import io
import json
import os
import threading
import time
import uuid
from pathlib import Path
from typing import Any
from unittest import mock

import pytest

from pitwall.agents import dispatch
from pitwall.agents.harnesses import get_adapter
from pitwall.agents.process import ProcessResult
from pitwall.agents.result import (
    EVIDENCE_FILE,
    inspect_decision,
    validate_evidence,
    validate_result,
    verdict,
)
from pitwall.agents.run_store import RunStore


class _CaptureStdout(io.TextIOWrapper):
    """Text stdout wrapper exposing a BytesIO `.buffer` for _emit_sentinel."""

    def __init__(self) -> None:
        self._raw = io.BytesIO()
        super().__init__(self._raw, encoding="utf-8")

    def captured_bytes(self) -> bytes:
        self.flush()
        return self._raw.getvalue()


class _CountingFile:
    def __init__(self, wrapped: Any, path_obj: Path, on_read: Any) -> None:
        self._wrapped = wrapped
        self._path = path_obj
        self._on_read = on_read

    def read(self, *args: Any, **kwargs: Any) -> Any:
        data = self._wrapped.read(*args, **kwargs)
        if isinstance(data, (bytes, bytearray)):
            self._on_read(self._path, len(data))
        elif isinstance(data, str):
            self._on_read(self._path, len(data.encode("utf-8", errors="replace")))
        return data

    def readline(self, *args: Any, **kwargs: Any) -> Any:
        data = self._wrapped.readline(*args, **kwargs)
        if isinstance(data, (bytes, bytearray)):
            self._on_read(self._path, len(data))
        elif isinstance(data, str):
            self._on_read(self._path, len(data.encode("utf-8", errors="replace")))
        return data

    def __iter__(self) -> Any:
        for line in self._wrapped:
            if isinstance(line, (bytes, bytearray)):
                self._on_read(self._path, len(line))
            elif isinstance(line, str):
                self._on_read(self._path, len(line.encode("utf-8", errors="replace")))
            yield line

    def __getattr__(self, name: str) -> Any:
        return getattr(self._wrapped, name)

    def __enter__(self) -> _CountingFile:
        self._wrapped.__enter__()
        return self

    def __exit__(self, *args: Any) -> Any:
        return self._wrapped.__exit__(*args)


def _make_store(root: Path) -> RunStore:
    store = RunStore(root, "run")
    store.path.mkdir(parents=True, exist_ok=True)
    return store


def _install_fake_qwen(root: Path, payload_path: Path) -> tuple[Path, Path]:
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
    prompt.write_text("bounded output prompt\n", encoding="utf-8")
    return bin_dir, prompt


def _write_qwen_payload(path: Path, answer_size: int) -> bytes:
    assert answer_size >= 1
    text = "a" * (answer_size - 1)
    expected_answer = (text + "\n").encode("utf-8")
    raw_doc = json.dumps(
        [
            {
                "type": "result",
                "result": text,
                "usage": {"input_tokens": 10, "output_tokens": 20},
            }
        ]
    )
    path.write_text(raw_doc, encoding="utf-8")
    return expected_answer


def _run_counted_qwen_dispatch(
    tmp_path: Path, answer_size: int
) -> tuple[int, dict[str, int], dict[str, dict[str, int]], Path, bytes]:
    payload_path = tmp_path / "payload.jsonl"
    expected_answer = _write_qwen_payload(payload_path, answer_size)
    bin_dir, prompt = _install_fake_qwen(tmp_path, payload_path)

    dispatch_id = str(uuid.uuid4())
    env = {
        "HOME": str(tmp_path / "home"),
        "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
        "XDG_STATE_HOME": str(tmp_path / "state"),
        "PITWALL_AGENTS_LEDGER": str(tmp_path / "ledger" / "observations.jsonl"),
        "PITWALL_AGENTS_DISPATCH_ID": dispatch_id,
        "PITWALL_AGENTS_UNRESTRICTED": "1",
        "PITWALL_AGENTS_MANAGED_LAUNCH": "1",
        "FAKE_PAYLOAD": str(payload_path),
    }
    (tmp_path / "home").mkdir(parents=True, exist_ok=True)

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

    run_dir = run.store.path.resolve()
    bytes_by_phase: dict[str, int] = {
        "render_output": 0,
        "apply_soft_denial": 0,
        "check_response": 0,
        "finish": 0,
    }
    files_by_phase: dict[str, dict[str, int]] = {k: {} for k in bytes_by_phase}
    current_phase = ["render_output"]

    def record_read(path_obj: Path, nbytes: int) -> None:
        try:
            resolved = path_obj.resolve()
        except OSError:
            return
        if resolved.is_relative_to(run_dir) and nbytes > 0:
            phase = current_phase[0]
            bytes_by_phase[phase] += nbytes
            rel = str(resolved.relative_to(run_dir))
            files_by_phase[phase][rel] = files_by_phase[phase].get(rel, 0) + nbytes

    orig_path_open = Path.open
    orig_io_open = io.open

    def wrapped_path_open(self: Path, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        handle = orig_path_open(self, mode, *args, **kwargs)
        if ("r" in mode or "+" in mode) and not isinstance(handle, _CountingFile):
            return _CountingFile(handle, self, record_read)
        return handle

    def wrapped_io_open(file: Any, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        handle = orig_io_open(file, mode, *args, **kwargs)
        if isinstance(file, (str, Path)) and ("r" in mode or "+" in mode):
            return _CountingFile(handle, Path(file), record_read)
        return handle

    stdout_cap = _CaptureStdout()
    stderr_cap = io.StringIO()
    with (
        contextlib.redirect_stdout(stdout_cap),
        contextlib.redirect_stderr(stderr_cap),
        mock.patch.object(Path, "open", wrapped_path_open),
        mock.patch.object(io, "open", wrapped_io_open),
        mock.patch.object(builtins, "open", wrapped_io_open),
    ):
        current_phase[0] = "render_output"
        run.render_output()
        current_phase[0] = "apply_soft_denial"
        run.apply_soft_denial()
        current_phase[0] = "check_response"
        run.check_response()
        assert run._rendered_raw is None
        assert run._rendered_answer is None
        current_phase[0] = "finish"
        exit_code = run.finish()

    return exit_code, bytes_by_phase, files_by_phase, run.store.path, expected_answer


# ---- _read_tail tests -----------------------------------------------------


def test_read_tail_smaller_exact_larger_and_missing(tmp_path: Path) -> None:
    missing = tmp_path / "does-not-exist.log"
    assert dispatch._read_tail(missing, 64) == b""

    small = tmp_path / "small.log"
    small.write_bytes(b"abc")
    assert dispatch._read_tail(small, 64) == b"abc"

    empty = tmp_path / "empty.log"
    empty.write_bytes(b"")
    assert dispatch._read_tail(empty, 64) == b""

    exact = tmp_path / "exact.log"
    exact_payload = bytes(range(64))
    exact.write_bytes(exact_payload)
    assert dispatch._read_tail(exact, 64) == exact_payload

    larger = tmp_path / "larger.log"
    larger_payload = b"prefix-" + b"x" * 100 + b"-tail64"
    larger.write_bytes(larger_payload)
    assert dispatch._read_tail(larger, 64) == larger_payload[-64:]
    assert dispatch._read_tail(larger, 0) == b""

    directory = tmp_path / "a-dir"
    directory.mkdir()
    with pytest.raises(OSError):
        dispatch._read_tail(directory, 64)


# ---- soft-denial tail bounds & split UTF-8 --------------------------------


def test_soft_denial_fires_only_when_marker_is_in_last_64kib(tmp_path: Path) -> None:
    marker = b"Permission denied: HOST_CAPABILITY_UNAVAILABLE"
    filler = b"log line padding\n" * 6000  # > 100 KiB

    # Marker only before the last 64 KiB -> does not fire.
    early_store = _make_store(tmp_path / "early")
    early_store.artifact("stdout.log").write_bytes(b"ok\n")
    early_store.artifact("stderr.log").write_bytes(marker + b"\n" + filler)

    run_early = dispatch._LegacyDispatch.__new__(dispatch._LegacyDispatch)
    run_early.harness_id = "mcode"
    run_early.adapter = get_adapter("mcode")
    run_early.store = early_store
    run_early.soft_denial_reason = None
    run_early.process_result = ProcessResult(
        0, None, False, False, 5, 3, len(marker) + 1 + len(filler)
    )
    run_early.apply_soft_denial()
    assert run_early.soft_denial_reason is None
    assert run_early.process_result.exit_code == 0

    # Marker in the last 64 KiB -> fires.
    late_store = _make_store(tmp_path / "late")
    late_store.artifact("stdout.log").write_bytes(b"ok\n")
    late_store.artifact("stderr.log").write_bytes(filler + marker + b"\n")

    run_late = dispatch._LegacyDispatch.__new__(dispatch._LegacyDispatch)
    run_late.harness_id = "mcode"
    run_late.adapter = get_adapter("mcode")
    run_late.store = late_store
    run_late.soft_denial_reason = None
    run_late.process_result = ProcessResult(
        0, None, False, False, 5, 3, len(filler) + len(marker) + 1
    )
    run_late.apply_soft_denial()
    assert run_late.soft_denial_reason is not None
    assert "HOST_CAPABILITY_UNAVAILABLE" in run_late.soft_denial_reason
    assert run_late.process_result.exit_code == 77


def test_split_utf8_at_tail_boundary_does_not_raise(tmp_path: Path) -> None:
    tail_limit = dispatch._OUTPUT_TAIL_BYTES
    # Place a 4-byte UTF-8 sequence ("🚀" = f0 9f 9a 80) straddling the exact tail boundary
    # so the tail starts mid-codepoint with b"\x9f\x9a\x80".
    rocket = "🚀".encode()
    assert len(rocket) == 4
    suffix_after_split = b' rest of first line\n{"type":"agent_end","messages":[{"stopReason":"error","errorMessage":"denied"}]}\n'
    assert len(suffix_after_split) + 3 < tail_limit
    pad_after = b"y" * (tail_limit - 3 - len(suffix_after_split))
    tail_with_split = rocket + suffix_after_split + pad_after
    # Total bytes from rocket[1:] to end == 3 + len(suffix_after_split) + len(pad_after) == tail_limit.
    full_stderr = b"leading-prefix-" * 500 + tail_with_split
    assert len(full_stderr) > tail_limit

    extracted = dispatch._read_tail(tmp_path / "missing", tail_limit)
    assert extracted == b""

    pi_store = _make_store(tmp_path / "pi-run")
    pi_store.artifact("stdout.log").write_bytes(b"ok\n")
    pi_store.artifact("stderr.log").write_bytes(full_stderr)
    raw_tail = dispatch._read_tail(pi_store.artifact("stderr.log"), tail_limit)
    assert raw_tail[:3] == rocket[1:]
    with pytest.raises(UnicodeDecodeError):
        raw_tail.decode("utf-8")

    run_pi = dispatch._LegacyDispatch.__new__(dispatch._LegacyDispatch)
    run_pi.harness_id = "pi"
    run_pi.adapter = get_adapter("pi")
    run_pi.store = pi_store
    run_pi.soft_denial_reason = None
    run_pi.process_result = ProcessResult(0, None, False, False, 5, 3, len(full_stderr))
    run_pi.apply_soft_denial()
    assert run_pi.soft_denial_reason is not None
    assert "denied" in run_pi.soft_denial_reason
    assert run_pi.process_result.exit_code == 77

    # Also confirm a split multibyte boundary in a non-denial bytes detector (hermes) and large stdout.
    hermes_store = _make_store(tmp_path / "hermes-run")
    large_stdout = b"z" * 5000 + rocket + b"z" * (tail_limit - 3)
    hermes_store.artifact("stdout.log").write_bytes(large_stdout)
    hermes_store.artifact("stderr.log").write_bytes(
        b"prefix-" + rocket + b"x" * (tail_limit - 3 - 4) + b"\nok\n"
    )
    run_hermes = dispatch._LegacyDispatch.__new__(dispatch._LegacyDispatch)
    run_hermes.harness_id = "hermes"
    run_hermes.adapter = get_adapter("hermes")
    run_hermes.store = hermes_store
    run_hermes.soft_denial_reason = None
    run_hermes.process_result = ProcessResult(
        0,
        None,
        False,
        False,
        5,
        len(large_stdout),
        hermes_store.artifact("stderr.log").stat().st_size,
    )
    run_hermes.apply_soft_denial()
    assert run_hermes.soft_denial_reason is None
    assert run_hermes.process_result.exit_code == 0


# ---- end-to-end bounded reads: 128 B, 8 MiB, 64 MiB -----------------------


@pytest.mark.parametrize("answer_size", [128, 8 * 1024 * 1024])
def test_qwen_end_to_end_128b_and_8mib_bounded_reads(tmp_path: Path, answer_size: int) -> None:
    exit_code, bytes_by_phase, _files, run_dir, expected_answer = _run_counted_qwen_dispatch(
        tmp_path, answer_size
    )
    assert exit_code == 0
    stdout_bytes = (run_dir / "stdout.log").read_bytes()
    assert stdout_bytes == expected_answer

    expected_sha = hashlib.sha256(expected_answer).hexdigest()
    result_doc = json.loads((run_dir / "result.json").read_text(encoding="utf-8"))
    evidence_doc = json.loads((run_dir / EVIDENCE_FILE).read_text(encoding="utf-8"))
    validate_result(result_doc)
    validate_evidence(result_doc, evidence_doc)

    assert result_doc["output"]["stdout"] == {"bytes": answer_size, "sha256": expected_sha}
    assert evidence_doc["answerDigest"] == expected_sha
    assert evidence_doc["response"] == "valid"

    # apply_soft_denial reads at most 3 * 64 KiB and check_response reads 0 bytes in JSON mode.
    assert bytes_by_phase["apply_soft_denial"] <= 3 * dispatch._OUTPUT_TAIL_BYTES
    assert bytes_by_phase["check_response"] == 0


def test_qwen_end_to_end_64mib_bounded_reads(tmp_path: Path) -> None:
    # Measured ~1.1 s on local host (< 5 s threshold), so kept unmarked for CI's fast lane.
    t0 = time.monotonic()
    exit_code, bytes_by_phase, _files, run_dir, expected_answer = _run_counted_qwen_dispatch(
        tmp_path, 64 * 1024 * 1024
    )
    elapsed = time.monotonic() - t0
    assert elapsed < 10.0
    assert exit_code == 0

    stdout_path = run_dir / "stdout.log"
    assert stdout_path.stat().st_size == 64 * 1024 * 1024
    hasher = hashlib.sha256()
    with stdout_path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            hasher.update(chunk)
    expected_sha = hashlib.sha256(expected_answer).hexdigest()
    assert hasher.hexdigest() == expected_sha

    result_doc = json.loads((run_dir / "result.json").read_text(encoding="utf-8"))
    evidence_doc = json.loads((run_dir / EVIDENCE_FILE).read_text(encoding="utf-8"))
    assert result_doc["output"]["stdout"] == {"bytes": 64 * 1024 * 1024, "sha256": expected_sha}
    assert evidence_doc["answerDigest"] == expected_sha
    assert bytes_by_phase["apply_soft_denial"] <= 3 * dispatch._OUTPUT_TAIL_BYTES
    assert bytes_by_phase["check_response"] == 0
    total_reads = sum(bytes_by_phase.values())
    # Only render_output reads raw once (~64 MiB) and finish streams stdout.log once (64 MiB).
    assert total_reads < 130 * 1024 * 1024


def test_text_mode_reads_stdout_once_in_check_response(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_kimi = bin_dir / "kimi"
    payload = b"text-answer-" * 10_000 + b"\n"  # ~120 KiB > 64 KiB
    payload_file = tmp_path / "text_payload.bin"
    payload_file.write_bytes(payload)
    fake_kimi.write_text(
        "#!/usr/bin/env python3\n"
        "import os, shutil, sys\n"
        "with open(os.environ['FAKE_TEXT_PAYLOAD'], 'rb') as src:\n"
        "    shutil.copyfileobj(src, sys.stdout.buffer)\n",
        encoding="utf-8",
    )
    fake_kimi.chmod(0o755)
    prompt = tmp_path / "prompt.md"
    prompt.write_text("hello text\n", encoding="utf-8")
    (tmp_path / "home").mkdir()

    env = {
        "HOME": str(tmp_path / "home"),
        "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
        "XDG_STATE_HOME": str(tmp_path / "state"),
        "PITWALL_AGENTS_LEDGER": str(tmp_path / "ledger" / "observations.jsonl"),
        "PITWALL_AGENTS_DISPATCH_ID": str(uuid.uuid4()),
        "PITWALL_AGENTS_UNRESTRICTED": "1",
        "PITWALL_AGENTS_MANAGED_LAUNCH": "1",
        "FAKE_TEXT_PAYLOAD": str(payload_file),
    }

    run = dispatch._LegacyDispatch(
        "kimi",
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

    run_dir = run.store.path.resolve()
    reads_by_phase: dict[str, dict[str, int]] = {
        "render_output": {},
        "apply_soft_denial": {},
        "check_response": {},
    }
    phase = ["render_output"]

    def record_read(path_obj: Path, nbytes: int) -> None:
        try:
            resolved = path_obj.resolve()
        except OSError:
            return
        if resolved.is_relative_to(run_dir) and nbytes > 0 and phase[0] in reads_by_phase:
            rel = str(resolved.relative_to(run_dir))
            reads_by_phase[phase[0]][rel] = reads_by_phase[phase[0]].get(rel, 0) + nbytes

    orig_path_open = Path.open
    orig_io_open = io.open

    def wrapped_path_open(self: Path, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        handle = orig_path_open(self, mode, *args, **kwargs)
        if ("r" in mode or "+" in mode) and not isinstance(handle, _CountingFile):
            return _CountingFile(handle, self, record_read)
        return handle

    def wrapped_io_open(file: Any, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        handle = orig_io_open(file, mode, *args, **kwargs)
        if isinstance(file, (str, Path)) and ("r" in mode or "+" in mode):
            return _CountingFile(handle, Path(file), record_read)
        return handle

    with (
        contextlib.redirect_stdout(_CaptureStdout()),
        contextlib.redirect_stderr(io.StringIO()),
        mock.patch.object(Path, "open", wrapped_path_open),
        mock.patch.object(io, "open", wrapped_io_open),
        mock.patch.object(builtins, "open", wrapped_io_open),
    ):
        phase[0] = "render_output"
        run.render_output()
        phase[0] = "apply_soft_denial"
        run.apply_soft_denial()
        phase[0] = "check_response"
        run.check_response()
        phase[0] = "finish"
        exit_code = run.finish()

    assert exit_code == 0
    assert reads_by_phase["render_output"] == {}
    assert reads_by_phase["apply_soft_denial"] == {"stdout.log": dispatch._OUTPUT_TAIL_BYTES}
    assert reads_by_phase["check_response"] == {"stdout.log": len(payload)}


# ---- ENOSPC on stdout.log write -------------------------------------------


def test_enospc_on_stdout_write_fails_visibly_and_preserves_raw(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload_path = tmp_path / "payload.jsonl"
    _write_qwen_payload(payload_path, 256)
    expected_raw = payload_path.read_bytes()
    bin_dir, prompt = _install_fake_qwen(tmp_path, payload_path)
    (tmp_path / "home").mkdir(parents=True, exist_ok=True)

    dispatch_id = str(uuid.uuid4())
    env = {
        "HOME": str(tmp_path / "home"),
        "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
        "XDG_STATE_HOME": str(tmp_path / "state"),
        "PITWALL_AGENTS_LEDGER": str(tmp_path / "ledger" / "observations.jsonl"),
        "PITWALL_AGENTS_DISPATCH_ID": dispatch_id,
        "PITWALL_AGENTS_UNRESTRICTED": "1",
        "FAKE_PAYLOAD": str(payload_path),
    }

    orig_write_bytes = RunStore.write_bytes

    def failing_write_bytes(self: RunStore, name: str, value: bytes) -> None:
        if name == "stdout.log":
            raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
        orig_write_bytes(self, name, value)

    monkeypatch.setattr(RunStore, "write_bytes", failing_write_bytes)

    stdout_cap = _CaptureStdout()
    stderr_cap = io.StringIO()
    with contextlib.redirect_stdout(stdout_cap), contextlib.redirect_stderr(stderr_cap):
        exit_code = dispatch.dispatch_legacy("qwen", [str(prompt)], environ=env)

    assert exit_code != 0
    assert exit_code == 74
    captured_stdout = stdout_cap.captured_bytes()
    assert captured_stdout == b"\nSHIM-DONE exit=74\n"
    assert "cannot write stdout.log" in stderr_cap.getvalue()

    run_dir = tmp_path / "state" / "pitwall" / "agents" / "runs" / dispatch_id
    assert (run_dir / "harness-output.jsonl").read_bytes() == expected_raw
    assert (run_dir / "stdout.log").read_bytes() == b""

    run_doc = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
    result_doc = json.loads((run_dir / "result.json").read_text(encoding="utf-8"))
    evidence_doc = json.loads((run_dir / EVIDENCE_FILE).read_text(encoding="utf-8"))

    assert run_doc["state"] == "failed"
    assert result_doc["status"] == "failed"
    assert result_doc["outcome"] == "error"
    assert result_doc["exitCode"] == 74
    assert result_doc["output"]["stdout"]["bytes"] == 0
    assert evidence_doc["answerDigest"] is None
    assert evidence_doc["response"] == "unparseable"
    assert verdict(result_doc, evidence_doc) == "failed"
    assert inspect_decision(run_dir) == "failed"


def test_agy_error_diagnostic_resolves_large_error_span(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    long_error = "E" * 5000
    raw = json.dumps(
        {
            "status": "ERROR",
            "error": long_error,
            "response": "hidden",
            "pad": "p" * 70000,
        }
    ).encode("utf-8")
    parsed = get_adapter("agy").parse_output(raw)
    assert parsed.answer == b""
    assert parsed.diagnostic is not None
    assert long_error in parsed.diagnostic
    assert "__PW" not in parsed.diagnostic

    nested_raw = json.dumps(
        {
            "status": "ERROR",
            "error": {"message": long_error},
            "pad": "p" * 70000,
        }
    ).encode("utf-8")
    nested_parsed = get_adapter("agy").parse_output(nested_raw)
    assert nested_parsed.answer == b""
    assert nested_parsed.diagnostic is not None
    assert long_error in nested_parsed.diagnostic
    assert "__PW" not in nested_parsed.diagnostic

    # End-to-end render_output records the resolved diagnostic in stderr.log.
    payload_path = tmp_path / "agy_error.json"
    payload_path.write_bytes(raw)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    fake_agy = bin_dir / "agy"
    fake_agy.write_text(
        "#!/usr/bin/env python3\n"
        "import os, shutil, sys\n"
        "with open(os.environ['FAKE_PAYLOAD'], 'rb') as src:\n"
        "    shutil.copyfileobj(src, sys.stdout.buffer)\n",
        encoding="utf-8",
    )
    fake_agy.chmod(0o755)
    prompt = tmp_path / "prompt.md"
    prompt.write_text("agy error prompt\n", encoding="utf-8")
    (tmp_path / "home").mkdir(parents=True, exist_ok=True)
    dispatch_id = str(uuid.uuid4())
    env = {
        "HOME": str(tmp_path / "home"),
        "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
        "XDG_STATE_HOME": str(tmp_path / "state"),
        "PITWALL_AGENTS_LEDGER": str(tmp_path / "ledger" / "observations.jsonl"),
        "PITWALL_AGENTS_DISPATCH_ID": dispatch_id,
        "PITWALL_AGENTS_UNRESTRICTED": "1",
        "PITWALL_AGENTS_MANAGED_LAUNCH": "1",
        "FAKE_PAYLOAD": str(payload_path),
    }
    monkeypatch.setenv("PATH", env["PATH"])
    stdout_cap = _CaptureStdout()
    stderr_cap = io.StringIO()
    with contextlib.redirect_stdout(stdout_cap), contextlib.redirect_stderr(stderr_cap):
        exit_code = dispatch.dispatch_legacy("agy", [str(prompt)], environ=env)
    assert exit_code != 0
    run_dir = tmp_path / "state" / "pitwall" / "agents" / "runs" / dispatch_id
    stderr_text = (run_dir / "stderr.log").read_text(encoding="utf-8")
    assert long_error in stderr_text
    assert "__PW" not in stderr_text
    assert "__PW" not in stderr_cap.getvalue()
