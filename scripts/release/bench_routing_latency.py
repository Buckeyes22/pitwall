"""Paired baseline/candidate latency benchmark for Agent Routing."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import re
import resource
import shutil
import socket
import statistics
import subprocess
import sys
import tempfile
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
VALID_PATHS = ("direct", "group", "workflow")
VALID_CONDITIONS = ("warm", "cold")
DEFAULT_TIMEOUT_SECONDS = 60.0
DEFAULT_PAIRS = 30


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
    prompt_file: Path
    workflow_file: Path
    pitwall_pkg_dir: Path
    cli: Path
    python: Path
    env: dict[str, str]
    runs_dir: Path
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


def gate(median_ratio: float | None, p95_ratio: float | None, *, controlled: bool = True) -> str:
    """Evaluate regression gate: diagnostic-only when uncontrolled, else >1.10 median or >1.15 p95."""
    if not controlled:
        return "diagnostic-only"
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
    verdict = gate(median_ratio, p95_ratio, controlled=controlled)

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


def _init_workflow_repo(repo: Path, workflow_file: Path, env: Mapping[str, str]) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _run_checked(["git", "init", "-q", str(repo)], cwd=repo, env=env)
    _run_checked(
        ["git", "-C", str(repo), "config", "user.email", "bench@example.com"], cwd=repo, env=env
    )
    _run_checked(["git", "-C", str(repo), "config", "user.name", "Bench"], cwd=repo, env=env)
    (repo / "seed.txt").write_text("seed\n", encoding="utf-8")
    _run_checked(["git", "-C", str(repo), "add", "seed.txt"], cwd=repo, env=env)
    _run_checked(["git", "-C", str(repo), "commit", "-qm", "seed"], cwd=repo, env=env)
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
        prompt_file=prompt_file,
        workflow_file=workflow_file,
        pitwall_pkg_dir=pitwall_pkg_dir,
        cli=cli,
        python=venv_python,
        env=env,
        runs_dir=home / ".local" / "state" / "pitwall" / "agents" / "runs",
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


def _run_probe(build: BuildEnv, path_name: str, timeout: float) -> str | None:
    """Verify *path_name* can run offline on *build*; return None if ok, else failure reason."""
    argv, cwd = _command_for_path(build, path_name)
    try:
        result = subprocess.run(
            argv,
            cwd=cwd,
            env=build.env,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return f"{build.label} probe timed out after {timeout}s"
    except OSError as exc:
        return f"{build.label} probe exec failed: {exc}"
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip().splitlines()
        snippet = detail[-1] if detail else f"exit {result.returncode}"
        return f"{build.label} exited {result.returncode}: {snippet}"
    return None


def _run_sample(
    build: BuildEnv,
    path_name: str,
    condition: str,
    timeout: float,
) -> dict[str, Any]:
    if condition == "cold":
        _clear_pycache(build.pitwall_pkg_dir)
    argv, cwd = _command_for_path(build, path_name)
    before_runs = _existing_run_names(build.runs_dir) if build.label == "candidate" else set()
    usage_before = resource.getrusage(resource.RUSAGE_CHILDREN)
    start_ns = time.perf_counter_ns()
    exit_code: int | None
    try:
        completed = subprocess.run(
            argv,
            cwd=cwd,
            env=build.env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            check=False,
        )
        status = "completed" if completed.returncode == 0 else "noncompletion"
        exit_code = completed.returncode
    except subprocess.TimeoutExpired:
        status = "timeout"
        exit_code = None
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
        help="Comma-separated paths to benchmark (direct,group,workflow).",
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


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        paths = _parse_csv(args.paths, VALID_PATHS, "--paths")
        conditions = _parse_csv(args.conditions, VALID_CONDITIONS, "--conditions")
        run_benchmark(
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
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
