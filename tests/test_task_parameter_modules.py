"""Task-owned extraction and Clair3 ONNX specs retain public parameter identity."""

from dataclasses import fields
from pathlib import Path
from types import ModuleType
from typing import get_type_hints

import pytest

from wgsextract_cli import api
from wgsextract_cli.api._specs import (
    call,
    call_clair3_onnx,
    consensus,
    tools_model_clair3_onnx,
)
from wgsextract_cli.api._specs.reads import extract
from wgsextract_cli.server.operation_specs import find_spec


@pytest.mark.parametrize(
    ("task", "owner", "name", "command"),
    [
        ("reads", extract, "ReadsExtractParams", "reads extract"),
        ("consensus", consensus, "ConsensusMtParams", "consensus mt"),
        ("call", call, "CallMtParams", "call mt"),
        ("call", call, "CallYParams", "call y"),
        ("call", call_clair3_onnx, "CallClair3OnnxParams", "call clair3-onnx"),
        (
            "tools",
            tools_model_clair3_onnx,
            "ToolsModelClair3OnnxParams",
            "tools model clair3-onnx",
        ),
    ],
)
def test_task_specs_preserve_public_parameter_exports(
    task: str, owner: ModuleType, name: str, command: str
) -> None:
    params = getattr(owner, name)
    assert params is getattr(api, name)
    assert params is getattr(getattr(api, task), name)
    assert params.__module__ == owner.__name__
    assert params.COMMAND == command
    if not params.LOCAL_ONLY:
        assert find_spec(command.replace(" ", "/")).params is params


@pytest.mark.parametrize(
    ("name", "field"),
    [
        ("ReadsExtractParams", "input"),
        ("ConsensusMtParams", "input"),
        ("CallMtParams", "input"),
        ("CallYParams", "input"),
        ("CallClair3OnnxParams", "model"),
        ("ToolsModelClair3OnnxParams", "checkpoint"),
    ],
)
def test_task_specs_resolve_constructor_annotations(name: str, field: str) -> None:
    assert get_type_hints(getattr(api, name).__init__)[field] is Path


def test_task_specs_preserve_annotation_evaluation() -> None:
    assert {f.name: f.type for f in fields(call.CallMtParams)}["input"] == "Path"
    assert {f.name: f.type for f in fields(consensus.ConsensusMtParams)}[
        "input"
    ] == "Path"
    assert {f.name: f.type for f in fields(extract.ReadsExtractParams)}[
        "input"
    ] == "Path"
    assert {f.name: f.type for f in fields(call_clair3_onnx.CallClair3OnnxParams)}[
        "model"
    ] is Path
    assert {
        f.name: f.type
        for f in fields(tools_model_clair3_onnx.ToolsModelClair3OnnxParams)
    }["checkpoint"] is Path
