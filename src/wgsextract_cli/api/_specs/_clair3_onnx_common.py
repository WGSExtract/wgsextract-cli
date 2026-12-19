"""Shared stage field for offline Clair3 ONNX calling and model export."""

from typing import Any

from wgsextract_cli.api._params import param


def _stage() -> Any:
    return param(
        help="Clair3 stage the tensors and model belong to.",
        choices=("pileup", "full_alignment"),
    )
