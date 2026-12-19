"""Exercise the ONNX stage with synthetic graphs or synthetic Clair3 weights."""

import argparse
import hashlib
import subprocess
import sys
from pathlib import Path

import numpy as np

_WORKER = (
    Path(__file__).resolve().parents[2]
    / "src/wgsextract_cli/core/clair3_onnx_worker.py"
)
_SMOKE_STAGES = [
    ("pileup", (33, 18), "int32", 24),
    ("full_alignment", (89, 33, 8), "int8", 90),
]


def _worker(*args: str | Path) -> None:
    subprocess.run(
        [sys.executable, "-I", "-B", str(_WORKER), *map(str, args)], check=True
    )


def _make_stage(
    output: Path, stage: str, shape: tuple[int, ...], dtype: str, labels: int
) -> None:
    from onnx import TensorProto, helper

    tensor_type = TensorProto.INT32 if dtype == "int32" else TensorProto.INT8
    axes = list(range(1, len(shape) + 1))
    graph = helper.make_graph(
        [
            helper.make_node("Cast", ["tensor"], ["floats"], to=TensorProto.FLOAT),
            helper.make_node("ReduceSum", ["floats", "axes"], ["sum"], keepdims=0),
            helper.make_node("Unsqueeze", ["sum", "column"], ["per_row"]),
            helper.make_node("Add", ["per_row", "offsets"], ["probabilities"]),
        ],
        f"synthetic-{stage}",
        [helper.make_tensor_value_info("tensor", tensor_type, ["N", *shape])],
        [
            helper.make_tensor_value_info(
                "probabilities", TensorProto.FLOAT, ["N", labels]
            )
        ],
        [
            helper.make_tensor("axes", TensorProto.INT64, [len(axes)], axes),
            helper.make_tensor("column", TensorProto.INT64, [1], [1]),
            helper.make_tensor(
                "offsets", TensorProto.FLOAT, [labels], list(range(labels))
            ),
        ],
    )
    model = helper.make_model(graph, opset_imports=[helper.make_opsetid("", 17)])
    data = model.SerializeToString()
    model_path = output / f"synthetic {stage}.onnx"
    model_path.write_bytes(data)
    values = np.arange(65, dtype=dtype)
    inputs = np.zeros((len(values), *shape), dtype=dtype)
    inputs.reshape(len(values), -1)[:, 0] = values
    inputs_path = output / f"input {stage}.npy"
    np.save(inputs_path, inputs, allow_pickle=False)


def _smoke_stage(output: Path, stage: str, labels: int) -> None:
    from wgsextract_cli.api._specs.call_clair3_onnx import CallClair3OnnxParams
    from wgsextract_cli.commands.call.clair3_onnx import run_tensor_inference

    model_path = output / f"synthetic {stage}.onnx"
    inputs_path = output / f"input {stage}.npy"
    prediction = output / f"output {stage}.prediction"
    prediction.write_bytes(b"previous output")
    rejected = subprocess.run(
        [
            sys.executable,
            "-m",
            "wgsextract_cli",
            "call",
            "clair3-onnx",
            "--stage",
            stage,
            "--model",
            str(model_path),
            "--tensors",
            str(inputs_path),
            "--output",
            str(prediction),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    if not rejected.returncode or "pinned SHA-256" not in rejected.stderr:
        raise RuntimeError(
            f"The CLI did not reject the synthetic graph: {rejected.stderr}"
        )
    assert prediction.read_bytes() == b"previous output"
    run_tensor_inference(
        CallClair3OnnxParams(
            stage=stage, model=model_path, tensors=inputs_path, output=prediction
        ),
        graph_sha256=hashlib.sha256(model_path.read_bytes()).hexdigest(),
    )
    np.testing.assert_array_equal(
        np.load(prediction, allow_pickle=False),
        np.arange(65)[:, None] + np.arange(labels),
    )


def parity(output: Path) -> None:
    import torch

    sys.path.insert(0, str(Path(sys.prefix) / "bin"))
    from clair3.model import Clair3_F, Clair3_P

    torch.manual_seed(1120)
    torch.set_num_threads(1)
    rng = np.random.default_rng(1120)
    for kind, cls, shape, dtype, heads in [
        ("pileup", Clair3_P, (33, 18), "int32", (21, 3)),
        ("full_alignment", Clair3_F, (89, 33, 8), "int8", (21, 3, 33, 33)),
    ]:
        weights = output / f"{kind}.pt"
        graph = output / f"{kind}.onnx"
        tensors = output / f"{kind}.npy"
        predictions = output / f"{kind}.prediction"
        model = cls(
            add_indel_length=len(heads) == 4, predict=True, input_channels=shape[-1]
        ).eval()
        torch.save(model.state_dict(), weights)
        _worker(
            "export",
            kind,
            weights,
            hashlib.sha256(weights.read_bytes()).hexdigest(),
            graph,
        )
        values = rng.integers(-20, 20, size=(3, *shape), dtype=dtype)
        np.save(tensors, values, allow_pickle=False)
        _worker(
            "infer",
            kind,
            graph,
            hashlib.sha256(graph.read_bytes()).hexdigest(),
            predictions,
            "--tensors",
            tensors,
        )
        with torch.inference_mode():
            native = model(torch.from_numpy(values)).numpy()
        ort = np.load(predictions, allow_pickle=False)
        np.testing.assert_allclose(ort, native, atol=1e-5, rtol=0)
        for expected, actual in zip(
            np.split(native, np.cumsum(heads)[:-1], axis=1),
            np.split(ort, np.cumsum(heads)[:-1], axis=1),
            strict=True,
        ):
            np.testing.assert_array_equal(
                expected.argmax(axis=1), actual.argmax(axis=1)
            )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument(
        "--make-smoke", action="store_true", help="Make synthetic test graphs."
    )
    modes.add_argument(
        "--parity", action="store_true", help="Compare to Clair3 on Linux."
    )
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    if args.parity:
        parity(args.output)
    else:
        for stage, shape, dtype, labels in _SMOKE_STAGES:
            if args.make_smoke:
                _make_stage(args.output, stage, shape, dtype, labels)
            else:
                _smoke_stage(args.output, stage, labels)
