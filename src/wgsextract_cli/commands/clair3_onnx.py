"""Offline export and CPU inference for the experimental Clair3 split stage."""

import hashlib
import platform
import sys
from pathlib import Path

from wgsextract_cli.api._clair3_onnx import (
    CallClair3OnnxParams,
    ToolsModelClair3OnnxParams,
)
from wgsextract_cli.commands.vcf.clair3_models import pinned_models
from wgsextract_cli.core.atomic_output import atomic_output
from wgsextract_cli.core.paths import expand_path
from wgsextract_cli.core.pixi_tools import pixi_env_prefix, pixi_environment_argv
from wgsextract_cli.core.results import current_result
from wgsextract_cli.core.utils import (
    MissingDependencyError,
    UsageError,
    WGSExtractError,
    run_command,
)

_MODEL = "r1041_e82_400bps_sup_v400"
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


def run_export(params: ToolsModelClair3OnnxParams) -> None:
    checkpoint = Path(expand_path(params.checkpoint)).absolute()
    output = Path(expand_path(params.output)).absolute()
    _validate(params.stage, output, (checkpoint,), export=True)
    digest = _ONNX_PINS[params.stage]
    pin = pinned_models()[_MODEL]["files"]
    assert isinstance(pin, dict)
    checkpoint_digest = pin[f"{params.stage}.pt"]
    argv = _environment()
    output.parent.mkdir(parents=True, exist_ok=True)
    with atomic_output(output, retire_indexes=False) as staged:
        _worker(argv, "export", params.stage, checkpoint, checkpoint_digest, staged)
        actual = hashlib.sha256(Path(staged).read_bytes()).hexdigest()
        if actual != digest:
            raise WGSExtractError(
                f"Exported {params.stage} graph has SHA-256 {actual}, not the "
                f"pinned {digest}. No model was published. {_INSTALL}"
            )
    result = current_result()
    result.add_output(output, "onnx_model")
    result.add_metrics(checkpoint_sha256=checkpoint_digest, onnx_sha256=digest)


def run_inference(params: CallClair3OnnxParams) -> None:
    if params.stage not in _ONNX_PINS:
        raise UsageError("Choose --stage pileup or full_alignment.")
    run_tensor_inference(params, graph_sha256=_ONNX_PINS[params.stage])


def run_tensor_inference(params: CallClair3OnnxParams, *, graph_sha256: str) -> None:
    """Run the isolated CPU worker using a caller-supplied trusted graph pin."""
    model = Path(expand_path(params.model)).absolute()
    tensors = Path(expand_path(params.tensors)).absolute()
    output = Path(expand_path(params.output)).absolute()
    _validate(params.stage, output, (model, tensors), export=False)
    if params.cpu_threads < 1:
        raise UsageError("Clair3 ONNX needs at least one CPU thread.")
    argv = _environment()
    output.parent.mkdir(parents=True, exist_ok=True)
    with atomic_output(output, retire_indexes=False) as staged:
        _worker(
            argv,
            "infer",
            params.stage,
            model,
            graph_sha256,
            staged,
            "--tensors",
            tensors,
            "--threads",
            str(params.cpu_threads),
        )
    result = current_result()
    result.add_output(output, "clair3_probabilities")
    result.add_metrics(
        onnx_sha256=graph_sha256, execution_provider="CPUExecutionProvider"
    )
