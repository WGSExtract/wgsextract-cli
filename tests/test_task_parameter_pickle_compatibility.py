"""#2836: parameter moves retain every former defining-module pickle lookup."""

import pickle
from collections.abc import Callable

import pytest

from wgsextract_cli import api
from wgsextract_cli.api._params import Params
from wgsextract_cli.api._specs import call_variants
from wgsextract_cli.api._specs._extract_common import _ExtractParams
from wgsextract_cli.api._specs._ref_library import (
    _ConfiguredLibrary,
    _InLibrary,
    _library_named,
)
from wgsextract_cli.api._specs.ref import (
    _fasta_param,
    _library_ref_param,
    _mygenomes_library_param,
    _status_ref_param,
    mygenomes_library_for,
    resolve_mygenomes_library,
)


@pytest.mark.parametrize(
    ("old_module", "params", "kwargs"),
    [
        ("_specs.extract", _ExtractParams, {"input": "legacy.bam"}),
        (
            "_specs.extract",
            api.ReadsExtractParams,
            {"input": "legacy.bam", "region": "mt"},
        ),
        ("_specs.extract", api.ConsensusMtParams, {"input": "legacy.bam"}),
        ("_specs.extract", api.CallMtParams, {"input": "legacy.bam"}),
        ("_specs.extract", api.CallYParams, {"input": "legacy.bam"}),
        (
            "_clair3_onnx",
            api.CallClair3OnnxParams,
            {
                "stage": "pileup",
                "model": "model.onnx",
                "tensors": "tensors.npy",
                "output": "probabilities.npy",
            },
        ),
        (
            "_clair3_onnx",
            api.ToolsModelClair3OnnxParams,
            {"stage": "pileup", "checkpoint": "pileup.pt", "output": "model.onnx"},
        ),
        (
            "vcf_specs.calling",
            call_variants._SmallVariantParams,
            {"input": "legacy.bam"},
        ),
        ("vcf_specs.calling", call_variants._CallerParams, {"input": "legacy.bam"}),
        ("vcf_specs.calling", api.VcfSnpParams, {"input": "legacy.bam"}),
        ("vcf_specs.calling", call_variants.VcfIndelParams, {"input": "legacy.bam"}),
        ("vcf_specs.calling", api.CallCnvParams, {"input": "legacy.bam"}),
        ("vcf_specs.calling", api.CallSvParams, {"input": "legacy.bam"}),
        ("vcf_specs.calling", api.CallAllParams, {"input": "legacy.bam"}),
        (
            "vcf_specs.calling",
            call_variants.VcfFreebayesParams,
            {"input": "legacy.bam"},
        ),
        ("vcf_specs.calling", call_variants.VcfGatkParams, {"input": "legacy.bam"}),
        (
            "vcf_specs.calling",
            call_variants.VcfDeepvariantParams,
            {"input": "legacy.bam"},
        ),
        ("vcf_specs.calling", call_variants.VcfClair3Params, {"input": "legacy.bam"}),
        ("vcf_specs.calling", api.CallSmallParams, {"input": "legacy.bam"}),
        ("vcf_specs.calling", api.CallPhaseParams, {"input": "legacy.bam"}),
        (
            "vcf_specs.annotations",
            api.AnnotateClinvarParams,
            {"input": "legacy.vcf.gz"},
        ),
        ("vcf_specs.annotations", api.AnnotateRevelParams, {"input": "legacy.vcf.gz"}),
        ("vcf_specs.annotations", api.AnnotatePhylopParams, {"input": "legacy.vcf.gz"}),
        ("vcf_specs.annotations", api.AnnotateCaddParams, {"input": "legacy.vcf.gz"}),
        ("vcf_specs.annotations", api.AnnotateGerpParams, {"input": "legacy.vcf.gz"}),
        ("vcf_specs.annotations", api.AnnotateGnomadParams, {"input": "legacy.vcf.gz"}),
        (
            "vcf_specs.annotations",
            api.AnnotateGnomadSvParams,
            {"input": "legacy.vcf.gz"},
        ),
        (
            "vcf_specs.annotations",
            api.AnnotateSpliceaiParams,
            {"input": "legacy.vcf.gz"},
        ),
        (
            "vcf_specs.annotations",
            api.AnnotateAlphamissenseParams,
            {"input": "legacy.vcf.gz"},
        ),
        ("vcf_specs.annotations", api.AnnotateGtexParams, {"input": "legacy.vcf.gz"}),
        (
            "vcf_specs.annotations",
            api.AnnotateRegulatoryParams,
            {"input": "legacy.vcf.gz"},
        ),
        (
            "vcf_specs.annotations",
            api.AnnotatePharmgkbParams,
            {"input": "legacy.vcf.gz"},
        ),
        ("vcf_specs.annotations", api.AnnotateChainParams, {"input": "legacy.vcf.gz"}),
        ("vcf_specs.annotations", api.AnnotateVepParams, {"input": "legacy.vcf.gz"}),
        ("vcf_specs.files", api.AnnotateCustomParams, {"input": "legacy.vcf.gz"}),
        ("vcf_specs.files", api.ConsensusApplyParams, {"input": "legacy.bam"}),
        ("vcf_specs.files", api.CallImputeParams, {"input": "legacy.bam"}),
        ("_ref_genomes", api.RefCheckParams, {}),
        ("_ref_genomes", api.RefGetParams, {"genome": "hs38"}),
        ("_ref_genomes", api.RefIndexParams, {}),
        ("_ref_genomes", api.RefListParams, {}),
        ("_ref_genomes", api.RefRemoveParams, {"genome": "hs38"}),
        ("_ref_genomes", api.RefStatusParams, {}),
    ],
)
def test_2836_former_parameter_module_pickles_resolve_and_round_trip(
    old_module: str, params: type[Params], kwargs: dict[str, str]
) -> None:
    module = f"wgsextract_cli.api.{old_module}"
    legacy = pickle.loads(f"c{module}\n{params.__name__}\n.".encode("ascii"))
    assert legacy is params
    assert params.__module__ != module
    instance = legacy(**kwargs)
    assert pickle.loads(pickle.dumps(instance)) == instance


def test_2836_former_coverage_target_pickle_resolves_and_round_trips() -> None:
    from wgsextract_cli.commands.qc.targets import BedTarget

    legacy = pickle.loads(b"cwgsextract_cli.commands.info.targets\nBedTarget\n.")
    assert legacy is BedTarget
    assert BedTarget.__module__ == "wgsextract_cli.commands.qc.targets"
    instance = legacy("panel", "chr1", 0, 10, {5: 10})
    assert pickle.loads(pickle.dumps(instance)) == instance


def test_2836_former_microarray_unit_pickle_resolves_and_round_trips() -> None:
    from pathlib import Path

    from wgsextract_cli.commands.microarray.reuse import Unit

    legacy = pickle.loads(b"cwgsextract_cli.commands._microarray.reuse\nUnit\n.")
    assert legacy is Unit
    assert Unit.__module__ == "wgsextract_cli.commands.microarray.reuse"
    instance = legacy("all", Path("sample.inputs.json"), {"sample": "legacy"})
    assert pickle.loads(pickle.dumps(instance)) == instance


@pytest.mark.parametrize(
    ("module", "name"),
    [
        ("call.setup", "CallerSetup"),
        ("call.setup", "CallerParams"),
        ("call.setup", "caller_setup"),
        ("call.setup", "setup_caller"),
        ("call.setup", "plain_reference"),
        ("call.setup", "record_variants"),
        ("call.setup", "_reference_missing"),
        ("call.bcftools", "run_small_variants"),
        ("call.bcftools", "_calling_scope"),
        ("annotate.custom", "run_annotate"),
        ("annotate.custom", "cmd_annotate"),
        ("annotate.custom", "_annotation_columns"),
        ("vcf.inputs", "require_vcf_input"),
        ("vcf.inputs", "vcf_input_handler"),
        ("vcf.inputs", "P"),
    ],
)
def test_2836_former_mixed_vcf_definition_pickles_resolve(
    module: str, name: str
) -> None:
    from wgsextract_cli.commands.annotate import custom
    from wgsextract_cli.commands.call import bcftools, setup
    from wgsextract_cli.commands.vcf import inputs

    modules = {
        "annotate.custom": custom,
        "call.bcftools": bcftools,
        "call.setup": setup,
        "vcf.inputs": inputs,
    }
    moved = getattr(modules[module], name)
    legacy = pickle.loads(f"cwgsextract_cli.commands.vcf.basic\n{name}\n.".encode())
    assert legacy is moved
    assert moved.__module__ == f"wgsextract_cli.commands.{module}"
    # CLI closures had no defining-module global matching their generated name.
    if name != "cmd_annotate":
        assert pickle.loads(pickle.dumps(moved)) is moved


@pytest.mark.parametrize(
    ("old_module", "current"),
    [
        ("_ref_genomes", mygenomes_library_for),
        ("_ref_genomes", resolve_mygenomes_library),
        ("_ref_library", _InLibrary),
        ("_ref_library", _ConfiguredLibrary),
        ("_ref_library", _library_named),
        ("_ref_genomes", _fasta_param),
        ("_ref_genomes", _library_ref_param),
        ("_ref_genomes", _status_ref_param),
        ("_ref_genomes", _mygenomes_library_param),
    ],
)
def test_2836_former_reference_support_pickle_names_resolve(
    old_module: str, current: Callable[..., object] | type[_InLibrary]
) -> None:
    from typing import get_type_hints

    module = f"wgsextract_cli.api.{old_module}"
    name = current.__name__
    legacy = pickle.loads(f"c{module}\n{name}\n.".encode("ascii"))
    assert legacy is current
    assert current.__module__.startswith("wgsextract_cli.api._specs.")
    assert pickle.loads(pickle.dumps(current)) is current
    assert get_type_hints(current)


@pytest.mark.parametrize(
    "params",
    [
        api.RefCheckParams,
        api.RefGetParams,
        api.RefIndexParams,
        api.RefListParams,
        api.RefRemoveParams,
        api.RefStatusParams,
    ],
)
def test_2836_reference_parameter_runtime_annotations_resolve(
    params: type[Params],
) -> None:
    from pathlib import Path
    from typing import get_type_hints

    assert params.__module__ == "wgsextract_cli.api._specs.ref"
    assert get_type_hints(params)["ref"] == Path | None


@pytest.mark.parametrize(
    ("name", "kwargs"),
    [
        ("_ServerParams", {}),
        ("VerifyConversionParams", {"conversion_job_id": "conversion-1"}),
        (
            "RemoveSourceParams",
            {"verification_job_id": "verification-1", "confirmed": True},
        ),
    ],
)
def test_2836_former_server_read_parameter_pickles_resolve_and_round_trip(
    name: str, kwargs: dict[str, str | bool]
) -> None:
    from wgsextract_cli.api._specs import _server_reads

    params = getattr(_server_reads, name)
    legacy = pickle.loads(
        f"cwgsextract_cli.api._specs._server_bam\n{name}\n.".encode("ascii")
    )
    assert legacy is params
    assert params.__module__ == "wgsextract_cli.api._specs._server_reads"
    instance = legacy(**kwargs)
    assert pickle.loads(pickle.dumps(instance)) == instance


@pytest.mark.parametrize(
    ("old_module", "new_module", "name"),
    [
        ("_server_bam", "_server_reads", "verify_conversion"),
        ("_server_bam", "_server_reads", "remove_source"),
        ("_specs._server_bam", "_specs._server_reads", "_check_job_id"),
    ],
)
def test_2836_former_server_read_function_pickles_resolve_and_round_trip(
    old_module: str, new_module: str, name: str
) -> None:
    from wgsextract_cli.api import _server_reads
    from wgsextract_cli.api._specs import _server_reads as server_read_specs

    modules = {
        "_server_reads": _server_reads,
        "_specs._server_reads": server_read_specs,
    }
    function = getattr(modules[new_module], name)
    legacy = pickle.loads(
        f"cwgsextract_cli.api.{old_module}\n{name}\n.".encode("ascii")
    )
    assert legacy is function
    assert function.__module__ == f"wgsextract_cli.api.{new_module}"
    assert pickle.loads(pickle.dumps(function)) is function


def test_2836_server_read_runners_keep_runtime_parameter_bindings() -> None:
    from typing import get_type_hints

    from wgsextract_cli.api import _server_reads
    from wgsextract_cli.api._specs._server_reads import (
        RemoveSourceParams,
        VerifyConversionParams,
    )
    from wgsextract_cli.core.results import CommandResult
    from wgsextract_cli.server.operation_specs import get_operation_spec
    from wgsextract_cli.server.operations import find

    for name, params, runner in (
        (
            "bam/verify-conversion",
            VerifyConversionParams,
            _server_reads.verify_conversion,
        ),
        ("bam/remove-source", RemoveSourceParams, _server_reads.remove_source),
    ):
        hints = get_type_hints(runner)
        assert hints["params"] is params
        assert hints["return"] is CommandResult
        assert find(name).run is runner
        spec = get_operation_spec(name)
        assert spec is not None
        assert spec.params is params


@pytest.mark.parametrize("name", ["VerifyConversionParams", "RemoveSourceParams"])
def test_2836_former_server_read_facade_parameter_pickles_resolve(name: str) -> None:
    from wgsextract_cli.api._specs import _server_reads

    legacy = pickle.loads(f"cwgsextract_cli.api._server_bam\n{name}\n.".encode("ascii"))
    assert legacy is getattr(_server_reads, name)


@pytest.mark.parametrize(
    ("old_module", "new_module", "name"),
    [
        (
            "wgsextract_cli.commands._vep_resources",
            "wgsextract_cli.commands.data_resources.vep",
            "_python_bsd_sum",
        ),
        (
            "wgsextract_cli.commands._vep_resources",
            "wgsextract_cli.commands.data_resources.vep",
            "_native_bsd_sum",
        ),
        (
            "wgsextract_cli.commands._vep_resources",
            "wgsextract_cli.commands.data_resources.vep",
            "calculate_bsd_sum",
        ),
        (
            "wgsextract_cli.commands._vep_resources",
            "wgsextract_cli.commands.data_resources.vep",
            "_expected_bsd_sum",
        ),
        (
            "wgsextract_cli.commands._vep_resources",
            "wgsextract_cli.commands.data_resources.vep",
            "_read_vep_tarball_checksum",
        ),
        (
            "wgsextract_cli.commands._vep_resources",
            "wgsextract_cli.commands.data_resources.vep",
            "_verify_vep_tarball",
        ),
        (
            "wgsextract_cli.commands._vep_resources",
            "wgsextract_cli.commands.data_resources.vep",
            "run_vep_download",
        ),
        (
            "wgsextract_cli.commands._vep_resources",
            "wgsextract_cli.commands.data_resources.vep",
            "run_vep_delete",
        ),
        (
            "wgsextract_cli.commands._vep_resources",
            "wgsextract_cli.commands.data_resources.vep",
            "_require_in_scope",
        ),
        (
            "wgsextract_cli.commands._vep_resources",
            "wgsextract_cli.commands.data_resources.vep",
            "_extract_cache",
        ),
        (
            "wgsextract_cli.commands._vep_resources",
            "wgsextract_cli.commands.data_resources.vep",
            "_restore",
        ),
        (
            "wgsextract_cli.commands._vep_resources",
            "wgsextract_cli.commands.data_resources.vep",
            "_chr_prefixed_standard_chrom",
        ),
        (
            "wgsextract_cli.commands._vep_resources",
            "wgsextract_cli.commands.data_resources.vep",
            "_prefix_contig_header_line",
        ),
        (
            "wgsextract_cli.commands._vep_resources",
            "wgsextract_cli.commands.data_resources.vep",
            "run_vep_verify",
        ),
        (
            "wgsextract_cli.commands._vep_resources",
            "wgsextract_cli.commands.data_resources.vep",
            "preprocess_vcf_chr_prefix",
        ),
        (
            "wgsextract_cli.commands._vep_rs_cache",
            "wgsextract_cli.commands.data_resources.vep_rs_cache",
            "_sources",
        ),
        (
            "wgsextract_cli.commands._vep_rs_cache",
            "wgsextract_cli.commands.data_resources.vep_rs_cache",
            "_fetch",
        ),
        (
            "wgsextract_cli.commands._vep_rs_cache",
            "wgsextract_cli.commands.data_resources.vep_rs_cache",
            "_reuse_staged",
        ),
        (
            "wgsextract_cli.commands._vep_rs_cache",
            "wgsextract_cli.commands.data_resources.vep_rs_cache",
            "_check_download",
        ),
        (
            "wgsextract_cli.commands._vep_rs_cache",
            "wgsextract_cli.commands.data_resources.vep_rs_cache",
            "_read_checksum_listing",
        ),
        (
            "wgsextract_cli.commands._vep_rs_cache",
            "wgsextract_cli.commands.data_resources.vep_rs_cache",
            "_expected_sums",
        ),
        (
            "wgsextract_cli.commands._vep_rs_cache",
            "wgsextract_cli.commands.data_resources.vep_rs_cache",
            "_gunzip",
        ),
        (
            "wgsextract_cli.commands._vep_rs_cache",
            "wgsextract_cli.commands.data_resources.vep_rs_cache",
            "staging_dir",
        ),
        (
            "wgsextract_cli.commands._vep_rs_cache",
            "wgsextract_cli.commands.data_resources.vep_rs_cache",
            "staged_verification_paths",
        ),
        (
            "wgsextract_cli.commands._vep_rs_cache",
            "wgsextract_cli.commands.data_resources.vep_rs_cache",
            "build_vep_rs_cache",
        ),
        (
            "wgsextract_cli.commands._vep_rs_cache",
            "wgsextract_cli.commands.data_resources.vep_rs_cache",
            "_replace_dir",
        ),
        (
            "wgsextract_cli.commands._vep_rs_cache",
            "wgsextract_cli.commands.data_resources.vep_rs_cache",
            "verify_vep_rs_cache",
        ),
        (
            "wgsextract_cli.commands._vep_rs_cache",
            "wgsextract_cli.commands.data_resources.vep_rs_cache",
            "_checksum_failures",
        ),
    ],
)
def test_2836_former_vep_resource_definition_pickles_resolve(
    old_module: str, new_module: str, name: str
) -> None:
    from wgsextract_cli.commands.data_resources import vep, vep_rs_cache

    modules = {
        "wgsextract_cli.commands.data_resources.vep": vep,
        "wgsextract_cli.commands.data_resources.vep_rs_cache": vep_rs_cache,
    }
    moved = getattr(modules[new_module], name)
    legacy = pickle.loads(("c" + old_module + "\n" + name + "\n.").encode())
    assert legacy is moved
    assert moved.__module__ == new_module
    assert pickle.loads(pickle.dumps(moved)) is moved


@pytest.mark.parametrize(
    ("old_module", "new_module", "name"),
    [
        (
            "wgsextract_cli.commands.ref.acmg_data",
            "wgsextract_cli.commands.data_resources.acmg_data",
            "_is_owned_regular_file",
        ),
        (
            "wgsextract_cli.commands.ref.acmg_data",
            "wgsextract_cli.commands.data_resources.acmg_data",
            "_strip_download_sidecar",
        ),
        (
            "wgsextract_cli.commands.ref.acmg_data",
            "wgsextract_cli.commands.data_resources.acmg_data",
            "_known_sa_filenames",
        ),
        (
            "wgsextract_cli.commands.ref.acmg_data",
            "wgsextract_cli.commands.data_resources.acmg_data",
            "_known_step_names",
        ),
        (
            "wgsextract_cli.commands.ref.acmg_data",
            "wgsextract_cli.commands.data_resources.acmg_data",
            "_known_staging_base_names",
        ),
        (
            "wgsextract_cli.commands.ref.acmg_data",
            "wgsextract_cli.commands.data_resources.acmg_data",
            "_known_site_cache_filenames",
        ),
        (
            "wgsextract_cli.commands.ref.acmg_data",
            "wgsextract_cli.commands.data_resources.acmg_data",
            "_known_source_base_names",
        ),
        (
            "wgsextract_cli.commands.ref.acmg_data",
            "wgsextract_cli.commands.data_resources.acmg_data",
            "_is_known_source_filename",
        ),
        (
            "wgsextract_cli.commands.ref.acmg_data",
            "wgsextract_cli.commands.data_resources.acmg_data",
            "_owned_sa_targets",
        ),
        (
            "wgsextract_cli.commands.ref.acmg_data",
            "wgsextract_cli.commands.data_resources.acmg_data",
            "_owned_acmg_folder_targets",
        ),
        (
            "wgsextract_cli.commands.ref.acmg_data",
            "wgsextract_cli.commands.data_resources.acmg_data",
            "remove_acmg_data",
        ),
        (
            "wgsextract_cli.commands.ref.acmg_data",
            "wgsextract_cli.commands.data_resources.acmg_data",
            "_plan_acmg_data",
        ),
        (
            "wgsextract_cli.commands.ref.acmg_data",
            "wgsextract_cli.commands.data_resources.acmg_data",
            "check_acmg_data",
        ),
        (
            "wgsextract_cli.commands.ref.acmg_data",
            "wgsextract_cli.commands.data_resources.acmg_data",
            "run_acmg_data",
        ),
        (
            "wgsextract_cli.commands.ref.cytobands",
            "wgsextract_cli.commands.data_resources.cytobands",
            "run_cytobands",
        ),
        (
            "wgsextract_cli.commands.ref.gtex",
            "wgsextract_cli.commands.data_resources.gtex",
            "run_gtex",
        ),
        (
            "wgsextract_cli.commands.ref.regulatory",
            "wgsextract_cli.commands.data_resources.regulatory",
            "remove_regulatory",
        ),
        (
            "wgsextract_cli.commands.ref.regulatory",
            "wgsextract_cli.commands.data_resources.regulatory",
            "check_regulatory",
        ),
        (
            "wgsextract_cli.commands.ref.regulatory",
            "wgsextract_cli.commands.data_resources.regulatory",
            "run_regulatory",
        ),
    ],
)
def test_2836_former_reference_dataset_definition_pickles_resolve(
    old_module: str, new_module: str, name: str
) -> None:
    from wgsextract_cli.commands.data_resources import (
        acmg_data,
        cytobands,
        gtex,
        regulatory,
    )

    modules = {
        "wgsextract_cli.commands.data_resources.acmg_data": acmg_data,
        "wgsextract_cli.commands.data_resources.cytobands": cytobands,
        "wgsextract_cli.commands.data_resources.gtex": gtex,
        "wgsextract_cli.commands.data_resources.regulatory": regulatory,
    }
    moved = getattr(modules[new_module], name)
    legacy = pickle.loads(("c" + old_module + "\n" + name + "\n.").encode())
    assert legacy is moved
    assert moved.__module__ == new_module
    assert pickle.loads(pickle.dumps(moved)) is moved


@pytest.mark.parametrize(
    ("old_module", "new_module", "name"),
    [
        (
            "wgsextract_cli.commands.vcf.clair3",
            "wgsextract_cli.commands.call.clair3",
            "clair3_gpu_image",
        ),
        (
            "wgsextract_cli.commands.vcf.clair3",
            "wgsextract_cli.commands.call.clair3",
            "GpuSetup",
        ),
        (
            "wgsextract_cli.commands.vcf.clair3",
            "wgsextract_cli.commands.call.clair3",
            "_gpus_with_room",
        ),
        (
            "wgsextract_cli.commands.vcf.clair3",
            "wgsextract_cli.commands.call.clair3",
            "_require_cuda_torch",
        ),
        (
            "wgsextract_cli.commands.vcf.clair3",
            "wgsextract_cli.commands.call.clair3",
            "_image_clair3_version",
        ),
        (
            "wgsextract_cli.commands.vcf.clair3",
            "wgsextract_cli.commands.call.clair3",
            "verify_gpu",
        ),
        (
            "wgsextract_cli.commands.vcf.clair3",
            "wgsextract_cli.commands.call.clair3",
            "verify_cuda",
        ),
        (
            "wgsextract_cli.commands.vcf.clair3",
            "wgsextract_cli.commands.call.clair3",
            "_parse_version",
        ),
        (
            "wgsextract_cli.commands.vcf.clair3",
            "wgsextract_cli.commands.call.clair3",
            "clair3_version",
        ),
        (
            "wgsextract_cli.commands.vcf.clair3",
            "wgsextract_cli.commands.call.clair3",
            "needs_cram30_staging",
        ),
        (
            "wgsextract_cli.commands.vcf.clair3",
            "wgsextract_cli.commands.call.clair3",
            "sample_name",
        ),
        (
            "wgsextract_cli.commands.vcf.clair3",
            "wgsextract_cli.commands.call.clair3",
            "require_ont_read_groups",
        ),
        (
            "wgsextract_cli.commands.vcf.clair3",
            "wgsextract_cli.commands.call.clair3",
            "container_paths",
        ),
        (
            "wgsextract_cli.commands.vcf.clair3",
            "wgsextract_cli.commands.call.clair3",
            "space_free_run_paths",
        ),
        (
            "wgsextract_cli.commands.vcf.clair3",
            "wgsextract_cli.commands.call.clair3",
            "clair3_errors",
        ),
        (
            "wgsextract_cli.commands.vcf.clair3",
            "wgsextract_cli.commands.call.clair3",
            "_calls_contigs_with_reads",
        ),
        (
            "wgsextract_cli.commands.vcf.clair3",
            "wgsextract_cli.commands.call.clair3",
            "called_bases",
        ),
        (
            "wgsextract_cli.commands.vcf.clair3",
            "wgsextract_cli.commands.call.clair3",
            "mean_depth",
        ),
        (
            "wgsextract_cli.commands.vcf.clair3",
            "wgsextract_cli.commands.call.clair3",
            "TempSpace",
        ),
        (
            "wgsextract_cli.commands.vcf.clair3",
            "wgsextract_cli.commands.call.clair3",
            "temp_space",
        ),
        (
            "wgsextract_cli.commands.vcf.clair3",
            "wgsextract_cli.commands.call.clair3",
            "run_clair3",
        ),
        (
            "wgsextract_cli.commands.vcf.clair3",
            "wgsextract_cli.commands.call.clair3",
            "_run_clair3",
        ),
        (
            "wgsextract_cli.commands.vcf.clair3_models",
            "wgsextract_cli.commands.call.clair3_models",
            "ModelMissing",
        ),
        (
            "wgsextract_cli.commands.vcf.clair3_models",
            "wgsextract_cli.commands.call.clair3_models",
            "Chemistry",
        ),
        (
            "wgsextract_cli.commands.vcf.clair3_models",
            "wgsextract_cli.commands.call.clair3_models",
            "basecaller_chemistries",
        ),
        (
            "wgsextract_cli.commands.vcf.clair3_models",
            "wgsextract_cli.commands.call.clair3_models",
            "model_chemistry",
        ),
        (
            "wgsextract_cli.commands.vcf.clair3_models",
            "wgsextract_cli.commands.call.clair3_models",
            "model_for_chemistry",
        ),
        (
            "wgsextract_cli.commands.vcf.clair3_models",
            "wgsextract_cli.commands.call.clair3_models",
            "_chemistry_text",
        ),
        (
            "wgsextract_cli.commands.vcf.clair3_models",
            "wgsextract_cli.commands.call.clair3_models",
            "pinned_models",
        ),
        (
            "wgsextract_cli.commands.vcf.clair3_models",
            "wgsextract_cli.commands.call.clair3_models",
            "bundled_models_dir",
        ),
        (
            "wgsextract_cli.commands.vcf.clair3_models",
            "wgsextract_cli.commands.call.clair3_models",
            "_fetch_hint",
        ),
        (
            "wgsextract_cli.commands.vcf.clair3_models",
            "wgsextract_cli.commands.call.clair3_models",
            "resolve_model",
        ),
        (
            "wgsextract_cli.commands.vcf.clair3_models",
            "wgsextract_cli.commands.call.clair3_models",
            "model_evidence",
        ),
        (
            "wgsextract_cli.commands.vcf.clair3_models",
            "wgsextract_cli.commands.call.clair3_models",
            "_matched_source_url",
        ),
        (
            "wgsextract_cli.commands.vcf.clair3_models",
            "wgsextract_cli.commands.call.clair3_models",
            "verify_model",
        ),
        (
            "wgsextract_cli.commands.vcf.clair3_models",
            "wgsextract_cli.commands.call.clair3_models",
            "check_model_matches",
        ),
        (
            "wgsextract_cli.commands.vcf.clair3_models",
            "wgsextract_cli.commands.call.clair3_models",
            "choose_model",
        ),
        (
            "wgsextract_cli.commands.vcf.clair3_models",
            "wgsextract_cli.commands.call.clair3_models",
            "select_model",
        ),
        (
            "wgsextract_cli.commands.vcf.clair3_runtime",
            "wgsextract_cli.commands.call.clair3_runtime",
            "clair3_command",
        ),
        (
            "wgsextract_cli.commands.vcf.clair3_runtime",
            "wgsextract_cli.commands.call.clair3_runtime",
            "clair3_env",
        ),
        (
            "wgsextract_cli.commands.vcf.clair3_runtime",
            "wgsextract_cli.commands.call.clair3_runtime",
            "MpsSetup",
        ),
        (
            "wgsextract_cli.commands.vcf.clair3_runtime",
            "wgsextract_cli.commands.call.clair3_runtime",
            "verify_mps",
        ),
        (
            "wgsextract_cli.commands.vcf.clair3_readiness",
            "wgsextract_cli.commands.call.clair3_readiness",
            "clair3_items",
        ),
        (
            "wgsextract_cli.commands.vcf.clair3_readiness",
            "wgsextract_cli.commands.call.clair3_readiness",
            "_gpu_items",
        ),
        (
            "wgsextract_cli.commands.vcf.clair3_readiness",
            "wgsextract_cli.commands.call.clair3_readiness",
            "_cuda_evidence",
        ),
        (
            "wgsextract_cli.commands.vcf.clair3_readiness",
            "wgsextract_cli.commands.call.clair3_readiness",
            "gpu_item",
        ),
        (
            "wgsextract_cli.commands.vcf.clair3_readiness",
            "wgsextract_cli.commands.call.clair3_readiness",
            "_model_item",
        ),
    ],
)
def test_2836_former_clair3_definition_pickles_resolve_and_round_trip(
    old_module: str, new_module: str, name: str
) -> None:
    from wgsextract_cli.commands.call import (
        clair3,
        clair3_models,
        clair3_readiness,
        clair3_runtime,
    )

    modules = {
        "wgsextract_cli.commands.call.clair3": clair3,
        "wgsextract_cli.commands.call.clair3_models": clair3_models,
        "wgsextract_cli.commands.call.clair3_runtime": clair3_runtime,
        "wgsextract_cli.commands.call.clair3_readiness": clair3_readiness,
    }
    moved = getattr(modules[new_module], name)
    legacy = pickle.loads(("c" + old_module + "\n" + name + "\n.").encode())
    assert legacy is moved
    assert moved.__module__ == new_module
    assert pickle.loads(pickle.dumps(moved)) is moved


def test_2836_clair3_runners_keep_runtime_parameter_bindings() -> None:
    from typing import get_type_hints

    from wgsextract_cli.api._specs.call_variants import VcfClair3Params
    from wgsextract_cli.commands.call import clair3, clair3_readiness

    assert get_type_hints(clair3.run_clair3)["params"] is VcfClair3Params
    assert get_type_hints(clair3_readiness.clair3_items)["params"] is VcfClair3Params


@pytest.mark.parametrize(
    ("old_module", "new_module", "name"),
    [
        (
            "wgsextract_cli.commands.vcf.deepvariant",
            "wgsextract_cli.commands.call.deepvariant",
            "_model_chosen",
        ),
        (
            "wgsextract_cli.commands.vcf.deepvariant",
            "wgsextract_cli.commands.call.deepvariant",
            "_gpu_model",
        ),
        (
            "wgsextract_cli.commands.vcf.deepvariant",
            "wgsextract_cli.commands.call.deepvariant",
            "_verify_ultima_gpu",
        ),
        (
            "wgsextract_cli.commands.vcf.deepvariant",
            "wgsextract_cli.commands.call.deepvariant",
            "_check_gpu_free",
        ),
        (
            "wgsextract_cli.commands.vcf.deepvariant",
            "wgsextract_cli.commands.call.deepvariant",
            "_deepvariant_parabricks",
        ),
        (
            "wgsextract_cli.commands.vcf.deepvariant",
            "wgsextract_cli.commands.call.deepvariant",
            "_pbrun_deepvariant",
        ),
        (
            "wgsextract_cli.commands.vcf.deepvariant",
            "wgsextract_cli.commands.call.deepvariant",
            "_native_gpu_preflight",
        ),
        (
            "wgsextract_cli.commands.vcf.deepvariant",
            "wgsextract_cli.commands.call.deepvariant",
            "_native_model",
        ),
        (
            "wgsextract_cli.commands.vcf.deepvariant",
            "wgsextract_cli.commands.call.deepvariant",
            "run_deepvariant",
        ),
        (
            "wgsextract_cli.commands.vcf.deepvariant_readiness",
            "wgsextract_cli.commands.call.deepvariant_readiness",
            "deepvariant_items",
        ),
        (
            "wgsextract_cli.commands.vcf.deepvariant_readiness",
            "wgsextract_cli.commands.call.deepvariant_readiness",
            "_model",
        ),
        (
            "wgsextract_cli.commands.vcf.deepvariant_readiness",
            "wgsextract_cli.commands.call.deepvariant_readiness",
            "_backend",
        ),
        (
            "wgsextract_cli.commands.vcf.deepvariant_readiness",
            "wgsextract_cli.commands.call.deepvariant_readiness",
            "_gpu_backend",
        ),
        (
            "wgsextract_cli.commands.vcf.deepvariant_readiness",
            "wgsextract_cli.commands.call.deepvariant_readiness",
            "_cpu_backend",
        ),
        (
            "wgsextract_cli.commands.vcf.deepvariant_readiness",
            "wgsextract_cli.commands.call.deepvariant_readiness",
            "_native_items",
        ),
        (
            "wgsextract_cli.commands.vcf.deepvariant_readiness",
            "wgsextract_cli.commands.call.deepvariant_readiness",
            "_weights_item",
        ),
        (
            "wgsextract_cli.commands.vcf.deepvariant_readiness",
            "wgsextract_cli.commands.call.deepvariant_readiness",
            "_image_item",
        ),
        (
            "wgsextract_cli.commands.vcf.deepvariant_readiness",
            "wgsextract_cli.commands.call.deepvariant_readiness",
            "_bundled_model",
        ),
        (
            "wgsextract_cli.commands.vcf.deepvariant_readiness",
            "wgsextract_cli.commands.call.deepvariant_readiness",
            "_model_files",
        ),
        (
            "wgsextract_cli.commands.vcf.deepvariant_pipeline.models",
            "wgsextract_cli.commands.call.deepvariant_pipeline.models",
            "deepvariant_image",
        ),
        (
            "wgsextract_cli.commands.vcf.deepvariant_pipeline.models",
            "wgsextract_cli.commands.call.deepvariant_pipeline.models",
            "_require_arm64_wgs",
        ),
        (
            "wgsextract_cli.commands.vcf.deepvariant_pipeline.models",
            "wgsextract_cli.commands.call.deepvariant_pipeline.models",
            "_verify_arm64_image",
        ),
        (
            "wgsextract_cli.commands.vcf.deepvariant_pipeline.models",
            "wgsextract_cli.commands.call.deepvariant_pipeline.models",
            "_image_platform",
        ),
        (
            "wgsextract_cli.commands.vcf.deepvariant_pipeline.models",
            "wgsextract_cli.commands.call.deepvariant_pipeline.models",
            "_refuse_emulated_amd64",
        ),
        (
            "wgsextract_cli.commands.vcf.deepvariant_pipeline.models",
            "wgsextract_cli.commands.call.deepvariant_pipeline.models",
            "explicit_model_type",
        ),
        (
            "wgsextract_cli.commands.vcf.deepvariant_pipeline.models",
            "wgsextract_cli.commands.call.deepvariant_pipeline.models",
            "_model_type",
        ),
        (
            "wgsextract_cli.commands.vcf.deepvariant_pipeline.models",
            "wgsextract_cli.commands.call.deepvariant_pipeline.models",
            "_require_ont_x86",
        ),
        (
            "wgsextract_cli.commands.vcf.deepvariant_pipeline.models",
            "wgsextract_cli.commands.call.deepvariant_pipeline.models",
            "_warn_ont_chemistry",
        ),
        (
            "wgsextract_cli.commands.vcf.deepvariant_pipeline.models",
            "wgsextract_cli.commands.call.deepvariant_pipeline.models",
            "_verify_docker",
        ),
        (
            "wgsextract_cli.commands.vcf.deepvariant_pipeline.models",
            "wgsextract_cli.commands.call.deepvariant_pipeline.models",
            "_verify_docker_image",
        ),
        (
            "wgsextract_cli.commands.vcf.deepvariant_pipeline.models",
            "wgsextract_cli.commands.call.deepvariant_pipeline.models",
            "_dv_env",
        ),
        (
            "wgsextract_cli.commands.vcf.deepvariant_pipeline.models",
            "wgsextract_cli.commands.call.deepvariant_pipeline.models",
            "_container_regions",
        ),
        (
            "wgsextract_cli.commands.vcf.deepvariant_pipeline.resources",
            "wgsextract_cli.commands.call.deepvariant_pipeline.resources",
            "_docker_memory",
        ),
        (
            "wgsextract_cli.commands.vcf.deepvariant_pipeline.resources",
            "wgsextract_cli.commands.call.deepvariant_pipeline.resources",
            "_available_memory",
        ),
        (
            "wgsextract_cli.commands.vcf.deepvariant_pipeline.resources",
            "wgsextract_cli.commands.call.deepvariant_pipeline.resources",
            "_selected_share",
        ),
        (
            "wgsextract_cli.commands.vcf.deepvariant_pipeline.resources",
            "wgsextract_cli.commands.call.deepvariant_pipeline.resources",
            "_host_requirement",
        ),
        (
            "wgsextract_cli.commands.vcf.deepvariant_pipeline.resources",
            "wgsextract_cli.commands.call.deepvariant_pipeline.resources",
            "_supports_num_partitions",
        ),
        (
            "wgsextract_cli.commands.vcf.deepvariant_pipeline.resources",
            "wgsextract_cli.commands.call.deepvariant_pipeline.resources",
            "_postprocess_plan",
        ),
        (
            "wgsextract_cli.commands.vcf.deepvariant_pipeline.resources",
            "wgsextract_cli.commands.call.deepvariant_pipeline.resources",
            "_postprocess_args",
        ),
        (
            "wgsextract_cli.commands.vcf.deepvariant_pipeline.stages",
            "wgsextract_cli.commands.call.deepvariant_pipeline.stages",
            "compatibility_staging",
        ),
        (
            "wgsextract_cli.commands.vcf.deepvariant_pipeline.stages",
            "wgsextract_cli.commands.call.deepvariant_pipeline.stages",
            "_calling_region",
        ),
        (
            "wgsextract_cli.commands.vcf.deepvariant_pipeline.stages",
            "wgsextract_cli.commands.call.deepvariant_pipeline.stages",
            "_docker_args",
        ),
        (
            "wgsextract_cli.commands.vcf.deepvariant_pipeline.stages",
            "wgsextract_cli.commands.call.deepvariant_pipeline.stages",
            "_native_args",
        ),
        (
            "wgsextract_cli.commands.vcf.deepvariant_pipeline.stages",
            "wgsextract_cli.commands.call.deepvariant_pipeline.stages",
            "_migrate_image",
        ),
        (
            "wgsextract_cli.commands.vcf.deepvariant_pipeline.stages",
            "wgsextract_cli.commands.call.deepvariant_pipeline.stages",
            "_shard_count",
        ),
        (
            "wgsextract_cli.commands.vcf.deepvariant_pipeline.stages",
            "wgsextract_cli.commands.call.deepvariant_pipeline.stages",
            "_checkpoint_files",
        ),
        (
            "wgsextract_cli.commands.vcf.deepvariant_pipeline.stages",
            "wgsextract_cli.commands.call.deepvariant_pipeline.stages",
            "_Launcher",
        ),
        (
            "wgsextract_cli.commands.vcf.deepvariant_pipeline.stages",
            "wgsextract_cli.commands.call.deepvariant_pipeline.stages",
            "_stage_commands",
        ),
        (
            "wgsextract_cli.commands.vcf.deepvariant_pipeline.stages",
            "wgsextract_cli.commands.call.deepvariant_pipeline.stages",
            "_stage_files",
        ),
        (
            "wgsextract_cli.commands.vcf.deepvariant_pipeline.stages",
            "wgsextract_cli.commands.call.deepvariant_pipeline.stages",
            "_run_stages",
        ),
        (
            "wgsextract_cli.commands.vcf.deepvariant_pipeline.stages",
            "wgsextract_cli.commands.call.deepvariant_pipeline.stages",
            "_publish_variants",
        ),
    ],
)
def test_2836_former_deepvariant_definition_pickles_resolve_and_round_trip(
    old_module: str, new_module: str, name: str
) -> None:
    from wgsextract_cli.commands.call import deepvariant, deepvariant_readiness
    from wgsextract_cli.commands.call.deepvariant_pipeline import (
        models,
        resources,
        stages,
    )

    modules = {
        "wgsextract_cli.commands.call.deepvariant": deepvariant,
        "wgsextract_cli.commands.call.deepvariant_readiness": deepvariant_readiness,
        "wgsextract_cli.commands.call.deepvariant_pipeline.models": models,
        "wgsextract_cli.commands.call.deepvariant_pipeline.resources": resources,
        "wgsextract_cli.commands.call.deepvariant_pipeline.stages": stages,
    }
    moved = getattr(modules[new_module], name)
    legacy = pickle.loads(("c" + old_module + "\n" + name + "\n.").encode())
    assert legacy is moved
    assert moved.__module__ == new_module
    assert pickle.loads(pickle.dumps(moved)) is moved


def test_2836_deepvariant_runners_keep_runtime_parameter_bindings() -> None:
    from typing import get_type_hints

    from wgsextract_cli.api._specs.call_variants import VcfDeepvariantParams
    from wgsextract_cli.commands.call import deepvariant, deepvariant_readiness
    from wgsextract_cli.commands.call.deepvariant_pipeline import stages

    assert get_type_hints(deepvariant.run_deepvariant)["params"] is VcfDeepvariantParams
    assert (
        get_type_hints(deepvariant_readiness.deepvariant_items)["params"]
        is VcfDeepvariantParams
    )
    assert (
        get_type_hints(stages.compatibility_staging)["params"] is VcfDeepvariantParams
    )


@pytest.mark.parametrize(
    ("old_module", "new_module", "name"),
    [
        (
            "wgsextract_cli.commands.ref.needs",
            "wgsextract_cli.commands.tools.needs",
            "command_config",
        ),
        (
            "wgsextract_cli.commands.ref.needs",
            "wgsextract_cli.commands.tools.needs",
            "_with_config",
        ),
        (
            "wgsextract_cli.commands.ref.needs",
            "wgsextract_cli.commands.tools.needs",
            "check_command",
        ),
        (
            "wgsextract_cli.commands.ref.needs",
            "wgsextract_cli.commands.tools.needs",
            "_missing_tool",
        ),
        (
            "wgsextract_cli.commands.ref.needs",
            "wgsextract_cli.commands.tools.needs",
            "parse_command",
        ),
        (
            "wgsextract_cli.commands.ref.needs",
            "wgsextract_cli.commands.tools.needs",
            "parse_command_line",
        ),
        (
            "wgsextract_cli.commands.ref.needs",
            "wgsextract_cli.commands.tools.needs",
            "run_needs",
        ),
        (
            "wgsextract_cli.commands.ref.recheck",
            "wgsextract_cli.commands.data_resources.recheck",
            "run_recheck",
        ),
    ],
)
def test_2836_former_needs_recheck_definition_pickles_resolve_and_round_trip(
    old_module: str, new_module: str, name: str
) -> None:
    from wgsextract_cli.commands.data_resources import recheck
    from wgsextract_cli.commands.tools import needs

    modules = {
        "wgsextract_cli.commands.tools.needs": needs,
        "wgsextract_cli.commands.data_resources.recheck": recheck,
    }
    moved = getattr(modules[new_module], name)
    legacy = pickle.loads(("c" + old_module + "\n" + name + "\n.").encode())
    assert legacy is moved
    assert moved.__module__ == new_module
    assert pickle.loads(pickle.dumps(moved)) is moved


@pytest.mark.parametrize(
    ("old_module", "new_module", "name"),
    [
        (
            "wgsextract_cli.commands.vcf.contig_calling",
            "wgsextract_cli.commands.call.contig_calling",
            "_cram_contigs",
        ),
        (
            "wgsextract_cli.commands.vcf.contig_calling",
            "wgsextract_cli.commands.call.contig_calling",
            "_bam_contigs",
        ),
        (
            "wgsextract_cli.commands.vcf.contig_calling",
            "wgsextract_cli.commands.call.contig_calling",
            "_parallel_contigs",
        ),
        (
            "wgsextract_cli.commands.vcf.contig_calling",
            "wgsextract_cli.commands.call.contig_calling",
            "populated_contigs",
        ),
        (
            "wgsextract_cli.commands.vcf.contig_calling",
            "wgsextract_cli.commands.call.contig_calling",
            "_pipeline",
        ),
        (
            "wgsextract_cli.commands.vcf.contig_calling",
            "wgsextract_cli.commands.call.contig_calling",
            "_single_sample",
        ),
        (
            "wgsextract_cli.commands.vcf.contig_calling",
            "wgsextract_cli.commands.call.contig_calling",
            "_dense_listing",
        ),
        (
            "wgsextract_cli.commands.vcf.contig_calling",
            "wgsextract_cli.commands.call.contig_calling",
            "_Stretch",
        ),
        (
            "wgsextract_cli.commands.vcf.contig_calling",
            "wgsextract_cli.commands.call.contig_calling",
            "_read_stretches",
        ),
        (
            "wgsextract_cli.commands.vcf.contig_calling",
            "wgsextract_cli.commands.call.contig_calling",
            "_pump",
        ),
        (
            "wgsextract_cli.commands.vcf.contig_calling",
            "wgsextract_cli.commands.call.contig_calling",
            "_tee",
        ),
        (
            "wgsextract_cli.commands.vcf.contig_calling",
            "wgsextract_cli.commands.call.contig_calling",
            "_pos",
        ),
        (
            "wgsextract_cli.commands.vcf.contig_calling",
            "wgsextract_cli.commands.call.contig_calling",
            "_split_by_contig",
        ),
        (
            "wgsextract_cli.commands.vcf.contig_calling",
            "wgsextract_cli.commands.call.contig_calling",
            "_Splice",
        ),
        (
            "wgsextract_cli.commands.vcf.contig_calling",
            "wgsextract_cli.commands.call.contig_calling",
            "_ContigCaller",
        ),
        (
            "wgsextract_cli.commands.vcf.contig_calling",
            "wgsextract_cli.commands.call.contig_calling",
            "_split_drawing_batches",
        ),
        (
            "wgsextract_cli.commands.vcf.contig_calling",
            "wgsextract_cli.commands.call.contig_calling",
            "_split_batches",
        ),
        (
            "wgsextract_cli.commands.vcf.contig_calling",
            "wgsextract_cli.commands.call.contig_calling",
            "_then_report",
        ),
        (
            "wgsextract_cli.commands.vcf.contig_calling",
            "wgsextract_cli.commands.call.contig_calling",
            "calling_contigs",
        ),
        (
            "wgsextract_cli.commands.vcf.contig_calling",
            "wgsextract_cli.commands.call.contig_calling",
            "calling_jobs",
        ),
        (
            "wgsextract_cli.commands.vcf.contig_calling",
            "wgsextract_cli.commands.call.contig_calling",
            "mpileup_region_args",
        ),
        (
            "wgsextract_cli.commands.vcf.contig_calling",
            "wgsextract_cli.commands.call.contig_calling",
            "call_small_variants",
        ),
        (
            "wgsextract_cli.commands.vcf.call_cleanup",
            "wgsextract_cli.commands.call.call_cleanup",
            "indel_cleanup_pipeline",
        ),
    ],
)
def test_2836_former_bcftools_definition_pickles_resolve_and_round_trip(
    old_module: str, new_module: str, name: str
) -> None:
    from wgsextract_cli.commands.call import call_cleanup, contig_calling

    modules = {
        "wgsextract_cli.commands.call.contig_calling": contig_calling,
        "wgsextract_cli.commands.call.call_cleanup": call_cleanup,
    }
    moved = getattr(modules[new_module], name)
    legacy = pickle.loads(("c" + old_module + "\n" + name + "\n.").encode())
    assert legacy is moved
    assert moved.__module__ == new_module
    assert pickle.loads(pickle.dumps(moved)) is moved


@pytest.mark.parametrize(
    "name",
    [
        "_library",
        "_record_genome",
        "run_get",
        "run_remove",
        "_catalog_genome",
        "_delete_genome",
        "_install_from_mirrors",
    ],
)
def test_2836_former_reference_genome_function_pickles_resolve(name: str) -> None:
    from wgsextract_cli.commands.ref import genomes

    moved = getattr(genomes, name)
    legacy = pickle.loads(
        ("cwgsextract_cli.commands.ref.library_commands\n" + name + "\n.").encode()
    )
    assert legacy is moved
    assert moved.__module__ == "wgsextract_cli.commands.ref.genomes"
    assert pickle.loads(pickle.dumps(moved)) is moved


def test_2836_reference_genome_runners_keep_runtime_parameter_bindings() -> None:
    from typing import get_type_hints

    from wgsextract_cli.api._specs.ref import RefGetParams, RefRemoveParams
    from wgsextract_cli.commands.ref import genomes, library_commands

    assert get_type_hints(genomes.run_get) == {
        "params": RefGetParams,
        "return": type(None),
    }
    assert get_type_hints(genomes.run_remove) == {
        "params": RefRemoveParams,
        "return": type(None),
    }
    assert library_commands.cmd_get is genomes.cmd_get
    assert library_commands.cmd_remove is genomes.cmd_remove


def test_2836_former_test_genome_runner_pickle_resolves_and_round_trips() -> None:
    from wgsextract_cli.commands.library.mini_genome import run_test_genome

    legacy = pickle.loads(
        b"cwgsextract_cli.commands.ref.mini_genome\nrun_test_genome\n."
    )
    assert legacy is run_test_genome
    assert run_test_genome.__module__ == "wgsextract_cli.commands.library.mini_genome"
    assert pickle.loads(pickle.dumps(run_test_genome)) is run_test_genome


@pytest.mark.parametrize(
    "name", ["_ScoreWindow", "_score_rows", "annotate_from_bigwig"]
)
def test_2836_former_bigwig_score_definitions_pickle_resolve_and_round_trip(
    name: str,
) -> None:
    from wgsextract_cli.commands.annotate import bigwig_scores

    moved = getattr(bigwig_scores, name)
    legacy = pickle.loads(
        ("cwgsextract_cli.commands.vcf.bigwig_scores\n" + name + "\n.").encode()
    )
    assert legacy is moved
    assert moved.__module__ == "wgsextract_cli.commands.annotate.bigwig_scores"
    assert pickle.loads(pickle.dumps(moved)) is moved


@pytest.mark.parametrize(
    "name",
    [
        "run_aadr",
        "run_somalier",
        "run_ancestry_reference",
        "run_yleaf_reference",
        "run_haplogrep_reference",
        "run_gnomad_sv",
        "_delete",
        "run_imputation",
        "run_ybrowse",
        "_record_ybrowse_snapshot",
        "run_gene_map",
        "_download_gene_maps",
        "_delete_gene_maps",
        "_run_downloader",
        "run_clinvar",
        "run_dbsnp",
        "run_revel",
        "run_phylop",
        "run_gnomad",
        "_delete_resource",
        "run_spliceai",
        "run_alphamissense",
        "run_pharmgkb",
        "run_cadd",
        "run_gerp",
        "run_bootstrap",
        "run_microarray_targets",
        "check_gnomad",
        "remove_library_dataset",
    ],
)
def test_2836_former_library_dataset_pickles_resolve_and_round_trip(name: str) -> None:
    from wgsextract_cli.commands.data_resources import datasets

    moved = getattr(datasets, name)
    legacy = pickle.loads(
        ("cwgsextract_cli.commands.ref.library_commands\n" + name + "\n.").encode()
    )
    assert legacy is moved
    assert moved.__module__ == "wgsextract_cli.commands.data_resources.datasets"
    assert pickle.loads(pickle.dumps(moved)) is moved


@pytest.mark.parametrize(
    "name",
    [
        "run_aadr",
        "run_somalier",
        "run_ancestry_reference",
        "run_yleaf_reference",
        "run_haplogrep_reference",
        "run_gnomad_sv",
        "run_imputation",
        "run_ybrowse",
        "run_gene_map",
        "run_clinvar",
        "run_dbsnp",
        "run_revel",
        "run_phylop",
        "run_gnomad",
        "run_spliceai",
        "run_alphamissense",
        "run_pharmgkb",
        "run_cadd",
        "run_gerp",
        "run_microarray_targets",
    ],
)
def test_2836_library_dataset_runtime_parameter_bindings(name: str) -> None:
    from typing import get_type_hints

    from wgsextract_cli.api._specs.data import (
        DataCheckParams,
        DataGetParams,
        DataRemoveParams,
    )
    from wgsextract_cli.commands.data_resources import datasets
    from wgsextract_cli.commands.ref import library_commands

    assert get_type_hints(getattr(datasets, name))["params"] == (
        DataGetParams | DataCheckParams | DataRemoveParams
    )
    assert library_commands._DataOp is datasets._DataOp
    assert get_type_hints(datasets.run_bootstrap)["params"] is DataGetParams
    assert get_type_hints(datasets.check_gnomad)["params"] is DataCheckParams
    assert get_type_hints(datasets.remove_library_dataset)["params"] is DataRemoveParams


@pytest.mark.parametrize(
    "name",
    [
        "build_ref_status",
        "_build_ref_status",
        "_ancestry_status",
        "_cached_files",
        "_yleaf_status",
        "_mitoleaf_status",
        "_haplogrep_status",
        "_bootstrap_status",
        "ref_status_values",
        "print_ref_status",
        "_annotation_label",
        "_annotation_status",
        "_gnomad_release_status",
        "_annotation_build_status",
        "_acmg_status",
        "_chromosome_span",
        "_ybrowse_status",
        "_vep_cache_status",
        "_pharmcat_status",
        "_genome_status",
        "_local_index_file",
        "_index_build_active",
        "_ploidy_status",
        "_mappability_map_status",
        "_path_status",
        "_status_label",
        "_json_bool",
    ],
)
def test_2836_former_library_status_pickles_resolve_and_round_trip(name: str) -> None:
    from wgsextract_cli.commands.ref import library_status as moved_module

    moved = getattr(moved_module, name)
    legacy = pickle.loads(
        ("cwgsextract_cli.commands.ref.status\n" + name + "\n.").encode()
    )
    assert legacy is moved
    assert moved.__module__ == "wgsextract_cli.commands.ref.library_status"
    assert pickle.loads(pickle.dumps(moved)) is moved


@pytest.mark.parametrize("name", ["run_status", "cmd_ref_status"])
def test_2836_former_status_runner_pickles_resolve_and_round_trip(name: str) -> None:
    from wgsextract_cli.commands.ref import status_runner as moved_module

    moved = getattr(moved_module, name)
    legacy = pickle.loads(
        ("cwgsextract_cli.commands.ref.status\n" + name + "\n.").encode()
    )
    assert legacy is moved
    assert moved.__module__ == "wgsextract_cli.commands.ref.status_runner"
    assert pickle.loads(pickle.dumps(moved)) is moved


@pytest.mark.parametrize("name", ["build_data_status"])
def test_2836_former_data_status_pickles_resolve_and_round_trip(name: str) -> None:
    from wgsextract_cli.commands.data_resources import status as moved_module

    moved = getattr(moved_module, name)
    legacy = pickle.loads(
        ("cwgsextract_cli.commands.ref.status\n" + name + "\n.").encode()
    )
    assert legacy is moved
    assert moved.__module__ == "wgsextract_cli.commands.data_resources.status"
    assert pickle.loads(pickle.dumps(moved)) is moved


def test_2836_status_runtime_parameter_bindings_and_shared_exports() -> None:
    from typing import get_type_hints

    from wgsextract_cli.api._specs.data import DataStatusParams
    from wgsextract_cli.api._specs.ref import RefStatusParams
    from wgsextract_cli.commands.data_resources import status as data_status
    from wgsextract_cli.commands.ref import library_status, status, status_runner

    assert get_type_hints(data_status.build_data_status)["params"] is DataStatusParams
    assert get_type_hints(status_runner.run_status)["params"] is RefStatusParams
    assert get_type_hints(library_status.build_ref_status)["params"] is RefStatusParams
    assert get_type_hints(library_status._build_ref_status)["params"] is RefStatusParams
    assert status.ANNOTATION_DATA is library_status.ANNOTATION_DATA
    assert status.resolve_status_library is library_status.resolve_status_library
    assert status._cli_status is status_runner._cli_status


@pytest.mark.parametrize(
    "name",
    [
        "reference_lengths",
        "check_contig_lengths",
        "warn_skipped_contigs",
        "record_count",
        "_spread_lines",
        "_refuse_wrong_build",
        "check_table_build",
        "ref_mismatch_warning",
        "_known_primary_lengths",
        "_builds_conflict",
        "_builds_verified_match",
        "_combine_compatible_builds",
        "_collapse_build_set",
        "_extract_major_builds",
        "_exact_assembly_build",
        "_filename_major_build",
        "_primary_build_from_lengths",
        "_vcf_header_metadata_build",
        "_resolve_vcf_header_build",
        "_is_bgzf_file",
        "_table_build",
        "_sample_table_lines",
        "_probe_indexed_out_of_bounds",
        "_check_table_coordinate_bounds",
        "_warn_build_unverified",
        "check_bigwig_build_concordance",
        "check_annotation_build_concordance",
    ],
)
def test_2836_former_resource_ref_check_pickles_and_runtime_bindings(name: str) -> None:
    from typing import get_type_hints

    from wgsextract_cli.commands.annotate import resource_ref_check

    moved = getattr(resource_ref_check, name)
    legacy = pickle.loads(
        ("cwgsextract_cli.commands.vcf.resource_ref_check\n" + name + "\n.").encode()
    )
    assert legacy is moved
    assert moved.__module__ == "wgsextract_cli.commands.annotate.resource_ref_check"
    assert pickle.loads(pickle.dumps(moved)) is moved
    assert get_type_hints(moved) == {
        key: type(None) if annotation is None else annotation
        for key, annotation in moved.__annotations__.items()
    }
    implementation = getattr(moved, "__wrapped__", moved)
    assert implementation.__globals__ is vars(resource_ref_check)


@pytest.mark.parametrize(
    "name",
    [
        "_PRIMARY_CONTIG_ORDER",
        "_GNOMAD_V4_RE",
        "_GNOMAD_V2_RE",
        "_BUILD_COLUMN_NAMES",
        "_FASTA_SUFFIX_RE",
        "_MAJOR_BUILD_PATTERNS",
        "_BARE_T2T_RE",
        "_TBI_MAX_COORD",
        "_CSI_MAX_COORD",
        "_WRONG_BUILD_MIN_RECORDS",
        "_BUILD_SAMPLE_ROWS",
        "_BUILD_SAMPLE_BLOCKS",
        "_BGZF_HEADER",
    ],
)
def test_2836_resource_ref_check_constants_are_shared(name: str) -> None:
    from wgsextract_cli.commands.annotate import resource_ref_check as current
    from wgsextract_cli.commands.vcf import resource_ref_check as former

    assert getattr(former, name) is getattr(current, name)


@pytest.mark.parametrize(
    "name",
    [
        "annotation_context",
        "resource",
        "require_annotation_file",
        "_staged_output",
        "_move_into_place",
        "_prepare_plain_annotation",
        "prepare_tabix_annotation",
        "_index_tabix_annotation",
        "annotation_chromosomes",
        "_contigs_by_size",
        "_run_annotate",
        "_with_original_ad",
        "_is_unnormalized_non_snv",
        "_split_and_count_non_snvs",
        "annotate_vcf",
        "_clear_annotations",
        "record_annotated",
        "run_filter",
        "run_min_score_filter",
    ],
)
def test_2836_former_annotation_helpers_pickles_and_runtime_bindings(name: str) -> None:
    from typing import get_type_hints

    from wgsextract_cli.commands.annotate import annotation_helpers

    moved = getattr(annotation_helpers, name)
    legacy = pickle.loads(
        ("cwgsextract_cli.commands.vcf.annotation_helpers\n" + name + "\n.").encode()
    )
    assert legacy is moved
    assert moved.__module__ == "wgsextract_cli.commands.annotate.annotation_helpers"
    assert pickle.loads(pickle.dumps(moved)) is moved
    assert get_type_hints(moved) == {
        key: type(None) if annotation is None else annotation
        for key, annotation in moved.__annotations__.items()
    }
    implementation = getattr(moved, "__wrapped__", moved)
    assert implementation.__globals__ is vars(annotation_helpers)


@pytest.mark.parametrize("name", ["_GVCF_REF_ALTS"])
def test_2836_annotation_helpers_constants_are_shared(name: str) -> None:
    from wgsextract_cli.commands.annotate import annotation_helpers as current
    from wgsextract_cli.commands.vcf import annotation_helpers as former

    assert getattr(former, name) is getattr(current, name)


@pytest.mark.parametrize(
    "name",
    [
        "_write_vcf",
        "_bcftools_at_least",
        "_sort_command",
        "_normalized_query_file_identity",
        "_normalized_query_marker",
        "is_query_normalized",
        "mark_query_normalized",
        "_reuse_normalized_query",
        "_normalize_query",
        "_stream_resource",
        "_normalize_resource",
        "_compose",
        "_combined",
        "normalized_clinvar_resource",
        "normalized_inputs",
    ],
)
def test_2836_former_matching_pickles_and_runtime_bindings(name: str) -> None:
    from typing import get_type_hints

    from wgsextract_cli.commands.annotate import matching
    from wgsextract_cli.core import dependency_checks

    owner = dependency_checks if name == "_bcftools_at_least" else matching
    moved = getattr(matching, name)
    legacy = pickle.loads(
        ("cwgsextract_cli.commands.vcf.matching\n" + name + "\n.").encode()
    )
    assert legacy is moved
    assert moved.__module__ == owner.__name__
    assert pickle.loads(pickle.dumps(moved)) is moved
    assert get_type_hints(moved) == {
        key: type(None) if annotation is None else annotation
        for key, annotation in moved.__annotations__.items()
    }
    implementation = getattr(moved, "__wrapped__", moved)
    assert implementation.__globals__ is vars(owner)


@pytest.mark.parametrize(
    "name",
    [
        "_CLINICAL_TAGS",
        "_REF_BLOCK_ALTS",
        "_NORMALIZED_QUERY_SCHEMA",
        "_NORMALIZED_QUERY_CACHE_LIMIT",
    ],
)
def test_2836_matching_constants_are_shared(name: str) -> None:
    from wgsextract_cli.commands.annotate import matching as current
    from wgsextract_cli.commands.vcf import matching as former

    assert getattr(former, name) is getattr(current, name)


@pytest.mark.parametrize("name", ["select_snv_rows", "write_table"])
def test_2836_former_matching_tables_pickles_and_runtime_bindings(name: str) -> None:
    from typing import get_type_hints

    from wgsextract_cli.commands.annotate import matching_tables

    moved = getattr(matching_tables, name)
    legacy = pickle.loads(
        ("cwgsextract_cli.commands.vcf.matching_tables\n" + name + "\n.").encode()
    )
    assert legacy is moved
    assert moved.__module__ == "wgsextract_cli.commands.annotate.matching_tables"
    assert pickle.loads(pickle.dumps(moved)) is moved
    assert get_type_hints(moved) == {
        key: type(None) if annotation is None else annotation
        for key, annotation in moved.__annotations__.items()
    }
    implementation = getattr(moved, "__wrapped__", moved)
    assert implementation.__globals__ is vars(matching_tables)


@pytest.mark.parametrize("name", ["normalized_resource"])
def test_2836_former_resource_cache_pickles_and_runtime_bindings(name: str) -> None:
    from typing import get_type_hints

    from wgsextract_cli.commands.annotate import resource_cache

    moved = getattr(resource_cache, name)
    legacy = pickle.loads(
        ("cwgsextract_cli.commands.vcf.resource_cache\n" + name + "\n.").encode()
    )
    assert legacy is moved
    assert moved.__module__ == "wgsextract_cli.commands.annotate.resource_cache"
    assert pickle.loads(pickle.dumps(moved)) is moved
    assert get_type_hints(moved) == {
        key: type(None) if annotation is None else annotation
        for key, annotation in moved.__annotations__.items()
    }
    implementation = getattr(moved, "__wrapped__", moved)
    assert implementation.__globals__ is vars(resource_cache)


@pytest.mark.parametrize("name", ["run_fake_data"])
def test_2836_former_fake_data_cmd_pickles_and_runtime_bindings(name: str) -> None:
    from typing import get_type_hints

    from wgsextract_cli.commands.dev import fake_data_cmd

    moved = getattr(fake_data_cmd, name)
    legacy = pickle.loads(
        ("cwgsextract_cli.commands.qc.fake_data_cmd\n" + name + "\n.").encode()
    )
    assert legacy is moved
    assert moved.__module__ == "wgsextract_cli.commands.dev.fake_data_cmd"
    assert pickle.loads(pickle.dumps(moved)) is moved
    assert get_type_hints(moved) == {
        key: type(None) if annotation is None else annotation
        for key, annotation in moved.__annotations__.items()
    }
    assert moved.__globals__ is vars(fake_data_cmd)


@pytest.mark.parametrize("name", ["cmd_fake_data"])
def test_2836_fake_data_cmd_bindings_are_shared(name: str) -> None:
    from wgsextract_cli.commands.dev import fake_data_cmd as current
    from wgsextract_cli.commands.qc import fake_data_cmd as former

    assert getattr(former, name) is getattr(current, name)
    assert pickle.loads(
        ("cwgsextract_cli.commands.qc.fake_data_cmd\n" + name + "\n.").encode()
    ) is getattr(current, name)
    assert current.cmd_fake_data.__module__ == current.__name__


@pytest.mark.parametrize(
    "name",
    [
        "fake_contig_name",
        "_apply_legacy_variants",
        "_random_calls",
        "generate_fake_genomics_data",
    ],
)
def test_2836_former_fake_data_pickles_and_runtime_bindings(name: str) -> None:
    from typing import get_type_hints

    from wgsextract_cli.commands.dev import fake_data

    moved = getattr(fake_data, name)
    legacy = pickle.loads(
        ("cwgsextract_cli.commands.qc.fake_data\n" + name + "\n.").encode()
    )
    assert legacy is moved
    assert moved.__module__ == "wgsextract_cli.commands.dev.fake_data"
    assert pickle.loads(pickle.dumps(moved)) is moved
    assert get_type_hints(moved) == {
        key: type(None) if annotation is None else annotation
        for key, annotation in moved.__annotations__.items()
    }
    assert moved.__globals__ is vars(fake_data)


@pytest.mark.parametrize(
    "name",
    [
        "_reference_backed_sequence_provider",
        "_samtools_view_bam_writer_cmd",
        "_write_sam_header",
        "_fast_sam_record",
        "_first_fast_bam_variant_pos",
        "fast_bam_snps",
        "_fast_bam_alt_base",
        "_apply_fast_bam_variants",
        "_stream_fast_bam_sam",
        "_create_fast_fake_bam",
        "_write_fake_reference",
    ],
)
def test_2836_former_bam_writer_pickles_and_runtime_bindings(name: str) -> None:
    from typing import get_type_hints

    from wgsextract_cli.commands.dev import bam_writer

    moved = getattr(bam_writer, name)
    legacy = pickle.loads(
        ("cwgsextract_cli.commands.qc.bam_writer\n" + name + "\n.").encode()
    )
    assert legacy is moved
    assert moved.__module__ == "wgsextract_cli.commands.dev.bam_writer"
    assert pickle.loads(pickle.dumps(moved)) is moved
    assert get_type_hints(moved) == {
        key: type(None) if annotation is None else annotation
        for key, annotation in moved.__annotations__.items()
    }
    assert moved.__globals__ is vars(bam_writer)


@pytest.mark.parametrize(
    "name", ["SamWriter", "SequenceProvider", "_FAST_BAM_VARIANT_SPACING"]
)
def test_2836_bam_writer_bindings_are_shared(name: str) -> None:
    from wgsextract_cli.commands.dev import bam_writer as current
    from wgsextract_cli.commands.qc import bam_writer as former

    assert getattr(former, name) is getattr(current, name)


@pytest.mark.parametrize(
    "name",
    [
        "_index_kind",
        "_parse_header_metadata",
        "_indexed_counts",
        "_unindexed_counts",
        "_content_summary",
        "_render_vcf_info",
        "run_vcf_info",
    ],
)
def test_2836_former_vcf_info_pickles_and_runtime_bindings(name: str) -> None:
    from inspect import get_annotations
    from typing import get_type_hints

    from wgsextract_cli.commands.inspect import vcf

    moved = getattr(vcf, name)
    legacy = pickle.loads(
        ("cwgsextract_cli.commands.vcf.info\n" + name + "\n.").encode()
    )
    assert legacy is moved
    assert moved.__module__ == "wgsextract_cli.commands.inspect.vcf"
    assert pickle.loads(pickle.dumps(moved)) is moved
    assert get_type_hints(moved) == {
        key: type(None) if annotation is None else annotation
        for key, annotation in get_annotations(moved, eval_str=True).items()
    }
    assert moved.__globals__ is vars(vcf)


@pytest.mark.parametrize(
    "name",
    [
        "_MAX_UNINDEXED_SCAN_BYTES",
        "_VCF_FORMAT_RE",
        "_SOURCE_RE",
        "_GATK_RE",
        "_BCFTOOLS_RE",
    ],
)
def test_2836_vcf_info_constants_are_shared(name: str) -> None:
    from wgsextract_cli.commands.inspect import vcf as current
    from wgsextract_cli.commands.vcf import info as former

    assert getattr(former, name) is getattr(current, name)


@pytest.mark.parametrize(
    "name",
    [
        "_vcf_stem",
        "_discvrseq_argv",
        "_granite_argv",
        "_variantqc_label",
        "_fresh_tbi",
        "_variantqc_input",
        "run_variantqc",
        "_pedigree_gender",
        "_pedigree_has_parents",
        "_summarize_granite_json",
        "_run_granite_with_diploid_fallback",
        "run_granite_qc",
    ],
)
def test_2836_former_vcf_qc_pickles_and_runtime_bindings(name: str) -> None:
    from typing import get_type_hints

    from wgsextract_cli.commands.qc import vcf_tools

    moved = getattr(vcf_tools, name)
    legacy = pickle.loads(
        ("cwgsextract_cli.commands.vcf.qc_tools\n" + name + "\n.").encode()
    )
    assert legacy is moved
    assert moved.__module__ == "wgsextract_cli.commands.qc.vcf_tools"
    assert pickle.loads(pickle.dumps(moved)) is moved
    hints = get_type_hints(moved)
    assert hints.keys() == moved.__annotations__.keys()
    assert all(not isinstance(annotation, str) for annotation in hints.values())
    assert moved.__globals__ is vars(vcf_tools)
