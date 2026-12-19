"""Task-owned Clair3 ONNX parameters with evaluated annotations."""

# Keep ONNX specs separate to preserve their evaluated annotations.
from dataclasses import dataclass
from pathlib import Path

from wgsextract_cli.api._params import Params, param
from wgsextract_cli.api._specs._clair3_onnx_common import _stage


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
