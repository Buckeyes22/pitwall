"""Checks advice for the project queue (spec 8.1 and 8.2, plan Task 21).

:func:`scan_project` reads a repository's manifests, marker files, workflow
files and lockfiles; it runs nothing. :func:`build_report` adds the queue's own
gate configuration and ``gate-runs.jsonl``. Dismissals and the hidden flag live
in ``checks-state.json`` under the queue directory, written through the queue
lock with the previous good copy kept beside it. Nothing here starts a
command, a gate, a merge or a task.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import tomllib
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any, cast

from .evidence import GateRunLog
from .gate_config import GateConfigError, parse_gate_config
from .queue_store import QueueStore
from .run_store import atomic_write_bytes, atomic_write_json, ensure_private_directory, utc_now

__all__ = [
    "ChecksError",
    "apply_gates",
    "build_report",
    "dismiss",
    "propose_gates",
    "restore",
    "scan_project",
    "set_hidden",
    "suggestion_detail",
    "write_report",
]

_SCHEMA_VERSION = 1
_STATE_NAME = "checks-state.json"
_REPORT_NAME = "checks-report.json"
_FILE_MODE = 0o600

_DEFAULT_REGISTRY = ".pitwall/guards.json"
_DEFAULT_WINDOW_DAYS = 30
_REPEATED_STATES = frozenset({"proposed", "pending", "held"})
_GUARD_ITEM_PREFIX = "guard-did-not-hold:"
_REGISTRY_CORRUPT_KEY = "guards-registry-corrupt"
_PRIORITY_RANK = {"important": 0, "useful": 1, "optional": 2}

# key -> (priority, title, why, next)
_CATALOGUE: dict[str, tuple[str, str, str, str]] = {
    "no-gates-configured": (
        "important",
        "No gates are configured",
        "Nothing runs before a delivery is accepted, so the queue cannot tell a good "
        "change from a broken one.",
        "Run `queue checks gates` to propose gate commands from the checks the project "
        "already has, then approve them.",
    ),
    "noop-gate": (
        "important",
        "A gate command checks nothing",
        "A configured gate exits zero without inspecting the tree, so every delivery "
        "looks green whatever it contains.",
        "Replace the no-op command with the project's real linter, type check or test runner.",
    ),
    "no-test-runner": (
        "important",
        "No test runner found",
        "The files name no test runner, so changes have no behavioural check.",
        "Add a test runner (pytest, a package script, a Makefile target or tox) and configure it.",
    ),
    "gate-always-red": (
        "important",
        "A gate command is always red",
        "A gate command has failed on every recorded run, so no delivery can pass.",
        "Fix the command or its configuration, or remove it from the gate set once it is replaced.",
    ),
    "no-linter": (
        "useful",
        "No linter found",
        "Nothing checks style and common mistakes before a merge.",
        "Add ruff, eslint or another linter the project already depends on.",
    ),
    "no-type-check": (
        "useful",
        "No type check found",
        "The files name no type checker, so type errors reach the gates or the merge.",
        "Add mypy, pyright or tsc and a command that runs it.",
    ),
    "tests-not-in-ci": (
        "useful",
        "Tests are not run in CI",
        "A test runner exists but no workflow runs it, so CI can pass with failing tests.",
        "Add the test command to the CI workflow that already runs.",
    ),
    "manifest-without-lockfile": (
        "useful",
        "A manifest has no lockfile",
        "Dependencies are not pinned, so two runs can resolve different versions.",
        "Commit the lockfile for each manifest (uv.lock, poetry.lock, package-lock.json, "
        "yarn.lock or pnpm-lock.yaml).",
    ),
    "no-precommit": (
        "optional",
        "Pre-commit is not configured",
        "Cheap checks run only after a delivery instead of before a commit.",
        "Add `.pre-commit-config.yaml` with the project's linter and formatter.",
    ),
    "no-ci-config": (
        "optional",
        "No CI configuration found",
        "No workflow checks a push or a pull request.",
        "Add a GitHub Actions or Forgejo Actions workflow that runs the project's checks.",
    ),
}

_CATALOGUE_ORDER = tuple(_CATALOGUE)

_CI_TEST_MARKERS = (
    "pytest",
    "tox",
    "npm test",
    "npm run test",
    "yarn test",
    "pnpm test",
    "make test",
    "go test",
    "cargo test",
    "unittest",
    "vitest",
    "jest",
    "phpunit",
    "dotnet test",
    "mvn test",
    "ctest",
)

_LOCKFILES: dict[str, str] = {
    "uv.lock": "uv",
    "poetry.lock": "poetry",
    "Pipfile.lock": "pipenv",
    "pdm.lock": "pdm",
    "package-lock.json": "npm",
    "yarn.lock": "yarn",
    "pnpm-lock.yaml": "pnpm",
    "Cargo.lock": "cargo",
    "go.sum": "go",
    "composer.lock": "composer",
    "Gemfile.lock": "bundler",
}

_MANIFEST_LOCKS: dict[str, tuple[str, ...]] = {
    "pyproject.toml": ("uv.lock", "poetry.lock", "Pipfile.lock", "pdm.lock"),
    "package.json": ("package-lock.json", "yarn.lock", "pnpm-lock.yaml"),
}

_MAKE_TARGETS: dict[str, str] = {
    "lint": "linter",
    "linter": "linter",
    "ruff": "linter",
    "flake8": "linter",
    "pylint": "linter",
    "eslint": "linter",
    "typecheck": "typecheck",
    "type-check": "typecheck",
    "types": "typecheck",
    "mypy": "typecheck",
    "pyright": "typecheck",
    "tsc": "typecheck",
    "test": "test",
    "tests": "test",
    "pytest": "test",
    "tox": "test",
    "unittest": "test",
}

_MAKE_TARGET_LINE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9_.-]*)\s*:(?!=)", re.MULTILINE)
_REQUIREMENT_NAME = re.compile(r"^[A-Za-z0-9_.-]+")


class ChecksError(ValueError):
    """A checks state or report problem the caller must see and not repair."""


def _contained(root: Path, path: Path) -> Path | None:
    """Resolve *path*, returning it only when it stays inside *root*."""

    try:
        resolved = path.resolve(strict=True)
    except OSError, RuntimeError:
        return None
    if resolved != root and root not in resolved.parents:
        return None
    return resolved


def _read_text(root: Path, relative: str) -> str | None:
    resolved = _contained(root, root / relative)
    if resolved is None or not resolved.is_file():
        return None
    try:
        return resolved.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _directory_files(root: Path, relative: str) -> list[Path]:
    resolved = _contained(root, root / relative)
    if resolved is None or not resolved.is_dir():
        return []
    try:
        children = sorted(resolved.iterdir())
    except OSError:
        return []
    files: list[Path] = []
    for child in children:
        if child.suffix not in {".yml", ".yaml"}:
            continue
        if _contained(root, child) is None:
            continue
        files.append(child)
    return files


def _toml(text: str) -> dict[str, Any]:
    try:
        document = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return {}
    return document if isinstance(document, dict) else {}


def _json_object(text: str) -> dict[str, Any]:
    try:
        document = json.loads(text)
    except json.JSONDecodeError, UnicodeDecodeError:
        return {}
    return document if isinstance(document, dict) else {}


def _requirement_names(document: Mapping[str, Any]) -> set[str]:
    names: set[str] = set()

    def collect(value: Any) -> None:
        if isinstance(value, str):
            match = _REQUIREMENT_NAME.match(value.strip())
            if match:
                names.add(match.group(0).lower().replace("_", "-"))
        elif isinstance(value, Mapping):
            for item in value.values():
                collect(item)
        elif isinstance(value, Sequence) and not isinstance(value, bytes):
            for item in value:
                collect(item)

    project = document.get("project")
    if isinstance(project, Mapping):
        collect(project.get("dependencies"))
        collect(project.get("optional-dependencies"))
    collect(document.get("dependency-groups"))
    return names


def _existing(
    key: str,
    kind: str,
    tool: str,
    source: str,
    argv: list[str] | None,
) -> dict[str, Any]:
    return {"key": key, "kind": kind, "tool": tool, "source": source, "argv": argv}


def _add(existing: list[dict[str, Any]], seen: set[str], entry: dict[str, Any]) -> None:
    if entry["key"] in seen:
        return
    seen.add(entry["key"])
    existing.append(entry)


def _scan_pyproject(root: Path, existing: list[dict[str, Any]], seen: set[str]) -> None:
    text = _read_text(root, "pyproject.toml")
    if text is None:
        return
    document = _toml(text)
    tool_value = document.get("tool")
    tool: Mapping[str, Any] = tool_value if isinstance(tool_value, Mapping) else {}
    dependencies = _requirement_names(document)
    if "ruff" in tool or "ruff" in dependencies:
        _add(
            existing,
            seen,
            _existing("ruff", "linter", "ruff", "pyproject.toml", ["ruff", "check", "."]),
        )
    if "mypy" in tool or "mypy" in dependencies:
        _add(
            existing,
            seen,
            _existing("mypy", "typecheck", "mypy", "pyproject.toml", ["mypy", "."]),
        )
    pytest_configured = isinstance(tool.get("pytest"), Mapping)
    if pytest_configured or "pytest" in dependencies:
        _add(
            existing,
            seen,
            _existing("pytest", "test", "pytest", "pyproject.toml", ["pytest"]),
        )


def _package_manager(root: Path) -> str:
    if _read_text(root, "pnpm-lock.yaml") is not None:
        return "pnpm"
    if _read_text(root, "yarn.lock") is not None:
        return "yarn"
    return "npm"


def _script_kind(name: str) -> str | None:
    lowered = name.lower()
    if lowered == "test" or lowered.startswith("test:"):
        return "test"
    if "lint" in lowered or "eslint" in lowered:
        return "linter"
    if "typecheck" in lowered or "type-check" in lowered or lowered == "types":
        return "typecheck"
    if lowered == "tsc" or lowered.startswith("tsc:"):
        return "typecheck"
    return None


def _scan_package_json(root: Path, existing: list[dict[str, Any]], seen: set[str]) -> None:
    text = _read_text(root, "package.json")
    if text is None:
        return
    document = _json_object(text)
    scripts = document.get("scripts")
    if not isinstance(scripts, Mapping):
        return
    manager = _package_manager(root)
    for name in sorted(str(item) for item in scripts):
        kind = _script_kind(name)
        if kind is None:
            continue
        argv = [manager, "test"] if name == "test" else [manager, "run", name]
        _add(existing, seen, _existing(f"{manager}:{name}", kind, name, "package.json", argv))


def _scan_makefile(root: Path, existing: list[dict[str, Any]], seen: set[str]) -> None:
    text = _read_text(root, "Makefile")
    if text is None:
        return
    for match in _MAKE_TARGET_LINE.finditer(text):
        target = match.group(1)
        kind = _MAKE_TARGETS.get(target)
        if kind is None:
            continue
        _add(
            existing,
            seen,
            _existing(f"make:{target}", kind, target, "Makefile", ["make", target]),
        )


def _scan_markers(root: Path, existing: list[dict[str, Any]], seen: set[str]) -> None:
    markers: tuple[tuple[str, str, str, list[str] | None], ...] = (
        ("ruff.toml", "ruff", "linter", ["ruff", "check", "."]),
        (".ruff.toml", "ruff", "linter", ["ruff", "check", "."]),
        ("mypy.ini", "mypy", "typecheck", ["mypy", "."]),
        (".mypy.ini", "mypy", "typecheck", ["mypy", "."]),
        ("tox.ini", "tox", "test", ["tox"]),
        ("pytest.ini", "pytest", "test", ["pytest"]),
        (".eslintrc", "eslint", "linter", ["eslint", "."]),
        (".eslintrc.json", "eslint", "linter", ["eslint", "."]),
        (".eslintrc.js", "eslint", "linter", ["eslint", "."]),
        (".eslintrc.cjs", "eslint", "linter", ["eslint", "."]),
        (".eslintrc.yml", "eslint", "linter", ["eslint", "."]),
        (".eslintrc.yaml", "eslint", "linter", ["eslint", "."]),
        ("tsconfig.json", "tsc", "typecheck", ["tsc", "--noEmit"]),
    )
    for name, tool, kind, argv in markers:
        if _read_text(root, name) is None:
            continue
        _add(existing, seen, _existing(tool, kind, tool, name, list(argv) if argv else None))


def _scan_workflows(root: Path, existing: list[dict[str, Any]], seen: set[str]) -> dict[str, str]:
    texts: dict[str, str] = {}
    directories = (
        (".github/workflows", "github-actions"),
        (".forgejo/workflows", "forgejo-actions"),
    )
    for relative, tool in directories:
        for path in _directory_files(root, relative):
            source = f"{relative}/{path.name}"
            text = _read_text(root, source)
            if text is None:
                continue
            texts[source] = text
            _add(existing, seen, _existing(source, "ci", tool, source, None))
    return texts


def _scan_precommit(root: Path, existing: list[dict[str, Any]], seen: set[str]) -> None:
    for name in (".pre-commit-config.yaml", ".pre-commit-config.yml"):
        if _read_text(root, name) is None:
            continue
        _add(
            existing,
            seen,
            _existing(
                "pre-commit",
                "precommit",
                "pre-commit",
                name,
                ["pre-commit", "run", "--all-files"],
            ),
        )
        return


def _scan_lockfiles(root: Path, existing: list[dict[str, Any]], seen: set[str]) -> set[str]:
    found: set[str] = set()
    for name in sorted(_LOCKFILES):
        if _read_text(root, name) is None:
            continue
        found.add(name)
        _add(existing, seen, _existing(name, "lockfile", _LOCKFILES[name], name, None))
    return found


def _ci_runs_tests(texts: Mapping[str, str]) -> bool:
    for text in texts.values():
        lowered = text.lower()
        if any(marker in lowered for marker in _CI_TEST_MARKERS):
            return True
    return False


def _manifest_without_lockfile(root: Path, lockfiles: set[str]) -> bool:
    for manifest, wanted in _MANIFEST_LOCKS.items():
        if _read_text(root, manifest) is None:
            continue
        if not lockfiles.intersection(wanted):
            return True
    return False


def _suggestion(key: str) -> dict[str, Any]:
    priority, title, why, next_step = _CATALOGUE[key]
    return {
        "key": key,
        "priority": priority,
        "title": title,
        "why": why,
        "next": next_step,
    }


def _ordered(suggestions: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    by_key: dict[str, dict[str, Any]] = {}
    for item in suggestions:
        by_key.setdefault(str(item["key"]), dict(item))
    positions = {key: index for index, key in enumerate(_CATALOGUE_ORDER)}

    def order(key: str) -> tuple[int, int]:
        priority = by_key[key].get("priority")
        rank = _PRIORITY_RANK.get(priority) if isinstance(priority, str) else None
        return (
            rank if rank is not None else len(_PRIORITY_RANK),
            positions.get(key, len(positions)),
        )

    return [by_key[key] for key in sorted(by_key, key=order)]


def scan_project(repo_root: Path) -> dict[str, Any]:
    """Read the repository's check configuration; run nothing."""

    root = Path(repo_root).resolve()
    existing: list[dict[str, Any]] = []
    seen: set[str] = set()

    _scan_pyproject(root, existing, seen)
    _scan_package_json(root, existing, seen)
    _scan_makefile(root, existing, seen)
    _scan_markers(root, existing, seen)
    workflows = _scan_workflows(root, existing, seen)
    _scan_precommit(root, existing, seen)
    lockfiles = _scan_lockfiles(root, existing, seen)

    kinds = {entry["kind"] for entry in existing}
    suggestions: list[dict[str, Any]] = []
    if "test" not in kinds:
        suggestions.append(_suggestion("no-test-runner"))
    if "linter" not in kinds:
        suggestions.append(_suggestion("no-linter"))
    if "typecheck" not in kinds:
        suggestions.append(_suggestion("no-type-check"))
    if "test" in kinds and workflows and not _ci_runs_tests(workflows):
        suggestions.append(_suggestion("tests-not-in-ci"))
    if _manifest_without_lockfile(root, lockfiles):
        suggestions.append(_suggestion("manifest-without-lockfile"))
    if "precommit" not in kinds:
        suggestions.append(_suggestion("no-precommit"))
    if "ci" not in kinds:
        suggestions.append(_suggestion("no-ci-config"))

    return {
        "schemaVersion": _SCHEMA_VERSION,
        "existing": sorted(existing, key=lambda entry: (entry["kind"], entry["key"])),
        "suggestions": _ordered(suggestions),
    }


def _state_path(store: QueueStore) -> Path:
    return store.directory / _STATE_NAME


def _state_prev_path(store: QueueStore) -> Path:
    return store.directory / f"{_STATE_NAME}.prev"


def _empty_state() -> dict[str, Any]:
    return {"schemaVersion": _SCHEMA_VERSION, "dismissed": [], "hidden": False}


def _validate_state(document: Any) -> dict[str, Any]:
    if not isinstance(document, dict):
        raise ChecksError("checks state must be an object")
    if document.get("schemaVersion") != _SCHEMA_VERSION:
        raise ChecksError(f"checks state must have schemaVersion {_SCHEMA_VERSION}")
    unknown = set(document) - {"schemaVersion", "dismissed", "hidden"}
    if unknown:
        raise ChecksError(f"checks state has unknown key {sorted(unknown)[0]}")
    dismissed = document.get("dismissed")
    if not isinstance(dismissed, list) or not all(
        isinstance(key, str) and key for key in dismissed
    ):
        raise ChecksError("checks state dismissed must be a list of suggestion keys")
    hidden = document.get("hidden")
    if not isinstance(hidden, bool):
        raise ChecksError("checks state hidden must be a boolean")
    return {"schemaVersion": _SCHEMA_VERSION, "dismissed": list(dismissed), "hidden": hidden}


def _corrupt_state(store: QueueStore, detail: str) -> ChecksError:
    path = _state_path(store)
    prev = _state_prev_path(store)
    try:
        _validate_state(json.loads(prev.read_bytes()))
    except OSError, ValueError:
        return ChecksError(
            f"corrupt checks state {path}: {detail}; no usable {prev} copy to restore from"
        )
    return ChecksError(f"corrupt checks state {path}: {detail}; restore it from {prev}")


def _read_state(store: QueueStore) -> dict[str, Any]:
    path = _state_path(store)
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return _empty_state()
    try:
        document = json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise _corrupt_state(store, str(exc)) from exc
    try:
        return _validate_state(document)
    except ChecksError as exc:
        raise _corrupt_state(store, str(exc)) from exc


def _write_state(store: QueueStore, state: dict[str, Any]) -> None:
    path = _state_path(store)
    prev = _state_prev_path(store)
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        raw = None
    if raw is not None:
        atomic_write_bytes(prev, raw)
    atomic_write_json(path, _validate_state(state))


@contextmanager
def _queue_locked(store: QueueStore) -> Iterator[None]:
    ensure_private_directory(store.directory)
    descriptor = os.open(store.directory / QueueStore.LOCK_NAME, os.O_RDWR | os.O_CREAT, _FILE_MODE)
    try:
        os.fchmod(descriptor, _FILE_MODE)
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
        finally:
            os.close(descriptor)


def _require_queue(store: QueueStore) -> None:
    if not store.path.is_file():
        raise ChecksError(f"no queue for {store.repo_root}; create one first")


def _configured_commands(config: Mapping[str, Any]) -> tuple[list[list[str]], bool]:
    gates = config.get("gates")
    if not isinstance(gates, Mapping):
        return [], True
    try:
        parsed = parse_gate_config(gates)
    except GateConfigError:
        return [], True
    commands = [list(command.argv) for command in (*parsed.quick, *parsed.full, *parsed.setup)]
    empty = not parsed.quick and not parsed.full
    return commands, empty


def _is_noop(argv: Sequence[str]) -> bool:
    if list(argv) in (["true"], [":"], ["exit", "0"]):
        return True
    if len(argv) == 3 and argv[0] in {"sh", "bash"} and argv[1] == "-c":
        return argv[2].strip().rstrip(";") in {"exit 0", "true", ":"}
    return False


def _gate_suggestions(config: Mapping[str, Any], directory: Path) -> list[dict[str, Any]]:
    commands, empty = _configured_commands(config)
    suggestions: list[dict[str, Any]] = []
    if empty:
        suggestions.append(_suggestion("no-gates-configured"))

    noops = [command for command in commands if _is_noop(command)]
    if noops:
        item = _suggestion("noop-gate")
        item["title"] = f"No-op gate: {' '.join(noops[0])}"
        suggestions.append(item)

    red: dict[str, int] = {}
    green: set[str] = set()
    green_without_command = False
    for row in GateRunLog(directory).rows():
        command = row.get("command")
        named = command if isinstance(command, str) and command else None
        if row.get("green") is True:
            if named is None:
                green_without_command = True
            else:
                green.add(named)
        elif row.get("green") is False and named is not None:
            red[named] = red.get(named, 0) + 1

    always_red = [
        command
        for command in (" ".join(argv) for argv in commands)
        if red.get(command, 0) >= 3 and not green_without_command and command not in green
    ]
    if always_red:
        item = _suggestion("gate-always-red")
        if len(always_red) == 1:
            item["title"] = f"Gate always red: {always_red[0]}"
        suggestions.append(item)
    return suggestions


def _repeated_tasks(store: QueueStore) -> list[dict[str, Any]]:
    """Inspection tasks still waiting in proposed, pending or held."""

    repeated: list[dict[str, Any]] = []
    for task in store.read().get("tasks") or []:
        if not isinstance(task, Mapping):
            continue
        if task.get("source") != "inspection" or task.get("state") not in _REPEATED_STATES:
            continue
        repeated.append(
            {
                "taskId": task.get("id"),
                "title": task.get("title"),
                "state": task.get("state"),
                "source": task.get("source"),
            }
        )
    return repeated


def _inspection_config(store: QueueStore) -> Mapping[str, Any]:
    section = store.config().get("inspection")
    return section if isinstance(section, Mapping) else {}


def _registry_path(config: Mapping[str, Any]) -> str:
    value = config.get("registryPath", _DEFAULT_REGISTRY)
    if not isinstance(value, str) or not value.strip():
        return _DEFAULT_REGISTRY
    return value


def _window_days(config: Mapping[str, Any]) -> int:
    value = config.get("windowDays", _DEFAULT_WINDOW_DAYS)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return _DEFAULT_WINDOW_DAYS
    return value


def _registry_corrupt_suggestion(exc: Exception) -> dict[str, Any]:
    """One important item for a registry the guards module refused to repair."""

    message = str(exc)
    _, _, hint = message.partition("; ")
    if not hint:
        hint = "Restore the registry from version control, then scan again."
    return {
        "key": _REGISTRY_CORRUPT_KEY,
        "priority": "important",
        "title": "The guard registry is corrupt",
        "why": message,
        "next": hint,
    }


def _guard_suggestions(store: QueueStore) -> list[dict[str, Any]]:
    """Report each guard that did not hold; nothing is retired or changed here."""

    from .guards import GuardsError, did_not_hold, read_registry
    from .inspection import incidents

    config = _inspection_config(store)
    try:
        registry = read_registry(store.repo_root, _registry_path(config))
    except GuardsError as exc:
        return [_registry_corrupt_suggestion(exc)]
    rows = list(GateRunLog(store.directory).rows())
    found = incidents(rows, now=utc_now(), window_days=_window_days(config))
    suggestions: list[dict[str, Any]] = []
    for entry in did_not_hold(registry["guards"], cast(Any, found)):
        suggestions.append(
            {
                "key": f"{_GUARD_ITEM_PREFIX}{entry['guardId']}",
                "priority": "important",
                "title": f"A guard did not hold: {entry['title']}",
                "why": (
                    f"{entry['incidents']} matching failure(s) returned after this guard was added."
                ),
                "next": (
                    "Open the guard with `queue guards`, then retire it or ask for a stronger one."
                ),
            }
        )
    return suggestions


def build_report(env: Mapping[str, str], repo_root: Path) -> dict[str, Any]:
    """The scanner's view plus the queue's gates, gate runs and dismissals."""

    scanned = scan_project(repo_root)
    store = QueueStore(env, Path(repo_root))
    suggestions = list(scanned["suggestions"])
    dismissed: set[str] = set()
    hidden = False
    repeated: list[dict[str, Any]] | None = None
    if store.path.is_file():
        repeated = _repeated_tasks(store)
        suggestions.extend(_gate_suggestions(store.config(), store.directory))
        suggestions.extend(_guard_suggestions(store))
        state = _read_state(store)
        dismissed = set(state["dismissed"])
        hidden = state["hidden"]
    report_items: list[dict[str, Any]] = []
    for item in _ordered(suggestions):
        item["dismissed"] = item["key"] in dismissed
        report_items.append(item)
    report: dict[str, Any] = {
        "schemaVersion": _SCHEMA_VERSION,
        "existing": scanned["existing"],
        "suggestions": report_items,
        "hidden": hidden,
    }
    if repeated is not None:
        report["repeated"] = repeated
    return report


def write_report(env: Mapping[str, str], repo_root: Path, report: Mapping[str, Any]) -> Path | None:
    """Write ``checks-report.json`` when the repository has a queue."""

    store = QueueStore(env, Path(repo_root))
    if not store.path.is_file():
        return None
    path = store.directory / _REPORT_NAME
    atomic_write_json(path, dict(report))
    return path


_QUICK_KINDS = frozenset({"linter", "lint", "typecheck", "format-check", "format", "formatter"})
_FULL_KINDS = frozenset({"test", "tests"})


def _argv_of(entry: Mapping[str, Any]) -> list[str] | None:
    value = entry.get("argv")
    if isinstance(value, str) or not isinstance(value, Sequence) or not value:
        return None
    argv: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item:
            return None
        argv.append(item)
    return argv


def _configured_argv(phase: str, configured: Mapping[str, Any]) -> list[list[str]]:
    value = configured.get(phase)
    if isinstance(value, str) or not isinstance(value, Sequence):
        return []
    commands: list[list[str]] = []
    for command in value:
        argv = _argv_of({"argv": command})
        if argv is not None:
            commands.append(argv)
    return commands


def propose_gates(report: Mapping[str, Any], configured: Mapping[str, Any]) -> dict[str, Any]:
    """Propose gate commands from the checks the project already has.

    Configured commands stay first, in their phase and order. Candidates come
    only from ``report["existing"]`` entries that carry a usable ``argv``;
    linters and type checkers go to ``quick`` and the test runner goes to
    ``full``. A command already configured anywhere is not added again.
    """

    quick = _configured_argv("quick", configured)
    full = _configured_argv("full", configured)
    seen = {tuple(argv) for argv in (*quick, *full)}
    added: list[dict[str, Any]] = []

    existing = report.get("existing")
    if isinstance(existing, str) or not isinstance(existing, Sequence):
        existing = []
    for entry in existing:
        if not isinstance(entry, Mapping):
            continue
        kind = entry.get("kind")
        phase = "quick" if kind in _QUICK_KINDS else "full" if kind in _FULL_KINDS else None
        if phase is None:
            continue
        argv = _argv_of(entry)
        if argv is None or tuple(argv) in seen:
            continue
        seen.add(tuple(argv))
        (quick if phase == "quick" else full).append(argv)
        added.append(
            {
                "phase": phase,
                "argv": list(argv),
                "why": f"{kind} {entry.get('tool', '')} detected in {entry.get('source', '')}",
            }
        )

    return {"quick": quick, "full": full, "added": added}


def apply_gates(env: Mapping[str, str], repo_root: Path, proposal: Mapping[str, Any]) -> None:
    """Write ``proposal`` into the queue's gates, keeping its other settings.

    The proposal's ``quick`` and ``full`` lists replace those phases only;
    ``setup``, ``slots``, ``baseGate`` and ``timeoutSeconds`` survive. Nothing
    is executed.
    """

    store = QueueStore(env, Path(repo_root))
    _require_queue(store)
    gates = store.config().get("gates")
    merged: dict[str, Any] = dict(gates) if isinstance(gates, Mapping) else {}
    for phase in ("quick", "full"):
        if phase not in proposal:
            continue
        value = proposal[phase]
        if isinstance(value, str) or not isinstance(value, Sequence):
            raise ChecksError(f"proposal.{phase} must be a list of argv arrays")
        commands: list[list[str]] = []
        for command in value:
            argv = _argv_of({"argv": command})
            if argv is None:
                raise ChecksError(f"proposal.{phase} must contain non-empty argv arrays")
            commands.append(argv)
        merged[phase] = commands
    store.set_config("gates", merged)


def _dynamic_key(key: str) -> bool:
    """Whether *key* is shaped like one build_report adds from the guard registry."""

    return key == _REGISTRY_CORRUPT_KEY or key.startswith(_GUARD_ITEM_PREFIX)


def _current_suggestions(env: Mapping[str, str], repo_root: Path) -> dict[str, dict[str, Any]]:
    report = build_report(env, repo_root)
    return {str(item["key"]): item for item in report["suggestions"]}


def _known_key(env: Mapping[str, str], repo_root: Path, key: str) -> None:
    if key in _CATALOGUE:
        return
    if _dynamic_key(key) and key in _current_suggestions(env, repo_root):
        return
    raise ChecksError(f"unknown suggestion {key!r}")


def dismiss(env: Mapping[str, str], repo_root: Path, key: str) -> None:
    """Set a suggestion aside; it stays dismissed across scans."""

    _known_key(env, repo_root, key)
    store = QueueStore(env, Path(repo_root))
    _require_queue(store)
    with _queue_locked(store):
        state = _read_state(store)
        if key not in state["dismissed"]:
            state["dismissed"].append(key)
            _write_state(store, state)


def restore(env: Mapping[str, str], repo_root: Path, key: str) -> None:
    """Bring a dismissed suggestion back."""

    _known_key(env, repo_root, key)
    store = QueueStore(env, Path(repo_root))
    _require_queue(store)
    with _queue_locked(store):
        state = _read_state(store)
        if key in state["dismissed"]:
            state["dismissed"] = [item for item in state["dismissed"] if item != key]
            _write_state(store, state)


def suggestion_detail(env: Mapping[str, str], repo_root: Path, key: str) -> dict[str, Any]:
    """Describe one catalogue suggestion or one dynamic key in the current report."""

    if key in _CATALOGUE:
        return _suggestion(key)
    item = _current_suggestions(env, repo_root).get(key)
    if item is None or not _dynamic_key(key):
        raise ChecksError(f"unknown suggestion {key!r}")
    return {
        "key": key,
        "priority": item["priority"],
        "title": item["title"],
        "why": item["why"],
        "next": item["next"],
    }


def set_hidden(env: Mapping[str, str], repo_root: Path, hidden: bool) -> None:
    """Hide or show the report without touching a gate."""

    if not isinstance(hidden, bool):
        raise ChecksError("hidden must be a boolean")
    store = QueueStore(env, Path(repo_root))
    _require_queue(store)
    with _queue_locked(store):
        state = _read_state(store)
        if state["hidden"] != hidden:
            state["hidden"] = hidden
            _write_state(store, state)
