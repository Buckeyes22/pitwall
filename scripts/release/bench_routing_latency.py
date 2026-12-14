"""Paired baseline/candidate latency benchmark for Agent Routing.

On a controlled run, a candidate is a regression on a path and condition when it
has more timeouts or noncompletions than the baseline, when it completed no
samples, or when its median rises by more than 10% or its p95 by more than 15%.
An uncontrolled run is diagnostic-only. ``main`` exits 1 when any controlled
gate is a regression and 0 otherwise."""

from __future__ import annotations

import argparse
import contextlib
import contextvars
import hashlib
import json
import locale
import os
import platform
import queue
import re
import resource
import select
import shutil
import signal
import socket
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, Any

ROOT = Path(__file__).resolve().parents[2]
VALID_PATHS = ("direct", "group", "managed", "workflow", "queue")
VALID_CONDITIONS = ("warm", "cold")
DEFAULT_TIMEOUT_SECONDS = 60.0
DEFAULT_PAIRS = 30
# perf_counter_ns taken when child exit is observed, before stderr/classification.
_child_exit_ns: contextvars.ContextVar[int | None] = contextvars.ContextVar(
    "bench_child_exit_ns", default=None
)


class SetupError(RuntimeError):
    """Raised when wheel installation or benchmark setup fails."""


@dataclass(frozen=True, slots=True)
class BuildEnv:
    """Isolated venv, HOME, fake harness, and metadata for one wheel build."""

    label: str
    wheel: Path
    sha256: str
    root: Path
    home: Path
    venv: Path
    fake_bin: Path
    workdir: Path
    repo: Path
    queue_repo: Path
    prompt_file: Path
    workflow_file: Path
    queue_file: Path
    pitwall_pkg_dir: Path
    cli: Path
    python: Path
    env: dict[str, str]
    runs_dir: Path
    queues_dir: Path
    version: str
    build_revision: str


def pair_order(i: int) -> tuple[str, str]:
    """Return execution order for pair *i*: baseline-first on even, candidate-first on odd."""
    if i < 0:
        raise ValueError(f"pair index must be non-negative, got {i}")
    return ("baseline", "candidate") if i % 2 == 0 else ("candidate", "baseline")


def median(values: Sequence[float]) -> float | None:
    """Return the sample median, or None when *values* is empty."""
    if not values:
        return None
    ordered = sorted(float(value) for value in values)
    count = len(ordered)
    mid = count // 2
    if count % 2 == 1:
        return ordered[mid]
    return (ordered[mid - 1] + ordered[mid]) / 2.0


def p95(values: Sequence[float]) -> float | None:
    """Return the 95th percentile using nearest-rank, or None when *values* is empty."""
    if not values:
        return None
    ordered = sorted(float(value) for value in values)
    count = len(ordered)
    index = (95 * count + 99) // 100 - 1
    return ordered[index]


def outliers(values: Sequence[float]) -> list[int]:
    """Return 0-based indices of values strictly above Q3 + 3 * IQR (never removing values)."""
    if len(values) < 2:
        return []
    ordered = sorted(float(value) for value in values)
    q1, _q2, q3 = statistics.quantiles(ordered, n=4)
    iqr = q3 - q1
    threshold = q3 + 3.0 * iqr
    return [index for index, value in enumerate(values) if float(value) > threshold]


def summarize(samples: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Summarize samples for one path, condition, and build without dropping failures."""
    timeouts = 0
    noncompletion = 0
    completed_items: list[tuple[int, float]] = []
    for index, sample in enumerate(samples):
        status = sample.get("status")
        if status == "timeout":
            timeouts += 1
        elif status == "noncompletion":
            noncompletion += 1
        elif status == "completed":
            completed_items.append((index, float(sample["externalMs"])))
        else:
            raise ValueError(f"unknown sample status {status!r} at index {index}")

    completed_values = [value for _, value in completed_items]
    outlier_positions = outliers(completed_values)
    outlier_indices = [completed_items[pos][0] for pos in outlier_positions]
    return {
        "n": len(samples),
        "completed": len(completed_values),
        "timeouts": timeouts,
        "noncompletion": noncompletion,
        "median": median(completed_values),
        "p95": p95(completed_values),
        "min": min(completed_values) if completed_values else None,
        "max": max(completed_values) if completed_values else None,
        "outliers": outlier_indices,
    }


def gate(
    median_ratio: float | None,
    p95_ratio: float | None,
    *,
    controlled: bool = True,
    baseline_timeouts: int = 0,
    candidate_timeouts: int = 0,
    baseline_noncompletion: int = 0,
    candidate_noncompletion: int = 0,
    candidate_completed: int | None = None,
) -> str:
    """Evaluate the regression gate for one path and condition.

    Uncontrolled runs are diagnostic-only. On a controlled run, more candidate
    timeouts or noncompletions than the baseline, or no completed candidate
    samples, is a regression. Otherwise a median ratio above 1.10 or a p95
    ratio above 1.15 is a regression. Missing ratios without those completion
    signals stay diagnostic-only.
    """
    if not controlled:
        return "diagnostic-only"
    if (
        candidate_timeouts > baseline_timeouts
        or candidate_noncompletion > baseline_noncompletion
        or candidate_completed == 0
    ):
        return "regression"
    if median_ratio is None or p95_ratio is None:
        return "diagnostic-only"
    if median_ratio > 1.10 or p95_ratio > 1.15:
        return "regression"
    return "pass"


def evaluate_control(
    load_before: Sequence[float],
    load_after: Sequence[float],
    logical_cpus: int | None,
) -> tuple[bool, str | None]:
    """Return whether the run was controlled based on 1-minute load average <= 25% of CPUs."""
    if logical_cpus is None or logical_cpus <= 0:
        return False, "logical CPU count is unavailable"
    threshold = 0.25 * logical_cpus
    before_1m = float(load_before[0])
    after_1m = float(load_after[0])
    if before_1m > threshold or after_1m > threshold:
        return (
            False,
            f"1-minute load average exceeded 25% of {logical_cpus} logical CPUs "
            f"(threshold {threshold:.2f}: before={before_1m:.2f}, after={after_1m:.2f})",
        )
    return True, None


def _ratio(numerator: float | None, denominator: float | None) -> float | None:
    if numerator is None or denominator is None or denominator <= 0.0:
        return None
    return numerator / denominator


def summarize_condition(
    pairs: Sequence[Mapping[str, Any]],
    *,
    controlled: bool,
) -> dict[str, Any]:
    """Compute per-build summaries, ratios, paired diff median, and gate for one path+condition."""
    baseline_samples = [pair["baseline"] for pair in pairs]
    candidate_samples = [pair["candidate"] for pair in pairs]
    base_summary = summarize(baseline_samples)
    cand_summary = summarize(candidate_samples)

    median_ratio = _ratio(cand_summary["median"], base_summary["median"])
    p95_ratio = _ratio(cand_summary["p95"], base_summary["p95"])

    paired_diffs = [
        float(pair["candidate"]["externalMs"]) - float(pair["baseline"]["externalMs"])
        for pair in pairs
        if pair["baseline"].get("status") == "completed"
        and pair["candidate"].get("status") == "completed"
    ]
    paired_diff_median = median(paired_diffs)
    verdict = gate(
        median_ratio,
        p95_ratio,
        controlled=controlled,
        baseline_timeouts=int(base_summary["timeouts"]),
        candidate_timeouts=int(cand_summary["timeouts"]),
        baseline_noncompletion=int(base_summary["noncompletion"]),
        candidate_noncompletion=int(cand_summary["noncompletion"]),
        candidate_completed=int(cand_summary["completed"]),
    )

    timings = [
        pair["candidate"]["timing"]
        for pair in pairs
        if isinstance(pair["candidate"].get("timing"), Mapping)
    ]
    candidate_timing: dict[str, Any] | None = None
    if timings:
        e2e_vals = [float(item["endToEndMs"]) for item in timings]
        startup_vals = [
            float(item["cliStartup"]) for item in timings if item.get("cliStartup") is not None
        ]
        uncaptured_vals = [float(item["uncapturedMs"]) for item in timings]
        candidate_timing = {
            "n": len(timings),
            "endToEndMedianMs": median(e2e_vals),
            "endToEndP95Ms": p95(e2e_vals),
            "cliStartupMedianMs": median(startup_vals),
            "uncapturedMedianMs": median(uncaptured_vals),
            "uncapturedP95Ms": p95(uncaptured_vals),
        }

    return {
        "baseline": base_summary,
        "candidate": cand_summary,
        "medianRatio": median_ratio,
        "p95Ratio": p95_ratio,
        "pairedDiffMedian": paired_diff_median,
        "gate": verdict,
        "candidateTiming": candidate_timing,
        "samples": list(pairs),
    }


def _fmt_ms(value: float | None) -> str:
    return "N/A" if value is None else f"{value:.2f}"


def _fmt_ratio(value: float | None) -> str:
    return "N/A" if value is None else f"{value:.3f}"


def render_markdown(report: Mapping[str, Any]) -> str:
    """Render the benchmark report as Markdown with one table per condition."""
    env = report["environment"]
    base = env["baseline"]
    cand = env["candidate"]
    lines = [
        "# Agent Routing Latency Benchmark",
        "",
        f"- **Generated at:** {report.get('generatedAt', 'unknown')}",
        f"- **Host:** {env['hostname']} ({env['platform']})",
        f"- **CPU / Memory:** {env['cpuModel']} ({env['logicalCpus']} logical CPUs), "
        f"{_format_memory(env.get('totalMemoryBytes'))}",
        f"- **Load average (1m/5m/15m):** before={env['loadAvgBefore']}, after={env['loadAvgAfter']}",
        f"- **Controlled:** {env['controlled']}"
        + (f" ({env['controlReason']})" if env.get("controlReason") else ""),
        "- **Gate:** On a controlled run, more candidate timeouts or noncompletions "
        "than the baseline, no completed candidate samples, a median ratio above 1.10, "
        "or a p95 ratio above 1.15 is a regression. An uncontrolled run is diagnostic-only.",
        f"- **Toolchain:** Python {env['pythonVersion']}, {env['uvVersion']}",
        f"- **Baseline:** `{Path(base['wheel']).name}` (version `{base['version']}`, "
        f"rev `{base['buildRevision']}`, sha256 `{base['sha256'][:12]}...`)",
        f"- **Candidate:** `{Path(cand['wheel']).name}` (version `{cand['version']}`, "
        f"rev `{cand['buildRevision']}`, sha256 `{cand['sha256'][:12]}...`)",
        "",
    ]

    conditions = report["config"]["conditions"]
    paths = report["paths"]
    not_applicable: list[tuple[str, str]] = [
        (str(entry["path"]), str(entry.get("reason") or "not applicable"))
        for entry in paths
        if not entry.get("applicable", True)
    ]

    for condition in conditions:
        lines.extend(
            [
                f"## Condition: {condition}",
                "",
                "| Path | Base n | Cand n | Base median (ms) | Cand median (ms) | Median ratio "
                "| Base p95 (ms) | Cand p95 (ms) | p95 ratio | Paired diff (ms) "
                "| Base to/nc | Cand to/nc | Gate |",
                "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |",
            ]
        )
        for entry in paths:
            path_name = str(entry["path"])
            if not entry.get("applicable", True):
                reason = str(entry.get("reason") or "not applicable").replace("|", "\\|")
                lines.append(
                    f"| {path_name} | 0 | 0 | N/A | N/A | N/A | N/A | N/A | N/A | N/A "
                    f"| 0/0 | 0/0 | not applicable: {reason} |"
                )
                continue
            cond = entry["conditions"][condition]
            b_sum = cond["baseline"]
            c_sum = cond["candidate"]
            lines.append(
                "| "
                + " | ".join(
                    [
                        path_name,
                        str(b_sum["n"]),
                        str(c_sum["n"]),
                        _fmt_ms(b_sum["median"]),
                        _fmt_ms(c_sum["median"]),
                        _fmt_ratio(cond["medianRatio"]),
                        _fmt_ms(b_sum["p95"]),
                        _fmt_ms(c_sum["p95"]),
                        _fmt_ratio(cond["p95Ratio"]),
                        _fmt_ms(cond["pairedDiffMedian"]),
                        f"{b_sum['timeouts']}/{b_sum['noncompletion']}",
                        f"{c_sum['timeouts']}/{c_sum['noncompletion']}",
                        str(cond["gate"]),
                    ]
                )
                + " |"
            )
        lines.append("")

    if not_applicable:
        lines.extend(["## Not applicable paths", ""])
        for path_name, reason in not_applicable:
            lines.append(f"- `{path_name}`: {reason}")
        lines.append("")

    return "\n".join(lines)


def _format_memory(total_bytes: int | None) -> str:
    if total_bytes is None:
        return "unknown memory"
    gib = total_bytes / (1024**3)
    return f"{gib:.2f} GiB"


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _cpu_model() -> str:
    cpuinfo = Path("/proc/cpuinfo")
    if cpuinfo.is_file():
        for line in cpuinfo.read_text(encoding="utf-8", errors="replace").splitlines():
            match = re.match(r"^\s*model name\s*:\s*(.+)$", line)
            if match:
                return match.group(1).strip()
    return platform.processor() or "unknown"


def _total_memory_bytes() -> int | None:
    meminfo = Path("/proc/meminfo")
    if meminfo.is_file():
        for line in meminfo.read_text(encoding="utf-8", errors="replace").splitlines():
            match = re.match(r"^\s*MemTotal:\s*(\d+)\s*kB\s*$", line)
            if match:
                return int(match.group(1)) * 1024
    try:
        page_size = os.sysconf("SC_PAGE_SIZE")
        phys_pages = os.sysconf("SC_PHYS_PAGES")
        if page_size > 0 and phys_pages > 0:
            return int(page_size) * int(phys_pages)
    except OSError, ValueError:
        pass
    return None


def _run_checked(
    args: Sequence[str], *, cwd: Path, env: Mapping[str, str], timeout: float = 120.0
) -> str:
    try:
        result = subprocess.run(
            list(args),
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=True,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        detail = ""
        if isinstance(exc, subprocess.CalledProcessError) and exc.stderr:
            detail = f": {exc.stderr.strip()}"
        raise SetupError(f"command {' '.join(args)} failed{detail}") from exc
    return result.stdout.strip()


def _write_fake_qwen(fake_bin: Path, venv_python: Path) -> None:
    fake_bin.mkdir(parents=True, exist_ok=True)
    target = fake_bin / "qwen"
    target.write_text(
        f"#!{venv_python}\n"
        "from __future__ import annotations\n"
        "import os\n"
        "import sys\n\n"
        "def main() -> int:\n"
        "    args = sys.argv[1:]\n"
        '    if len(args) >= 2 and args[0] == "run" and args[1] == "--help":\n'
        '        sys.stdout.write(os.environ.get("FAKE_HELP", ""))\n'
        "        return 0\n"
        '    sys.stdout.write(\'[{"type":"result","result":"ok"}]\\n\')\n'
        "    return 0\n\n"
        'if __name__ == "__main__":\n'
        "    raise SystemExit(main())\n",
        encoding="utf-8",
    )
    target.chmod(0o755)


def _write_profiles_toml(home: Path) -> None:
    config_file = home / ".config" / "pitwall" / "pitwall.toml"
    config_file.parent.mkdir(parents=True, exist_ok=True)
    config_file.write_text(
        "[agents.profiles.defaults]\n"
        'endpointHarness = "qwen"\n'
        'harness = "opencode"\n\n'
        "[agents.profiles.endpoints.ea]\n"
        'apiKeyEnv = "ROUTE_A_KEY"\n'
        'baseUrl = "http://gpu-1:8000/v1"\n\n'
        "[agents.profiles.endpoints.eb]\n"
        'apiKeyEnv = "ROUTE_B_KEY"\n'
        'baseUrl = "http://gpu-2:8000/v1"\n\n'
        "[agents.profiles.models.a]\n"
        'endpoint = "ea"\n'
        'model = "meta-models/Muse-Glimmer-30B"\n\n'
        "[agents.profiles.models.b]\n"
        'endpoint = "eb"\n'
        'model = "meta-models/Muse-Glimmer-30B"\n\n'
        "[agents.profiles.groups.bench-group]\n"
        'members = ["a", "b"]\n',
        encoding="utf-8",
    )


def _init_git_repo(repo: Path, env: Mapping[str, str]) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _run_checked(["git", "init", "-q", str(repo)], cwd=repo, env=env)
    _run_checked(
        ["git", "-C", str(repo), "config", "user.email", "bench@example.com"], cwd=repo, env=env
    )
    _run_checked(["git", "-C", str(repo), "config", "user.name", "Bench"], cwd=repo, env=env)
    (repo / "seed.txt").write_text("seed\n", encoding="utf-8")
    _run_checked(["git", "-C", str(repo), "add", "seed.txt"], cwd=repo, env=env)
    _run_checked(["git", "-C", str(repo), "commit", "-qm", "seed"], cwd=repo, env=env)


def _init_workflow_repo(repo: Path, workflow_file: Path, env: Mapping[str, str]) -> None:
    _init_git_repo(repo, env)
    workflow_doc = {
        "schemaVersion": 1,
        "name": "bench-workflow",
        "tasks": {
            "one": {
                "route": {"provider": "qwen", "model": "qwen-x"},
                "mode": "read",
                "prompt": {"text": "bench prompt"},
            }
        },
    }
    workflow_file.write_text(json.dumps(workflow_doc), encoding="utf-8")


def _init_queue_repo(queue_repo: Path, queue_file: Path, env: Mapping[str, str]) -> None:
    _init_git_repo(queue_repo, env)
    queue_doc = [
        {
            "title": "bench queue task",
            "brief": "bench prompt",
            "route": {"provider": "qwen", "model": "qwen-x"},
            "mode": "read",
        }
    ]
    queue_file.write_text(json.dumps(queue_doc), encoding="utf-8")


def setup_build(label: str, wheel: Path, temp_root: Path) -> BuildEnv:
    """Install *wheel* into an isolated venv + HOME and verify doctor metadata."""
    resolved_wheel = wheel.resolve()
    if not resolved_wheel.is_file():
        raise SetupError(f"{label} wheel not found: {wheel}")
    sha256 = _sha256_file(resolved_wheel)

    build_root = temp_root / label
    home = build_root / "home"
    venv = build_root / "venv"
    fake_bin = build_root / "bin"
    workdir = build_root / "workdir"
    repo = build_root / "repo"
    queue_repo = build_root / "queue_repo"
    home.mkdir(parents=True)
    workdir.mkdir(parents=True)

    binary = venv / "bin"
    venv_python = binary / "python"
    cli = binary / "pitwall"

    build_env = {**os.environ, "UV_PROJECT_ENVIRONMENT": str(venv)}
    build_env.pop("VIRTUAL_ENV", None)
    _run_checked(
        [
            "uv",
            "sync",
            "--offline",
            "--quiet",
            "--frozen",
            "--no-install-project",
            "--no-dev",
            "--python",
            sys.executable,
        ],
        cwd=ROOT,
        env=build_env,
    )
    _run_checked(
        [
            "uv",
            "pip",
            "install",
            "--offline",
            "--python",
            str(venv_python),
            "--no-deps",
            str(resolved_wheel),
        ],
        cwd=build_root,
        env=build_env,
    )
    _run_checked(
        ["uv", "pip", "check", "--offline", "--python", str(venv_python)],
        cwd=build_root,
        env=build_env,
    )

    git_path = shutil.which("git")
    if not git_path:
        raise SetupError("required command 'git' not found on PATH")
    path_parts = [str(fake_bin), str(binary), "/usr/bin", "/bin"]
    git_dir = str(Path(git_path).resolve().parent)
    if git_dir not in path_parts:
        path_parts.append(git_dir)
    env = {
        "HOME": str(home),
        "PATH": ":".join(path_parts),
        "ROUTE_A_KEY": "sk-a",
        "ROUTE_B_KEY": "sk-b",
    }

    version = _run_checked([str(cli), "--version"], cwd=workdir, env=env)
    doctor_raw = _run_checked(
        [str(cli), "agents", "doctor", "--installation-only", "--json"],
        cwd=workdir,
        env=env,
    )
    try:
        report = json.loads(doctor_raw)
    except json.JSONDecodeError as exc:
        raise SetupError(f"{label} doctor output is not valid JSON: {exc}") from exc
    build_check = next(
        (check for check in report.get("checks", []) if check.get("id") == "runtime.build"),
        None,
    )
    if build_check is None or build_check.get("status") != "PASS":
        raise SetupError(f"{label} installation doctor check failed: {build_check}")
    if (
        not report.get("modes", {}).get("installationOnly")
        or report.get("modes", {}).get("sourceMode")
        or report.get("summary", {}).get("fail")
    ):
        raise SetupError(f"{label} unexpected doctor summary: {report.get('summary')}")
    build_revision = str(build_check.get("details", {}).get("buildRevision") or "unknown")

    pkg_dir_raw = _run_checked(
        [
            str(venv_python),
            "-c",
            "import pathlib, pitwall; print(pathlib.Path(pitwall.__file__).resolve().parent)",
        ],
        cwd=workdir,
        env=env,
    )
    pitwall_pkg_dir = Path(pkg_dir_raw)

    _write_fake_qwen(fake_bin, venv_python)
    prompt_file = build_root / "prompt.md"
    prompt_file.write_text("bench prompt\n", encoding="utf-8")
    _write_profiles_toml(home)
    workflow_file = build_root / "workflow.json"
    _init_workflow_repo(repo, workflow_file, env)
    queue_file = build_root / "queue_tasks.json"
    _init_queue_repo(queue_repo, queue_file, env)
    state_agents = home / ".local" / "state" / "pitwall" / "agents"

    return BuildEnv(
        label=label,
        wheel=resolved_wheel,
        sha256=sha256,
        root=build_root,
        home=home,
        venv=venv,
        fake_bin=fake_bin,
        workdir=workdir,
        repo=repo,
        queue_repo=queue_repo,
        prompt_file=prompt_file,
        workflow_file=workflow_file,
        queue_file=queue_file,
        pitwall_pkg_dir=pitwall_pkg_dir,
        cli=cli,
        python=venv_python,
        env=env,
        runs_dir=state_agents / "runs",
        queues_dir=state_agents / "queues",
        version=version,
        build_revision=build_revision,
    )


def _command_for_path(build: BuildEnv, path_name: str) -> tuple[list[str], Path]:
    if path_name == "direct":
        return [str(build.cli), "agents", "_shim", "qwen", str(build.prompt_file)], build.workdir
    if path_name == "group":
        return [
            str(build.cli),
            "agents",
            "_shim",
            "route",
            "bench-group",
            str(build.prompt_file),
        ], build.workdir
    if path_name == "workflow":
        return [
            str(build.cli),
            "agents",
            "workflow",
            "run",
            str(build.workflow_file),
            "--host",
            "copilot",
        ], build.repo
    raise ValueError(f"unknown path: {path_name}")


def _clear_pycache(pkg_dir: Path) -> None:
    for cache_dir in list(pkg_dir.rglob("__pycache__")):
        if cache_dir.is_dir():
            shutil.rmtree(cache_dir)


def _existing_run_names(runs_dir: Path) -> set[str]:
    if not runs_dir.is_dir():
        return set()
    return {entry.name for entry in runs_dir.iterdir() if entry.is_dir()}


def _read_candidate_timing(
    runs_dir: Path,
    before_names: set[str],
    external_ms: float,
) -> dict[str, Any] | None:
    if not runs_dir.is_dir():
        return None
    candidates: list[tuple[float, str, Path]] = []
    for entry in runs_dir.iterdir():
        if entry.is_dir() and entry.name not in before_names and (entry / "timing.json").is_file():
            try:
                mtime = entry.stat().st_mtime
            except OSError:
                continue
            candidates.append((mtime, entry.name, entry))
    if not candidates:
        return None
    candidates.sort(reverse=True)
    run_dir = candidates[0][2]
    try:
        doc = json.loads((run_dir / "timing.json").read_text(encoding="utf-8"))
    except OSError, json.JSONDecodeError:
        return None
    if not isinstance(doc, dict):
        return None
    end_to_end = doc.get("endToEndMs")
    if not isinstance(end_to_end, (int, float)) or isinstance(end_to_end, bool):
        return None
    phases = doc.get("phasesMs")
    cli_startup_raw = phases.get("cliStartup") if isinstance(phases, dict) else None
    cli_startup = (
        float(cli_startup_raw)
        if isinstance(cli_startup_raw, (int, float)) and not isinstance(cli_startup_raw, bool)
        else None
    )
    uncaptured = external_ms - float(end_to_end) - (cli_startup if cli_startup is not None else 0.0)
    return {
        "runId": run_dir.name,
        "endToEndMs": float(end_to_end),
        "cliStartup": cli_startup,
        "uncapturedMs": uncaptured,
    }


def _last_output_line(*streams: str | None) -> str | None:
    for stream in streams:
        if not stream:
            continue
        lines = [line.strip() for line in stream.splitlines() if line.strip()]
        if lines:
            return lines[-1]
    return None


def _reset_queue_state(build: BuildEnv) -> None:
    if build.queues_dir.is_dir():
        shutil.rmtree(build.queues_dir)


def _queue_run_clean(stdout: str) -> bool:
    return re.search(r"\b1 task\(s\);\s*0 failed;\s*0 parked;\s*0 held\b", stdout) is not None


def _ensure_managed_registered(build: BuildEnv, timeout: float) -> str | None:
    cmd = [str(build.cli), "agents", "setup", "mcp", "--harness", "qwen", "--yes"]
    try:
        result = subprocess.run(
            cmd,
            cwd=build.workdir,
            env=build.env,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return f"{build.label} setup mcp timed out after {timeout}s"
    except OSError as exc:
        return f"{build.label} setup mcp exec failed: {exc}"
    if result.returncode != 0:
        snippet = _last_output_line(result.stderr, result.stdout) or f"exit {result.returncode}"
        return f"{build.label} setup mcp exited {result.returncode}: {snippet}"
    return None


def _read_lines_to_queue(stream: IO[bytes] | None, out: queue.Queue[bytes | None]) -> None:
    try:
        if stream is not None:
            for raw_line in stream:
                out.put(raw_line)
    finally:
        out.put(None)


@dataclass(frozen=True, slots=True)
class _ChildExit:
    """One observed child exit. ``end_ns`` is taken when the exit is seen."""

    timed_out: bool
    returncode: int | None
    end_ns: int


@dataclass(frozen=True, slots=True)
class _CommandOutcome:
    """A finished command. ``status`` is ``exited``, ``timeout``, or ``noncompletion``."""

    status: str
    returncode: int | None
    stdout: str
    stderr: str
    end_ns: int
    spawn_error: str | None = None


def _mark_child_exit(end_ns: int) -> None:
    _child_exit_ns.set(end_ns)


def _decode_output(data: bytes) -> str:
    """Match ``subprocess`` text mode: locale encoding and universal newlines."""
    text = data.decode(locale.getencoding())
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _drain_pipe(stream: IO[bytes] | None, sink: bytearray) -> None:
    """Read *stream* until EOF so a full pipe cannot stall the child."""
    if stream is None:
        return
    try:
        while True:
            chunk = stream.read(65536)
            if not chunk:
                break
            sink.extend(chunk)
    except OSError, ValueError:
        return
    finally:
        if not stream.closed:
            stream.close()


def _kill_process_group(process: subprocess.Popen[bytes]) -> None:
    """SIGKILL the child's session. ``start_new_session`` makes the child the leader."""
    pid = process.pid
    if pid is None:
        return
    try:
        os.killpg(pid, signal.SIGKILL)
    except ProcessLookupError:
        return
    except OSError:
        with contextlib.suppress(OSError):
            process.kill()


def _pidfd_ready(pidfd: int, timeout: float) -> bool:
    """Return True when *pidfd* is readable (the process has exited)."""
    if timeout < 0:
        timeout = 0.0
    deadline = time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        if remaining < 0:
            remaining = 0.0
        try:
            readable, _, _ = select.select([pidfd], [], [], remaining)
        except InterruptedError:
            continue
        return bool(readable)


def _await_child_exit_blocking(process: subprocess.Popen[bytes], timeout: float) -> _ChildExit:
    """Blocking ``waitpid`` plus a watchdog thread. No timed ``Popen.wait`` poll."""
    done = threading.Event()
    end_holder: list[int] = []

    def _waiter() -> None:
        with contextlib.suppress(OSError):
            process.wait()
        end_holder.append(time.perf_counter_ns())
        done.set()

    waiter = threading.Thread(target=_waiter, name="bench-child-wait", daemon=True)
    waiter.start()
    finished = done.wait(timeout)
    if not finished:
        _kill_process_group(process)
    waiter.join()
    end_ns = end_holder[0] if end_holder else time.perf_counter_ns()
    _mark_child_exit(end_ns)
    return _ChildExit(not finished, process.returncode, end_ns)


def _await_child_exit(process: subprocess.Popen[bytes], timeout: float) -> _ChildExit:
    """Wait until *process* exits or *timeout* seconds pass.

    ``Popen.wait(timeout=...)`` polls with a delay that grows to 50 ms, so short
    samples land on 50 ms steps. On Linux a pidfd is readable at the instant of
    exit; elsewhere a blocking ``wait()`` plus a watchdog records the same moment.
    The timestamp is taken when that exit is observed, before the caller reads
    pipes or classifies the result. On timeout the child's process group is killed.
    """
    pid = process.pid
    if pid is None:
        end_ns = time.perf_counter_ns()
        _mark_child_exit(end_ns)
        return _ChildExit(True, None, end_ns)
    try:
        pidfd = os.pidfd_open(pid)
    except AttributeError, OSError:
        return _await_child_exit_blocking(process, timeout)
    try:
        exited = _pidfd_ready(pidfd, timeout)
        if exited:
            end_ns = time.perf_counter_ns()
            _mark_child_exit(end_ns)
            try:
                returncode = process.wait()
            except OSError:
                returncode = process.returncode
            return _ChildExit(False, returncode, end_ns)
        _kill_process_group(process)
        try:
            returncode = process.wait()
        except OSError:
            returncode = process.returncode
        end_ns = time.perf_counter_ns()
        _mark_child_exit(end_ns)
        return _ChildExit(True, returncode, end_ns)
    finally:
        os.close(pidfd)


def _run_command(
    args: Sequence[str],
    *,
    cwd: Path,
    env: Mapping[str, str],
    timeout: float,
    capture_stdout: bool,
    capture_stderr: bool,
) -> _CommandOutcome:
    """Spawn *args* and wait with :func:`_await_child_exit`.

    Stdout and stderr pipes are drained on side threads for the whole wait, so a
    chatty child cannot block on a full pipe. ``end_ns`` is the child's exit.
    """
    try:
        process = subprocess.Popen(
            list(args),
            cwd=cwd,
            env=env,
            stdout=subprocess.PIPE if capture_stdout else subprocess.DEVNULL,
            stderr=subprocess.PIPE if capture_stderr else subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError as exc:
        end_ns = time.perf_counter_ns()
        _mark_child_exit(end_ns)
        return _CommandOutcome(
            status="noncompletion",
            returncode=None,
            stdout="",
            stderr="",
            end_ns=end_ns,
            spawn_error=str(exc),
        )

    stdout_buf = bytearray()
    stderr_buf = bytearray()
    threads: list[threading.Thread] = []
    if capture_stdout:
        stdout_thread = threading.Thread(
            target=_drain_pipe, args=(process.stdout, stdout_buf), daemon=True
        )
        stdout_thread.start()
        threads.append(stdout_thread)
    if capture_stderr:
        stderr_thread = threading.Thread(
            target=_drain_pipe, args=(process.stderr, stderr_buf), daemon=True
        )
        stderr_thread.start()
        threads.append(stderr_thread)
    try:
        observed = _await_child_exit(process, timeout)
    finally:
        for thread in threads:
            thread.join()
    stdout = _decode_output(bytes(stdout_buf)) if capture_stdout else ""
    stderr = _decode_output(bytes(stderr_buf)) if capture_stderr else ""
    if observed.timed_out:
        return _CommandOutcome("timeout", None, stdout, stderr, observed.end_ns, None)
    return _CommandOutcome("exited", observed.returncode, stdout, stderr, observed.end_ns, None)


def _extract_mcp_payload(result: Mapping[str, Any]) -> dict[str, Any] | None:
    structured = result.get("structuredContent")
    if isinstance(structured, dict):
        return structured
    content = result.get("content")
    if isinstance(content, list) and content:
        first = content[0]
        if isinstance(first, Mapping) and isinstance(first.get("text"), str):
            try:
                parsed = json.loads(first["text"])
            except json.JSONDecodeError:
                return None
            if isinstance(parsed, dict):
                return parsed
    return None


def _call_managed_mcp(
    cli: Path,
    workdir: Path,
    env: Mapping[str, str],
    timeout: float,
    *,
    label: str = "managed",
    capture_error: bool = False,
) -> tuple[str, int | None, str | None]:
    """Run one ``dispatch_and_wait`` call over ``pitwall agents mcp`` stdio JSON-RPC."""
    deadline = time.monotonic() + timeout
    try:
        process = subprocess.Popen(
            [str(cli), "agents", "mcp"],
            cwd=workdir,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE if capture_error else subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError as exc:
        return "noncompletion", None, f"{label} mcp exec failed: {exc}"

    line_queue: queue.Queue[bytes | None] = queue.Queue()
    reader = threading.Thread(
        target=_read_lines_to_queue,
        args=(process.stdout, line_queue),
        daemon=True,
    )
    reader.start()
    stderr_buf = bytearray()
    stderr_thread: threading.Thread | None = None
    if capture_error and process.stderr is not None:
        stderr_thread = threading.Thread(
            target=_drain_pipe, args=(process.stderr, stderr_buf), daemon=True
        )
        stderr_thread.start()

    def send_message(message: dict[str, Any]) -> str | None:
        if process.stdin is None:
            return f"{label} mcp stdin unavailable"
        encoded = (json.dumps(message, separators=(",", ":")) + "\n").encode("utf-8")
        try:
            process.stdin.write(encoded)
            process.stdin.flush()
        except OSError as exc:
            return f"{label} mcp stdin write failed: {exc}"
        return None

    def recv_response(expected_id: int) -> tuple[str, dict[str, Any] | None, str | None]:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return "timeout", None, f"{label} timed out after {timeout}s"
            try:
                raw_line = line_queue.get(timeout=remaining)
            except queue.Empty:
                return "timeout", None, f"{label} timed out after {timeout}s"
            if raw_line is None:
                return "noncompletion", None, f"{label} mcp closed stdout unexpectedly"
            stripped = raw_line.strip()
            if not stripped:
                continue
            try:
                msg = json.loads(stripped.decode("utf-8", errors="replace"))
            except json.JSONDecodeError:
                return "noncompletion", None, f"{label} mcp returned invalid JSON"
            if not isinstance(msg, dict):
                return "noncompletion", None, f"{label} mcp returned non-object JSON"
            if msg.get("id") != expected_id:
                continue
            return "ok", msg, None

    try:
        err = send_message(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "pitwall-bench", "version": "1"},
                },
            }
        )
        if err is not None:
            return "noncompletion", None, err
        status, init_resp, detail = recv_response(1)
        if status != "ok" or init_resp is None:
            return status, None, detail
        if "error" in init_resp or not isinstance(init_resp.get("result"), dict):
            return "noncompletion", None, f"{label} mcp initialize failed: {init_resp.get('error')}"

        err = send_message({"jsonrpc": "2.0", "method": "notifications/initialized"})
        if err is not None:
            return "noncompletion", None, err

        next_id = 2
        wait_seconds = max(0.01, min(max(0.01, deadline - time.monotonic()), 300.0))
        err = send_message(
            {
                "jsonrpc": "2.0",
                "id": next_id,
                "method": "tools/call",
                "params": {
                    "name": "dispatch_and_wait",
                    "arguments": {
                        "provider": "qwen",
                        "prompt": "bench prompt",
                        "workspace": "shared",
                        "task_mode": "read",
                        "timeout_seconds": timeout,
                        "wait_seconds": wait_seconds,
                    },
                },
            }
        )
        if err is not None:
            return "noncompletion", None, err

        while True:
            status, call_resp, detail = recv_response(next_id)
            if status != "ok" or call_resp is None:
                return status, None, detail
            if "error" in call_resp:
                return (
                    "noncompletion",
                    None,
                    f"{label} mcp protocol error: {call_resp['error']}",
                )
            result = call_resp.get("result")
            if not isinstance(result, dict):
                return "noncompletion", None, f"{label} mcp returned invalid tool result"
            if result.get("isError"):
                err_text = None
                content = result.get("content")
                if isinstance(content, list) and content and isinstance(content[0], Mapping):
                    err_text = str(content[0].get("text") or "")
                return "noncompletion", None, f"{label} dispatch_and_wait error: {err_text}"
            payload = _extract_mcp_payload(result)
            if payload is None:
                return "noncompletion", None, f"{label} dispatch_and_wait returned no payload"
            event = payload.get("event")
            if event != "still_running":
                break
            dispatch_id = payload.get("dispatch_id")
            if not isinstance(dispatch_id, str) or not dispatch_id:
                return "noncompletion", None, f"{label} still_running without dispatch_id"
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return "timeout", None, f"{label} timed out after {timeout}s"
            next_id += 1
            err = send_message(
                {
                    "jsonrpc": "2.0",
                    "id": next_id,
                    "method": "tools/call",
                    "params": {
                        "name": "wait_dispatch",
                        "arguments": {
                            "dispatch_id": dispatch_id,
                            "wait_seconds": max(0.01, min(remaining, 300.0)),
                        },
                    },
                }
            )
            if err is not None:
                return "noncompletion", None, err

        if payload.get("event") != "terminal" or payload.get("status") != "succeeded":
            return (
                "noncompletion",
                None,
                f"{label} unexpected event={payload.get('event')!r} status={payload.get('status')!r}",
            )

        if process.stdin is not None and not process.stdin.closed:
            process.stdin.close()
        remaining = max(0.1, deadline - time.monotonic())
        observed = _await_child_exit(process, remaining)
        if observed.timed_out:
            return "timeout", None, f"{label} mcp server did not exit after EOF"
        if stderr_thread is not None:
            stderr_thread.join()
        returncode = observed.returncode
        if returncode != 0:
            stderr_text = stderr_buf.decode("utf-8", errors="replace") if capture_error else ""
            snippet = _last_output_line(stderr_text) or f"exit {returncode}"
            return "noncompletion", returncode, f"{label} mcp exited {returncode}: {snippet}"
        return "completed", 0, None
    finally:
        if process.poll() is None:
            _kill_process_group(process)
            with contextlib.suppress(OSError):
                _await_child_exit(process, 5.0)
        if process.stdin is not None and not process.stdin.closed:
            process.stdin.close()
        reader.join(timeout=1.0)
        if stderr_thread is not None:
            stderr_thread.join(timeout=1.0)
        for stream in (process.stdout, process.stderr):
            if stream is not None and not stream.closed:
                stream.close()


def _invoke_cli_path(
    build: BuildEnv, path_name: str, timeout: float, *, capture_error: bool
) -> tuple[str, int | None, str | None]:
    argv, cwd = _command_for_path(build, path_name)
    outcome = _run_command(
        argv,
        cwd=cwd,
        env=build.env,
        timeout=timeout,
        capture_stdout=capture_error,
        capture_stderr=capture_error,
    )
    if outcome.spawn_error is not None:
        return "noncompletion", None, f"{build.label} probe exec failed: {outcome.spawn_error}"
    if outcome.status == "timeout":
        return "timeout", None, f"{build.label} probe timed out after {timeout}s"
    if outcome.returncode != 0:
        snippet = (
            _last_output_line(outcome.stderr, outcome.stdout) if capture_error else None
        ) or f"exit {outcome.returncode}"
        return (
            "noncompletion",
            outcome.returncode,
            f"{build.label} exited {outcome.returncode}: {snippet}",
        )
    return "completed", outcome.returncode, None


def _invoke_queue_path(
    build: BuildEnv, timeout: float, *, capture_error: bool
) -> tuple[str, int | None, str | None]:
    deadline = time.monotonic() + timeout
    add_cmd = [str(build.cli), "agents", "queue", "add", "--file", str(build.queue_file)]
    add_outcome = _run_command(
        add_cmd,
        cwd=build.queue_repo,
        env=build.env,
        timeout=timeout,
        capture_stdout=capture_error,
        capture_stderr=capture_error,
    )
    if add_outcome.spawn_error is not None:
        return (
            "noncompletion",
            None,
            f"{build.label} queue add exec failed: {add_outcome.spawn_error}",
        )
    if add_outcome.status == "timeout":
        return "timeout", None, f"{build.label} queue add timed out after {timeout}s"
    if add_outcome.returncode != 0:
        snippet = (
            _last_output_line(add_outcome.stderr, add_outcome.stdout) if capture_error else None
        ) or f"exit {add_outcome.returncode}"
        return (
            "noncompletion",
            add_outcome.returncode,
            f"{build.label} queue add exited {add_outcome.returncode}: {snippet}",
        )

    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return "timeout", None, f"{build.label} queue run timed out after {timeout}s"
    run_cmd = [str(build.cli), "agents", "queue", "run"]
    run_outcome = _run_command(
        run_cmd,
        cwd=build.queue_repo,
        env=build.env,
        timeout=remaining,
        capture_stdout=True,
        capture_stderr=capture_error,
    )
    if run_outcome.spawn_error is not None:
        return (
            "noncompletion",
            None,
            f"{build.label} queue run exec failed: {run_outcome.spawn_error}",
        )
    if run_outcome.status == "timeout":
        return "timeout", None, f"{build.label} queue run timed out after {timeout}s"
    if run_outcome.returncode != 0:
        snippet = (
            _last_output_line(run_outcome.stderr, run_outcome.stdout) if capture_error else None
        ) or f"exit {run_outcome.returncode}"
        return (
            "noncompletion",
            run_outcome.returncode,
            f"{build.label} queue run exited {run_outcome.returncode}: {snippet}",
        )
    if not _queue_run_clean(run_outcome.stdout):
        detail = _last_output_line(run_outcome.stdout) or "queue run did not complete cleanly"
        return "noncompletion", 1, f"{build.label} {detail}"
    return "completed", 0, None


def _invoke_path(
    build: BuildEnv, path_name: str, timeout: float, *, capture_error: bool
) -> tuple[str, int | None, str | None]:
    if path_name == "queue":
        return _invoke_queue_path(build, timeout, capture_error=capture_error)
    if path_name == "managed":
        return _call_managed_mcp(
            build.cli,
            build.workdir,
            build.env,
            timeout,
            label=build.label,
            capture_error=capture_error,
        )
    return _invoke_cli_path(build, path_name, timeout, capture_error=capture_error)


def _run_probe(build: BuildEnv, path_name: str, timeout: float) -> str | None:
    """Verify *path_name* can run offline on *build*; return None if ok, else failure reason."""
    if path_name == "managed":
        reg_error = _ensure_managed_registered(build, timeout)
        if reg_error is not None:
            return reg_error
    elif path_name == "queue":
        _reset_queue_state(build)

    status, _exit_code, detail = _invoke_path(build, path_name, timeout, capture_error=True)
    if status != "completed":
        return detail or f"{build.label} {path_name} failed ({status})"

    if path_name == "queue":
        try:
            show_raw = _run_checked(
                [str(build.cli), "agents", "queue", "show", "--json"],
                cwd=build.queue_repo,
                env=build.env,
                timeout=timeout,
            )
            doc = json.loads(show_raw)
        except (SetupError, json.JSONDecodeError) as exc:
            return f"{build.label} queue show verification failed: {exc}"
        tasks = doc.get("tasks") if isinstance(doc, dict) else None
        if not isinstance(tasks, list) or len(tasks) != 1:
            return f"{build.label} expected 1 queue task, found {tasks!r}"
        state = tasks[0].get("state") if isinstance(tasks[0], dict) else None
        if state not in {"succeeded", "merged"}:
            return f"{build.label} queue task ended in state {state!r}"
    return None


def _run_sample(
    build: BuildEnv,
    path_name: str,
    condition: str,
    timeout: float,
) -> dict[str, Any]:
    if path_name == "queue":
        _reset_queue_state(build)
    if condition == "cold":
        _clear_pycache(build.pitwall_pkg_dir)
    before_runs = _existing_run_names(build.runs_dir) if build.label == "candidate" else set()
    usage_before = resource.getrusage(resource.RUSAGE_CHILDREN)
    _child_exit_ns.set(None)
    start_ns = time.perf_counter_ns()
    status, exit_code, _detail = _invoke_path(build, path_name, timeout, capture_error=False)
    end_ns = _child_exit_ns.get()
    if end_ns is None:
        end_ns = time.perf_counter_ns()
    usage_after = resource.getrusage(resource.RUSAGE_CHILDREN)

    external_ms = (end_ns - start_ns) / 1_000_000.0
    child_cpu_user_ms = (usage_after.ru_utime - usage_before.ru_utime) * 1000.0
    child_cpu_system_ms = (usage_after.ru_stime - usage_before.ru_stime) * 1000.0
    max_rss_kib_delta = usage_after.ru_maxrss - usage_before.ru_maxrss

    timing: dict[str, Any] | None = None
    if build.label == "candidate":
        timing = _read_candidate_timing(build.runs_dir, before_runs, external_ms)

    return {
        "status": status,
        "exitCode": exit_code,
        "externalMs": external_ms,
        "childCpuUserMs": child_cpu_user_ms,
        "childCpuSystemMs": child_cpu_system_ms,
        "maxRssKiBDelta": max_rss_kib_delta,
        "timing": timing,
    }


def _parse_csv(raw: str, allowed: tuple[str, ...], flag_name: str) -> list[str]:
    items = [part.strip() for part in raw.split(",") if part.strip()]
    if not items:
        raise SetupError(f"{flag_name} must name at least one value")
    seen: list[str] = []
    for item in items:
        if item not in allowed:
            raise SetupError(f"unknown {flag_name} item {item!r}; allowed: {', '.join(allowed)}")
        if item not in seen:
            seen.append(item)
    return seen


def run_benchmark(
    *,
    baseline_wheel: Path,
    candidate_wheel: Path,
    out_dir: Path,
    pairs: int,
    paths: list[str],
    conditions: list[str],
    timeout: float,
) -> dict[str, Any]:
    """Install both wheels, execute all applicable benchmark pairs, and write bench.json/bench.md."""
    if pairs < 1:
        raise SetupError(f"--pairs must be >= 1, got {pairs}")
    if timeout <= 0:
        raise SetupError(f"--timeout must be > 0, got {timeout}")

    uv_version = _run_checked(["uv", "--version"], cwd=ROOT, env=dict(os.environ))
    logical_cpus = os.cpu_count()
    total_memory = _total_memory_bytes()
    cpu_model = _cpu_model()
    hostname = socket.gethostname()
    platform_str = platform.platform()
    kernel_str = platform.release()
    python_version = platform.python_version()

    with tempfile.TemporaryDirectory(prefix="pitwall-routing-bench-") as tmp:
        temp_root = Path(tmp).resolve()
        baseline = setup_build("baseline", baseline_wheel, temp_root)
        candidate = setup_build("candidate", candidate_wheel, temp_root)
        builds = {"baseline": baseline, "candidate": candidate}

        load_before = list(os.getloadavg())
        path_results: list[dict[str, Any]] = []

        for path_name in paths:
            probe_reason = _run_probe(baseline, path_name, timeout) or _run_probe(
                candidate, path_name, timeout
            )
            if probe_reason is not None:
                path_results.append(
                    {"path": path_name, "applicable": False, "reason": probe_reason}
                )
                continue

            raw_conditions: dict[str, list[dict[str, Any]]] = {}
            for condition in conditions:
                if condition == "warm":
                    _run_sample(baseline, path_name, "warm", timeout)
                    _run_sample(candidate, path_name, "warm", timeout)
                pair_records: list[dict[str, Any]] = []
                for pair_idx in range(pairs):
                    order = pair_order(pair_idx)
                    results: dict[str, dict[str, Any]] = {}
                    for build_label in order:
                        results[build_label] = _run_sample(
                            builds[build_label], path_name, condition, timeout
                        )
                    pair_records.append(
                        {
                            "pairIndex": pair_idx,
                            "order": list(order),
                            "baseline": results["baseline"],
                            "candidate": results["candidate"],
                        }
                    )
                raw_conditions[condition] = pair_records

            path_results.append(
                {
                    "path": path_name,
                    "applicable": True,
                    "reason": None,
                    "rawConditions": raw_conditions,
                }
            )

        load_after = list(os.getloadavg())

    controlled, control_reason = evaluate_control(load_before, load_after, logical_cpus)
    for entry in path_results:
        if not entry["applicable"]:
            continue
        raw_conditions = entry.pop("rawConditions")
        entry["conditions"] = {
            cond_name: summarize_condition(pair_records, controlled=controlled)
            for cond_name, pair_records in raw_conditions.items()
        }

    report: dict[str, Any] = {
        "schemaVersion": 1,
        "generatedAt": datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
        "config": {
            "pairs": pairs,
            "paths": paths,
            "conditions": conditions,
            "timeoutSeconds": timeout,
        },
        "environment": {
            "hostname": hostname,
            "platform": platform_str,
            "kernel": kernel_str,
            "cpuModel": cpu_model,
            "logicalCpus": logical_cpus,
            "totalMemoryBytes": total_memory,
            "loadAvgBefore": load_before,
            "loadAvgAfter": load_after,
            "controlled": controlled,
            "controlReason": control_reason,
            "pythonVersion": python_version,
            "uvVersion": uv_version,
            "baseline": {
                "wheel": str(baseline.wheel),
                "sha256": baseline.sha256,
                "version": baseline.version,
                "buildRevision": baseline.build_revision,
            },
            "candidate": {
                "wheel": str(candidate.wheel),
                "sha256": candidate.sha256,
                "version": candidate.version,
                "buildRevision": candidate.build_revision,
            },
        },
        "paths": path_results,
    }

    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "bench.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    (out_dir / "bench.md").write_text(render_markdown(report), encoding="utf-8")
    return report


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Paired baseline/candidate latency benchmark for Agent Routing."
    )
    parser.add_argument("--baseline", type=Path, required=True, help="Path to baseline wheel.")
    parser.add_argument("--candidate", type=Path, required=True, help="Path to candidate wheel.")
    parser.add_argument("--out", type=Path, required=True, help="Output directory.")
    parser.add_argument(
        "--pairs", type=int, default=DEFAULT_PAIRS, help="Number of pairs per path and condition."
    )
    parser.add_argument(
        "--paths",
        default=",".join(VALID_PATHS),
        help=f"Comma-separated paths to benchmark ({','.join(VALID_PATHS)}).",
    )
    parser.add_argument(
        "--conditions",
        default=",".join(VALID_CONDITIONS),
        help="Comma-separated conditions to benchmark (warm,cold).",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT_SECONDS,
        help="Per-invocation timeout in seconds.",
    )
    return parser


def _controlled_regression(report: Mapping[str, Any]) -> bool:
    """True when a controlled report has any applicable condition gated as regression."""
    env = report.get("environment")
    if not isinstance(env, Mapping) or not env.get("controlled"):
        return False
    paths = report.get("paths")
    if not isinstance(paths, list):
        return False
    for entry in paths:
        if not isinstance(entry, Mapping) or not entry.get("applicable", True):
            continue
        conditions = entry.get("conditions")
        if not isinstance(conditions, Mapping):
            continue
        for condition in conditions.values():
            if isinstance(condition, Mapping) and condition.get("gate") == "regression":
                return True
    return False


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        paths = _parse_csv(args.paths, VALID_PATHS, "--paths")
        conditions = _parse_csv(args.conditions, VALID_CONDITIONS, "--conditions")
        report = run_benchmark(
            baseline_wheel=args.baseline,
            candidate_wheel=args.candidate,
            out_dir=args.out,
            pairs=args.pairs,
            paths=paths,
            conditions=conditions,
            timeout=args.timeout,
        )
    except SetupError as exc:
        print(f"bench_routing_latency: setup error: {exc}", file=sys.stderr)
        return 2
    if _controlled_regression(report):
        print("bench_routing_latency: regression", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
