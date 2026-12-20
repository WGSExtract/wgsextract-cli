"""#2836: parameter moves retain every former defining-module pickle lookup."""

import pickle

import pytest

from wgsextract_cli import api
from wgsextract_cli.api._params import Params
from wgsextract_cli.api._specs import call_variants
from wgsextract_cli.api._specs._extract_common import _ExtractParams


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
