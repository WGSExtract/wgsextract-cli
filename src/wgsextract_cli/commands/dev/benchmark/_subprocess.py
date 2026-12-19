"""Benchmark subprocess execution and platform-activity helpers, decoupled from CLI dispatch."""

from __future__ import annotations

import os
import platform
import subprocess
import sys
from contextlib import ExitStack
from pathlib import Path
from typing import IO, Any, TextIO, TypeVar, cast

from wgsextract_cli.api._runtime import Cancelled, checkpoint
from wgsextract_cli.core.process_registry import proc_registry, terminate_trees
from wgsextract_cli.core.workspace_activity import forward_workspace_admission

_T = TypeVar("_T")


def _execution_attr(name: str, default: _T) -> _T:
    """Honor monkeypatches applied to ``commands.dev.benchmark.execution`` when loaded."""
    execution = sys.modules.get(f"{__package__}.execution")
    if execution is not None and hasattr(execution, name):
        return cast(_T, getattr(execution, name))
    return default


def _subprocess_env() -> dict[str, str]:
    env = os.environ.copy()
    src_dir = Path(__file__).resolve().parents[3]
    existing = env.get("PYTHONPATH")
    env["PYTHONPATH"] = f"{src_dir}{os.pathsep}{existing}" if existing else str(src_dir)
    return env


class _BenchmarkStepDraining(Cancelled):
    def __init__(self, process: subprocess.Popen[Any]) -> None:
        super().__init__("Cancelled.")
        self.process = process


def _run_cli_subprocess(
    command: list[str],
    stderr_log: Path,
    *,
    stdout_log: Path | None = None,
    stdin_file: Path | None = None,
    stdout_file: Path | None = None,
    text: bool = False,
) -> subprocess.CompletedProcess[object]:
    checkpoint_fn = _execution_attr("checkpoint", checkpoint)
    registry = _execution_attr("proc_registry", proc_registry)
    terminate_fn = _execution_attr("terminate_trees", terminate_trees)
    forward_fn = _execution_attr(
        "forward_workspace_admission", forward_workspace_admission
    )
    env_fn = _execution_attr("_subprocess_env", _subprocess_env)

    with ExitStack() as stack:
        stdin: IO[bytes] | None = (
            stack.enter_context(open(stdin_file, "rb")) if stdin_file else None
        )
        if stdout_file:
            stdout: IO[bytes] | TextIO | None = stack.enter_context(
                open(stdout_file, "wb")
            )
        elif stdout_log:
            stdout = stack.enter_context(
                open(stdout_log, "w", encoding="utf-8", newline="\n")
            )
        else:
            stdout = None
        stderr = stack.enter_context(
            open(stderr_log, "w", encoding="utf-8", newline="\n")
        )
        checkpoint_fn()
        key = f"benchmark {stderr_log.resolve()}"
        process = registry.spawn(
            key,
            forward_fn(command),
            stdin=stdin,
            stdout=stdout,
            stderr=stderr,
            text=text,
            env=env_fn(),
        )
        try:
            while True:
                checkpoint_fn()
                try:
                    returncode = process.wait(timeout=0.1)
                    break
                except subprocess.TimeoutExpired:
                    pass
            if sys.platform == "win32":
                registry.wait_for_descendants(process, checkpoint_fn)
                checkpoint_fn()
        except BaseException as error:
            terminate_fn([process])
            if isinstance(error, Cancelled) and registry.has_live_windows_job(process):
                raise _BenchmarkStepDraining(process) from error
            raise
        finally:
            registry.unregister_process(key, process)
        checkpoint_fn()
        return subprocess.CompletedProcess(command, returncode)


def _tool_active_for_benchmark(tool: str, path: str | None) -> bool:
    if path is None:
        return False
    if tool == "sambamba":
        platform_mod = _execution_attr("platform", platform)
        return bool(platform_mod.system() != "Darwin")
    return True
