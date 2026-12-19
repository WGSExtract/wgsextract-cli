"""Clair3 ONNX task runners retain public dispatch and shared worker support."""

from pathlib import Path

import pytest

from wgsextract_cli import api
from wgsextract_cli.cli.parser import build_parser
from wgsextract_cli.commands import _clair3_onnx_common
from wgsextract_cli.commands.call import clair3_onnx
from wgsextract_cli.commands.tools import model_clair3_onnx


def test_call_clair3_onnx_dispatches_to_task_module(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[api.CallClair3OnnxParams] = []
    monkeypatch.setattr(clair3_onnx, "run_inference", seen.append)
    model, tensors = tmp_path / "model.onnx", tmp_path / "tensors.npy"
    output = tmp_path / "predictions.npy"
    params = api.CallClair3OnnxParams(
        stage="pileup", model=model, tensors=tensors, output=output
    )

    result = api.call.clair3_onnx(params)
    parser, _ = build_parser(lazy=True)
    args = parser.parse_args(
        [
            "call",
            "clair3-onnx",
            "--stage",
            "pileup",
            "--model",
            str(model),
            "--tensors",
            str(tensors),
            "--output",
            str(output),
        ]
    )
    args.func(args)

    assert result.status == "ok"
    assert len(seen) == 2
    assert all(item == params for item in seen)


def test_tools_model_clair3_onnx_dispatches_to_task_module(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[api.ToolsModelClair3OnnxParams] = []
    monkeypatch.setattr(model_clair3_onnx, "run_export", seen.append)
    checkpoint, output = tmp_path / "pileup.pt", tmp_path / "model.onnx"
    params = api.ToolsModelClair3OnnxParams(
        stage="pileup", checkpoint=checkpoint, output=output
    )

    result = api.tools.model_clair3_onnx(params)
    parser, _ = build_parser(lazy=True)
    args = parser.parse_args(
        [
            "tools",
            "model",
            "clair3-onnx",
            "--stage",
            "pileup",
            "--checkpoint",
            str(checkpoint),
            "--output",
            str(output),
        ]
    )
    args.func(args)

    assert result.status == "ok"
    assert len(seen) == 2
    assert all(item == params for item in seen)


def test_clair3_onnx_shared_worker_path_is_unchanged() -> None:
    from wgsextract_cli.core import clair3_onnx_worker

    assert _clair3_onnx_common._WORKER == Path(clair3_onnx_worker.__file__).resolve()
    assert clair3_onnx._worker is _clair3_onnx_common._worker
    assert model_clair3_onnx._worker is _clair3_onnx_common._worker
