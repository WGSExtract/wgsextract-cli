"""Shared offline Clair3 ONNX validation and isolated worker execution."""

import platform
import sys
from pathlib import Path

from wgsextract_cli.core.pixi_tools import pixi_env_prefix, pixi_environment_argv
from wgsextract_cli.core.utils import (
    MissingDependencyError,
    UsageError,
    WGSExtractError,
    run_command,
)

_ONNX_PINS = {
    "pileup": "b108339113e88967638137a2a14a58697b975ac6f7df17a532ef63b595a7faa4",
    "full_alignment": "f25d547815e193e0bc053eca6c82b777700f5e2543b8d1b71443a9f78962d33e",
}
_WORKER = Path(__file__).resolve().parents[1] / "core" / "clair3_onnx_worker.py"
_INSTALL = "Install it explicitly with `pixi install --locked -e onnx`."


def _validate(
    stage: str, output: Path, inputs: tuple[Path, ...], *, export: bool
) -> None:
    if stage not in _ONNX_PINS:
        raise UsageError("Choose --stage pileup or full_alignment.")
    if sys.platform not in (("linux",) if export else ("linux", "win32")) or (
        platform.machine().lower() not in ("x86_64", "amd64")
    ):
        hosts = "Linux x64" if export else "Windows x64 and Linux x64"
        raise UsageError(
            f"Clair3 ONNX {'export' if export else 'inference'} needs {hosts}."
        )
    if output.is_dir():
        raise UsageError(f"Clair3 ONNX output path is a directory: {output}")
    for path in inputs:
        if not path.is_file():
            raise UsageError(f"Clair3 ONNX input file not found: {path}")
        if path.resolve() == output.resolve() or (
            output.exists() and path.samefile(output)
        ):
            raise UsageError(f"Clair3 ONNX output would overwrite an input: {output}")


def installed_onnx_python_argv() -> list[str] | None:
    """Use the exact optional interpreter, without installing or falling back."""
    argv = pixi_environment_argv("run", "onnx")
    if not argv or (prefix := pixi_env_prefix("onnx")) is None:
        return None
    python = prefix / ("python.exe" if sys.platform == "win32" else "bin/python")
    return [*argv, str(python)] if python.is_file() else None


def _environment() -> list[str]:
    argv = installed_onnx_python_argv()
    if not argv:
        raise MissingDependencyError(
            f"The optional ONNX environment is missing. {_INSTALL}"
        )
    return argv


def _worker(argv: list[str], *args: str | Path) -> None:
    completed = run_command(
        [*argv, "-I", "-B", _WORKER, *args], capture_output=True, check=False
    )
    if completed.returncode:
        error = completed.stderr.strip()
        if completed.returncode == 3:
            raise MissingDependencyError(
                f"ONNX environment is incomplete: {error} {_INSTALL}"
            )
        raise WGSExtractError(f"Clair3 ONNX failed: {error}")
