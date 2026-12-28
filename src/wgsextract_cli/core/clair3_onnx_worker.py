"""Clair3 tensor inference and export in the isolated ONNX Python environment."""

from __future__ import annotations

import argparse
import hashlib
import io
import sys
from pathlib import Path
from typing import NamedTuple


class Stage(NamedTuple):
    shape: tuple[int, ...]
    dtype: str
    labels: int


STAGES = {
    "pileup": Stage((33, 18), "int32", 24),
    "full_alignment": Stage((89, 33, 8), "int8", 90),
}
_MAX_MODEL_BYTES = 16 << 20


def _verified_bytes(path: Path, expected: str) -> bytes:
    with path.open("rb") as stream:
        data = stream.read(_MAX_MODEL_BYTES + 1)
    if len(data) > _MAX_MODEL_BYTES or hashlib.sha256(data).hexdigest() != expected:
        raise ValueError(f"{path} does not match its pinned SHA-256.")
    return data


def export(stage: str, checkpoint: Path, digest: str, output: Path) -> None:
    import numpy as np
    import onnx
    import torch

    sys.path.insert(0, str(Path(sys.prefix) / "bin"))
    try:
        from clair3.model import Clair3_F, Clair3_P
    finally:
        sys.path.pop(0)

    spec = STAGES[stage]
    model_type = Clair3_P if stage == "pileup" else Clair3_F
    model = model_type(
        add_indel_length=stage == "full_alignment",
        predict=True,
        input_channels=spec.shape[-1],
    )
    weights = torch.load(
        io.BytesIO(_verified_bytes(checkpoint, digest)),
        weights_only=True,
        map_location="cpu",
    )
    torch.set_num_threads(1)
    torch.set_num_interop_threads(1)
    model.load_state_dict(weights.get("state_dict", weights))
    model.eval()
    with torch.no_grad():
        torch.onnx.export(
            model,
            torch.from_numpy(np.zeros((1, *spec.shape), dtype=spec.dtype)),
            str(output),
            input_names=["tensor"],
            output_names=["probabilities"],
            opset_version=17,
            dynamic_axes={"tensor": {0: "batch"}, "probabilities": {0: "batch"}},
            dynamo=False,
        )
    onnx.checker.check_model(str(output), full_check=True)


def infer(
    stage: str,
    graph: bytes,
    tensors: Path,
    output: Path,
    threads: int,
    *,
    batch_size: int = 64,
) -> None:
    import numpy as np
    import onnxruntime as ort

    spec = STAGES[stage]
    inputs = np.load(tensors, mmap_mode="r", allow_pickle=False)
    if not isinstance(inputs, np.ndarray):
        inputs.close()
        raise ValueError("Clair3 tensors must be a NumPy .npy array, not an archive.")
    if inputs.shape[1:] != spec.shape or inputs.dtype != np.dtype(spec.dtype):
        raise ValueError(
            f"{stage} requires a (N, {', '.join(map(str, spec.shape))}) "
            f"{spec.dtype} tensor array; got {inputs.shape} {inputs.dtype}."
        )
    options = ort.SessionOptions()
    options.intra_op_num_threads = threads
    options.inter_op_num_threads = 1
    session = ort.InferenceSession(graph, options, providers=["CPUExecutionProvider"])
    predictions = np.lib.format.open_memmap(
        output, dtype=np.float32, mode="w+", shape=(len(inputs), spec.labels)
    )
    for offset in range(0, len(inputs), batch_size):
        chunk = inputs[offset : offset + batch_size]
        (probabilities,) = session.run(["probabilities"], {"tensor": chunk})
        if (
            probabilities.shape != (len(chunk), spec.labels)
            or probabilities.dtype != np.float32
            or not np.isfinite(probabilities).all()
        ):
            raise ValueError(f"Unexpected {stage} probabilities in batch at {offset}.")
        predictions[offset : offset + len(chunk)] = probabilities
    predictions.flush()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("export", "infer"))
    parser.add_argument("stage", choices=STAGES)
    parser.add_argument("model", type=Path)
    parser.add_argument("digest")
    parser.add_argument("output", type=Path)
    parser.add_argument("--tensors", type=Path)
    parser.add_argument("--threads", type=int, default=1)
    args = parser.parse_args()
    if args.action == "infer" and args.tensors is None:
        parser.error("infer requires --tensors")
    try:
        if args.action == "export":
            export(args.stage, args.model, args.digest, args.output)
        else:
            infer(
                args.stage,
                _verified_bytes(args.model, args.digest),
                args.tensors,
                args.output,
                args.threads,
            )
    except ImportError as error:
        print(str(error), file=sys.stderr)
        return 3
    except (OSError, EOFError, ValueError, RuntimeError) as error:
        print(str(error), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
