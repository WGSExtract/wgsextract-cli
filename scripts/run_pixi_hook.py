"""Run a commit check with this worktree's Pixi tools, or let Pixi supply them."""

from __future__ import annotations

import os
import shlex
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# These Python checks invoke a second tool. Never pick it up from a different
# worktree or the system if this environment is only partly installed.
REQUIRED = {
    "scripts/ci_gofmt.py": "gofmt",
    "scripts/check_ruff_modernization.py": "ruff",
    "scripts/ci_typecheck_platforms.py": "mypy",
}


def main() -> int:
    environment, tool, *args = sys.argv[1:]
    prefix = ROOT / ".pixi" / "envs" / environment
    bins = (
        [prefix, prefix / "Scripts", prefix / "Library/bin", prefix / "bin"]
        if os.name == "nt"
        else [prefix / "bin"]
    )

    def binary(name: str) -> Path | None:
        filename = f"{name}.exe" if os.name == "nt" else name
        for folder in bins:
            path = folder / filename
            if path.is_file() and os.access(path, os.X_OK):
                return path
        return None

    task = tool in {"typecheck-platforms", "zizmor"}
    if (prefix / "conda-meta").is_dir() and (not task or sys.version_info >= (3, 11)):
        command = [tool, *args]
        if task:
            # Keep the platform list and offline audit targets identical to CI.
            import tomllib

            with (ROOT / "pixi.toml").open("rb") as handle:
                tasks = tomllib.load(handle)["feature"]["lint"]["tasks"]
            command = [*shlex.split(tasks[tool]), *args]
        executable = binary(command[0])
        required = REQUIRED.get(command[1]) if len(command) > 1 else None
        if executable and (not required or binary(required)):
            path = os.pathsep.join([*map(str, bins), os.environ.get("PATH", "")])
            return subprocess.call(
                [str(executable), *command[1:]], env={**os.environ, "PATH": path}
            )

    run = ["pixi", "run", "--locked", "-e", environment]
    if not task:
        run.append("-x")
    return subprocess.call([*run, tool, *args])


if __name__ == "__main__":
    raise SystemExit(main())
