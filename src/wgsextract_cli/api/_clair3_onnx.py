"""Params for the experimental, offline Clair3 ONNX split stage."""

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ._params import Params, param


def _stage() -> Any:
    return param(
        help="Clair3 stage the tensors and model belong to.",
        choices=("pileup", "full_alignment"),
    )


@dataclass(frozen=True, kw_only=True)
class ToolsModelClair3OnnxParams(Params):
    """Export a verified Clair3 ONT checkpoint to ONNX locally (Linux x64)."""

    COMMAND = "tools model clair3-onnx"
    LOCAL_ONLY = True

    stage: str = _stage()
    checkpoint: Path = param(
        help="Local pileup.pt or full_alignment.pt from Clair3 Rerio SUP v400.",
        path="file",
    )
    output: Path = param(help="Destination ONNX graph.", path="file", writes=True)


@dataclass(frozen=True, kw_only=True)
class CallClair3OnnxParams(Params):
    """Predict Clair3 probabilities from precomputed tensors, using ONNX Runtime CPU."""

    COMMAND = "call clair3-onnx"
    LOCAL_ONLY = True

    stage: str = _stage()
    model: Path = param(help="Verified, locally exported ONNX graph.", path="file")
    tensors: Path = param(help="Clair3 2.0.5 ONT tensors in NPY format.", path="file")
    output: Path = param(
        help="Destination probability array (NPY).", path="file", writes=True
    )
    cpu_threads: int = param(1, help="Threads per ONNX Runtime CPU session.", minimum=1)
