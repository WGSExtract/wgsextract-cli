"""Task-owned Clair3 ONNX parameters with evaluated annotations."""

# Keep ONNX specs separate to preserve their evaluated annotations.
from dataclasses import dataclass
from pathlib import Path

from wgsextract_cli.api._params import Params, param
from wgsextract_cli.api._specs._clair3_onnx_common import _stage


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
