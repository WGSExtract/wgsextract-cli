"""CPU inference for the experimental Clair3 ONNX split stage."""

from pathlib import Path

from wgsextract_cli.api._specs.call_clair3_onnx import CallClair3OnnxParams
from wgsextract_cli.commands._clair3_onnx_common import (
    _ONNX_PINS,
    _environment,
    _validate,
    _worker,
)
from wgsextract_cli.core.atomic_output import atomic_output
from wgsextract_cli.core.paths import expand_path
from wgsextract_cli.core.results import current_result
from wgsextract_cli.core.utils import UsageError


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
