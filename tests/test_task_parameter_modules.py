"""Task-owned specs retain public parameter identity and runtime annotations."""

from dataclasses import fields
from pathlib import Path
from types import ModuleType
from typing import get_type_hints

import pytest

from wgsextract_cli import api
from wgsextract_cli.api._specs import (
    annotate,
    call,
    call_clair3_onnx,
    call_variants,
    consensus,
    tools_model_clair3_onnx,
)
from wgsextract_cli.api._specs.reads import extract
from wgsextract_cli.commands.call import extract as call_extract
from wgsextract_cli.commands.consensus import mt
from wgsextract_cli.commands.reads import extract as reads_extract
from wgsextract_cli.commands.reads import region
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


@pytest.mark.parametrize(
    ("owner", "name", "task"),
    [
        (call_variants, "CallAllParams", "call"),
        (call_variants, "CallSmallParams", "call"),
        (call_variants, "CallCnvParams", "call"),
        (call_variants, "CallSvParams", "call"),
        (call_variants, "CallPhaseParams", "call"),
        (call_variants, "CallImputeParams", "call"),
        (call_variants, "VcfSnpParams", "vcf"),
        (annotate, "AnnotateCustomParams", "annotate"),
        (annotate, "AnnotateClinvarParams", "annotate"),
        (annotate, "AnnotateRevelParams", "annotate"),
        (annotate, "AnnotatePhylopParams", "annotate"),
        (annotate, "AnnotateCaddParams", "annotate"),
        (annotate, "AnnotateGerpParams", "annotate"),
        (annotate, "AnnotateGnomadParams", "annotate"),
        (annotate, "AnnotateGnomadSvParams", "annotate"),
        (annotate, "AnnotateSpliceaiParams", "annotate"),
        (annotate, "AnnotateAlphamissenseParams", "annotate"),
        (annotate, "AnnotateGtexParams", "annotate"),
        (annotate, "AnnotateRegulatoryParams", "annotate"),
        (annotate, "AnnotatePharmgkbParams", "annotate"),
        (annotate, "AnnotateChainParams", "annotate"),
        (annotate, "AnnotateVepParams", "annotate"),
        (consensus, "ConsensusApplyParams", "consensus"),
    ],
)
def test_vcf_task_specs_preserve_exports_and_constructor_annotations(
    owner: ModuleType, name: str, task: str
) -> None:
    params = getattr(owner, name)
    assert params is getattr(api, name)
    assert params is getattr(getattr(api, task), name)
    assert params.__module__ == owner.__name__
    assert get_type_hints(params.__init__)["input"] in (Path, Path | None)
    assert {f.name: f.type for f in fields(params)}["input"] in ("Path", "Path | None")
    server_params = find_spec(params.COMMAND.replace(" ", "/")).params
    if name == "VcfSnpParams":
        assert server_params is call_variants.CallSmallParams
    else:
        assert server_params is params


@pytest.mark.parametrize(
    "params",
    [
        call_variants.VcfIndelParams,
        call_variants.VcfFreebayesParams,
        call_variants.VcfGatkParams,
        call_variants.VcfDeepvariantParams,
        call_variants.VcfClair3Params,
    ],
)
def test_internal_caller_specs_resolve_constructor_annotations(params: type) -> None:
    assert get_type_hints(params.__init__)["input"] is Path
    assert {f.name: f.type for f in fields(params)}["input"] == "Path"


@pytest.mark.parametrize(
    ("runner", "params"),
    [
        (reads_extract.run_reads_extract, api.ReadsExtractParams),
        (reads_extract.run_bam_subset, api.ReadsSubsetParams),
        (region.run_region, api.ExtractRegionParams),
        (call_extract.run_mito_vcf, api.CallMtParams),
        (call_extract.run_ydna_vcf, api.CallYParams),
        (mt.run_mito_fasta, api.ConsensusMtParams),
    ],
)
def test_extraction_task_runners_resolve_public_parameter_annotations(
    runner, params: type
) -> None:
    assert get_type_hints(runner)["params"] is params
