"""Check both packaged Agent Routing installs offline after the frozen CI sync."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def run(*args: str, cwd: Path, env: dict[str, str]) -> str:
    result = subprocess.run(
        args, cwd=cwd, env=env, stdout=subprocess.PIPE, text=True, timeout=120, check=True
    )
    return result.stdout.strip()


def check_install(artifact: Path, root: Path, version: str, revision: str) -> None:
    home = root / "home"
    home.mkdir(parents=True)
    venv = root / "venv"
    binary = venv / "bin"
    build_env = {**os.environ, "UV_PROJECT_ENVIRONMENT": str(venv)}
    build_env.pop("VIRTUAL_ENV", None)
    # Seed only the locked runtime dependencies. The project itself must come
    # from the local artifact, never an editable checkout or index candidate.
    run(
        "uv",
        "sync",
        "--offline",
        "--quiet",
        "--frozen",
        "--no-install-project",
        "--no-dev",
        "--python",
        sys.executable,
        cwd=ROOT,
        env=build_env,
    )
    run(
        "uv",
        "pip",
        "install",
        "--offline",
        "--python",
        str(binary / "python"),
        "--no-deps",
        str(artifact),
        cwd=root,
        env=build_env,
    )
    run(
        "uv",
        "pip",
        "check",
        "--offline",
        "--python",
        str(binary / "python"),
        cwd=root,
        env=build_env,
    )
    env = {"HOME": str(home), "PATH": f"{binary}:/usr/bin:/bin"}
    cli = str(binary / "pitwall")
    if run(cli, "--version", cwd=root, env=env) != version:
        raise RuntimeError(f"{artifact.name}: unexpected CLI version")
    report = json.loads(
        run(cli, "agents", "doctor", "--installation-only", "--json", cwd=root, env=env)
    )
    build = next(check for check in report["checks"] if check["id"] == "runtime.build")
    details = build["details"]
    if (
        not report["modes"]["installationOnly"]
        or report["modes"]["sourceMode"]
        or report["summary"]["fail"]
        or build["status"] != "PASS"
        or details["packageVersion"] != version
        or details["buildRevision"] != revision
        or Path(details["executable"]) != Path(cli).resolve()
    ):
        raise RuntimeError(f"{artifact.name}: unexpected installed build {build}")
    print(f"{artifact.name}: {version} {revision} installed doctor passed", flush=True)


def main() -> None:
    version = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
    revision = run("git", "rev-parse", "--verify", "HEAD", cwd=ROOT, env=dict(os.environ))
    with tempfile.TemporaryDirectory(prefix="pitwall-artifacts-") as tmp:
        root = Path(tmp).resolve()
        dist = root / "dist"
        run(
            "uv",
            "build",
            "--offline",
            "--no-build-isolation",
            "--out-dir",
            str(dist),
            cwd=ROOT,
            env={**os.environ, "VIRTUAL_ENV": sys.prefix},
        )
        for kind, pattern in (("wheel", "*.whl"), ("sdist", "*.tar.gz")):
            (artifact,) = dist.glob(pattern)
            check_install(artifact, root / kind, version, revision)


if __name__ == "__main__":
    main()
