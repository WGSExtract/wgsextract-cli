import os
import platform as platform
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

from wgsextract_cli.api._runtime import Cancelled as Cancelled
from wgsextract_cli.api._runtime import checkpoint as checkpoint
from wgsextract_cli.commands.dev.benchmark._subprocess import (
    _BenchmarkStepDraining as _BenchmarkStepDraining,
)
from wgsextract_cli.commands.dev.benchmark._subprocess import (
    _run_cli_subprocess as _run_cli_subprocess,
)
from wgsextract_cli.commands.dev.benchmark._subprocess import (
    _subprocess_env as _subprocess_env,
)
from wgsextract_cli.commands.dev.benchmark._subprocess import (
    _tool_active_for_benchmark as _tool_active_for_benchmark,
)
from wgsextract_cli.core import online_only
from wgsextract_cli.core.benchmark_models import (
    BenchmarkJob,
    BenchmarkResult,
    _name_with_command_label,
)
from wgsextract_cli.core.config import config_args
from wgsextract_cli.core.process_registry import (
    proc_registry as proc_registry,
)
from wgsextract_cli.core.process_registry import (
    terminate_trees as terminate_trees,
)
from wgsextract_cli.core.workspace_activity import (
    forward_workspace_admission as forward_workspace_admission,
)


def _cli_command(job: BenchmarkJob, command_args: list[str]) -> list[str]:
    command = [
        sys.executable,
        "-m",
        "wgsextract_cli.main",
        "--parent-pid",
        str(os.getpid()),
        *config_args(keep_awake=job.keep_awake),
        *online_only.child_args(),
    ]
    if job.debug:
        command.append("--debug")
    elif job.quiet:
        command.append("--quiet")
    command += command_args
    if job.threads is not None:
        command += ["--threads", str(job.threads)]
    if job.memory is not None:
        command += ["--memory", str(job.memory)]
    return command


def _cli_step_context(
    job: BenchmarkJob,
    slug: str,
    command_args: list[str],
    output_dir: Path,
    logs_dir: Path,
) -> tuple[Path, Path, list[str]]:
    output_dir.mkdir(parents=True, exist_ok=True)
    logs_dir.mkdir(parents=True, exist_ok=True)
    stdout_log = logs_dir / f"{slug}.stdout.log"
    stderr_log = logs_dir / f"{slug}.stderr.log"
    command = _cli_command(job, command_args)
    return stdout_log, stderr_log, command


def _cli_step_result(
    *,
    name: str,
    slug: str,
    command_args: list[str],
    command_label: str | None,
    seconds: float,
    command: list[str],
    output_dir: Path,
    stdout_log: Path,
    stderr_log: Path,
    returncode: int,
    expected_outputs: list[Path],
) -> BenchmarkResult:
    missing = [str(path) for path in expected_outputs if not path.exists()]
    status = "PASS" if returncode == 0 and not missing else "FAIL"
    error = None
    if returncode != 0:
        error = f"Command exited with status {returncode}."
    elif missing:
        error = "Missing expected output(s): " + ", ".join(missing)

    return BenchmarkResult(
        name=_name_with_command_label(name, command_args, command_label),
        slug=slug,
        status=status,
        seconds=seconds,
        command=command,
        output_dir=str(output_dir),
        stdout_log=str(stdout_log),
        stderr_log=str(stderr_log),
        returncode=returncode,
        expected_outputs=[str(path) for path in expected_outputs],
        error=error,
    )


def _completed_cli_step_result(
    *,
    name: str,
    slug: str,
    command_args: list[str],
    command_label: str | None,
    start: float,
    completed: subprocess.CompletedProcess[object],
    command: list[str],
    output_dir: Path,
    stdout_log: Path,
    stderr_log: Path,
    expected_outputs: list[Path],
) -> BenchmarkResult:
    return _cli_step_result(
        name=name,
        slug=slug,
        command_args=command_args,
        command_label=command_label,
        seconds=time.perf_counter() - start,
        command=command,
        output_dir=output_dir,
        stdout_log=stdout_log,
        stderr_log=stderr_log,
        returncode=completed.returncode,
        expected_outputs=expected_outputs,
    )


def _run_cli_step_with_io(
    job: BenchmarkJob,
    name: str,
    slug: str,
    command_args: list[str],
    output_dir: Path,
    logs_dir: Path,
    expected_outputs: list[Path],
    command_label: str | None = None,
    stdin_file: Path | None = None,
    stdout_file: Path | None = None,
    stdout_log_text: str | None = None,
    text: bool = False,
) -> BenchmarkResult:
    stdout_log, stderr_log, command = _cli_step_context(
        job, slug, command_args, output_dir, logs_dir
    )
    start = time.perf_counter()
    completed = _run_cli_subprocess(
        command,
        stderr_log,
        stdout_log=None if stdout_file else stdout_log,
        stdin_file=stdin_file,
        stdout_file=stdout_file,
        text=text,
    )
    if stdout_log_text is not None:
        stdout_log.write_text(stdout_log_text, encoding="utf-8", newline="\n")
    return _completed_cli_step_result(
        name=name,
        slug=slug,
        command_args=command_args,
        command_label=command_label,
        start=start,
        completed=completed,
        command=command,
        output_dir=output_dir,
        stdout_log=stdout_log,
        stderr_log=stderr_log,
        expected_outputs=expected_outputs,
    )


def _run_cli_step(
    job: BenchmarkJob,
    name: str,
    slug: str,
    command_args: list[str],
    output_dir: Path,
    logs_dir: Path,
    expected_outputs: list[Path],
    command_label: str | None = None,
) -> BenchmarkResult:
    return _run_cli_step_with_io(
        job,
        name,
        slug,
        command_args,
        output_dir,
        logs_dir,
        expected_outputs,
        command_label,
        text=True,
    )


def _run_internal_step(
    name: str,
    slug: str,
    output_dir: Path,
    func: Callable[[], object],
    expected_outputs: list[Path],
) -> BenchmarkResult:
    output_dir.mkdir(parents=True, exist_ok=True)
    start = time.perf_counter()
    error = None
    try:
        func()
    except Exception as exc:
        error = str(exc)
    seconds = time.perf_counter() - start
    missing = [str(path) for path in expected_outputs if not path.exists()]
    if missing:
        missing_text = "Missing expected output(s): " + ", ".join(missing)
        error = f"{error}; {missing_text}" if error else missing_text
    status = "PASS" if error is None else "FAIL"
    return BenchmarkResult(
        name=name,
        slug=slug,
        status=status,
        seconds=seconds,
        command=["internal", slug],
        output_dir=str(output_dir),
        expected_outputs=[str(path) for path in expected_outputs],
        error=error,
    )


def _skipped_result(
    name: str, slug: str, output_dir: Path, reason: str
) -> BenchmarkResult:
    return BenchmarkResult(
        name=name,
        slug=slug,
        status="SKIP",
        seconds=0.0,
        command=[],
        output_dir=str(output_dir),
        error=reason,
    )


def _missing_optional_tool_result(
    tool: str, slug: str, output_dir: Path
) -> BenchmarkResult:
    return _skipped_result(
        f"Optional {tool} benchmark",
        slug,
        output_dir,
        f"Optional tool is not installed or not active for this platform: {tool}.",
    )
