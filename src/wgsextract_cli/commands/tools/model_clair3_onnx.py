"""Offline export of pinned Clair3 checkpoints to ONNX models."""

import hashlib
from pathlib import Path

from wgsextract_cli.api._specs.tools_model_clair3_onnx import ToolsModelClair3OnnxParams
from wgsextract_cli.commands._clair3_onnx_common import (
    _INSTALL,
    _ONNX_PINS,
    _environment,
    _validate,
    _worker,
)
from wgsextract_cli.commands.call.clair3_models import pinned_models
from wgsextract_cli.core.atomic_output import atomic_output
from wgsextract_cli.core.paths import expand_path
from wgsextract_cli.core.results import current_result
from wgsextract_cli.core.utils import WGSExtractError

_MODEL = "r1041_e82_400bps_sup_v400"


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
