"""The fake Pixi command, shared by subprocess and in-process callers."""

import json
import os
import shutil
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path


def run_pixi(
    state_file: Path, argv: Sequence[str], cwd: Path
) -> subprocess.CompletedProcess[str]:
    def success(stdout: str = "") -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(argv, 0, stdout, "")

    def fail(message: str) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(argv, 1, "", message + "\n")

    def norm(path: str | Path) -> str:
        return os.path.normcase(os.path.abspath(cwd / path))

    state = json.loads(state_file.read_text(encoding="utf-8"))
    sub, rest = argv[0], argv[1:]
    manifest, env, flags, command = None, "default", set(), []
    i = 0
    while i < len(rest):
        arg = rest[i]
        if arg == "--manifest-path":
            manifest, i = rest[i + 1], i + 2
        elif arg.startswith("--manifest-path="):
            manifest, i = arg.split("=", 1)[1], i + 1
        elif arg in ("-e", "--environment"):
            env, i = rest[i + 1], i + 2
        elif arg.startswith("--"):
            flags.add(arg)
            i += 1
        else:
            command = list(rest[i:])
            break

    manifest = manifest or next(
        (p / "pixi.toml" for p in (cwd, *cwd.parents) if (p / "pixi.toml").is_file()),
        None,
    )
    if manifest is None or (
        state["manifest"] is not None and norm(manifest) != norm(state["manifest"])
    ):
        return fail("Error: could not find a pixi workspace")
    if sub == "info":
        if state["info_stdout"] is not None:
            return success(state["info_stdout"] + "\n")
        envs = [{"name": n, "prefix": e["prefix"]} for n, e in state["envs"].items()]
        return success(json.dumps({"environments_info": envs}) + "\n")
    if env not in state["envs"]:
        return fail(f"Error: unknown environment '{env}'")
    prefix = state["envs"][env]["prefix"]
    marker = Path(prefix, "conda-meta", "pixi")
    if sub in ("install", "list", "run") and "--no-install" not in flags:
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text("{}", encoding="utf-8")
    if sub == "clean":
        if marker.is_file():
            marker.unlink()
    elif sub == "list":
        # Pixi sizes the app's editable "./" by walking the current directory.
        limit = state["list_walk_limit"]
        if (
            limit is not None
            and sum(len(files) for _, _, files in os.walk(cwd)) > limit
        ):
            return fail("pixi list: still sizing ./")
        if state["list_stdout"] is not None:
            return subprocess.CompletedProcess(
                argv, state["list_returncode"], state["list_stdout"] + "\n", ""
            )
        return success(
            json.dumps([{"name": p} for p in state["envs"][env]["locked"]]) + "\n"
        )
    elif sub == "run":
        if state["run_stdout"] is not None:
            return success(state["run_stdout"] + "\n")
        bins = ["Library/bin", "Scripts", "bin", "."] if os.name == "nt" else ["bin"]
        bins = bins if marker.is_file() else []
        path = os.pathsep.join(
            [os.path.join(prefix, b) for b in bins] + [os.environ.get("PATH", "")]
        )
        exe = shutil.which(command[0], path=path)
        if exe is None and command[0] == "python" and state["host_python"]:
            exe = sys.executable
        if exe is None:
            return fail(f"pixi: {command[0]}: command not found")
        environ = dict(
            os.environ, PATH=path, CONDA_PREFIX=prefix, PIXI_ENVIRONMENT_NAME=env
        )
        code = subprocess.run([exe, *command[1:]], env=environ, cwd=cwd).returncode
        # Match a wrapper shell's report of a signal.
        return subprocess.CompletedProcess(
            argv, 128 - code if code < 0 else code, "", ""
        )
    return success()


if __name__ == "__main__":
    result = run_pixi(Path(sys.argv[1]), sys.argv[2:], Path.cwd())
    sys.stdout.write(result.stdout)
    sys.stderr.write(result.stderr)
    sys.exit(result.returncode)
