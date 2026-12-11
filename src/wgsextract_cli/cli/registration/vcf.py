from __future__ import annotations

import argparse

from wgsextract_cli.api._clair3_onnx import VcfClair3OnnxParams
from wgsextract_cli.api.vcf_specs.compare import VcfCompareParams
from wgsextract_cli.api.vcf_specs.files import (
    VcfCompressParams,
    VcfExportParams,
    VcfFilterParams,
    VcfGvcfToVcfParams,
    VcfIndexParams,
    VcfInfoParams,
    VcfMergeParams,
    VcfRepairParams,
    VcfSortParams,
    VcfTrioParams,
    VcfUnindexParams,
)
from wgsextract_cli.cli._lazy import command_handler
from wgsextract_cli.cli.registration._vcf_input import add_vcf_command
from wgsextract_cli.commands._certification import REPO, experimental, tested, validated
from wgsextract_cli.commands._command_needs import (
    _CALL,
    _VCF,
    MINUTES,
    SECONDS,
    _n,
)
from wgsextract_cli.core.command_messages.vcf import CLI_HELP

_REVIEWED = "2026-11-25"
_TESTS = f"{REPO}/blob/main/tests"
_WINDOWS_30X = f"{REPO}/issues/1024#issuecomment-7046241211"
_ONT = f"{REPO}/blob/main/docs/ont.md"
CERTIFICATION = {
    "vcf clair3-onnx": experimental(
        "2026-12-01",
        "Checks inference only; not a native Windows BAM-to-VCF pipeline.",
        f"{REPO}/issues/1120",
    ),
    "vcf filter": tested(
        _REVIEWED,
        "test_vcf_commands.py",
        "Filtering of fixture variants checked with bcftools.",
    ),
    "vcf export": tested(
        _REVIEWED,
        "test_vcf_table.py",
        "Tabular exports checked against fixture variant calls.",
    ),
    "vcf repair": tested(
        _REVIEWED,
        "test_vcf_prepare.py",
        "Normalization, indexing and legacy FTDNA FILTER repair checked on fixture VCFs.",
    ),
    "vcf compare": validated(
        _REVIEWED,
        "Normalized allele and gVCF comparison checked on a 12 kb HG002 slice; no whole-genome or inheritance claim.",
        ("Linux",),
        f"{REPO}/issues/1295#issuecomment-7160979567",
        f"{_TESTS}/test_vcf_compare.py",
    ),
    "vcf info": tested(
        _REVIEWED, "test_vcf_info.py", "VCF statistics and build checks on fixtures."
    ),
    "vcf index": tested(
        _REVIEWED, "test_vcf_info.py", "Tabix and CSI indexes of fixture VCFs."
    ),
    "vcf unindex": tested(
        _REVIEWED, "test_vcf_info.py", "Index removal on fixture VCFs."
    ),
    "vcf compress": tested(
        _REVIEWED,
        "test_vcf_info.py",
        "Gzip and plain fixture VCFs recompressed as BGZF, content unchanged.",
    ),
    "vcf sort": tested(
        _REVIEWED,
        "test_vcf_info.py",
        "Unsorted and sorted fixture VCFs coordinate-sorted into indexed BGZF VCFs.",
    ),
    "vcf gvcf-to-vcf": tested(
        _REVIEWED,
        "test_vcf_info.py",
        "Variant calls of fixture GATK and bcftools gVCFs checked with bcftools.",
    ),
    "vcf merge": tested(
        _REVIEWED,
        "test_vcf_call.py",
        "Fixture SNP, indel and SV VCFs merged and checked with bcftools.",
    ),
    "vcf trio": tested(
        _REVIEWED,
        "test_trio_vcfs.py",
        "Trio sample and inheritance states checked on fixture variants.",
    ),
}

NEEDS = {
    "vcf info": _n(SECONDS, "bcftools", optional="htsfile samtools tabix"),
    "vcf index": _n(SECONDS, "bcftools"),
    "vcf unindex": _n(SECONDS),
    "vcf compress": _n(MINUTES, "bcftools", "bgzip", optional="tabix"),
    "vcf sort": _n(MINUTES, "bcftools", "tabix"),
    "vcf gvcf-to-vcf": _n(MINUTES, "bcftools", "tabix"),
    "vcf merge": _n(MINUTES, "bcftools", "tabix", optional="bgzip"),
    "vcf filter": _n(MINUTES, *_VCF, optional="bgzip samtools"),
    "vcf export": _n(MINUTES, "bcftools", optional="bgzip tabix"),
    "vcf compare": _n(MINUTES, "bcftools", optional="samtools tabix"),
    "vcf repair": _n(MINUTES, *_VCF),
    "vcf trio": _n(MINUTES, *_CALL, optional="bgzip"),
    "vcf clair3-onnx": _n(MINUTES, scale=" per tensor file"),
}


cmd_clair3_onnx = command_handler(
    "wgsextract_cli.commands.clair3_onnx", "run_inference", VcfClair3OnnxParams
)
cmd_filter = command_handler("wgsextract_cli.commands.vcf.filter_trio", "cmd_filter")
cmd_compare = command_handler("wgsextract_cli.commands.vcf.compare", "cmd_compare")
cmd_info = command_handler("wgsextract_cli.commands.vcf.info", "cmd_vcf_info")
cmd_index = command_handler("wgsextract_cli.commands.vcf.index_files", "cmd_vcf_index")
cmd_unindex = command_handler(
    "wgsextract_cli.commands.vcf.index_files", "cmd_vcf_unindex"
)
cmd_bgzf = command_handler("wgsextract_cli.commands.vcf.index_files", "cmd_vcf_bgzf")
cmd_sort = command_handler("wgsextract_cli.commands.vcf.index_files", "cmd_vcf_sort")
cmd_gvcf_to_vcf = command_handler(
    "wgsextract_cli.commands.vcf.index_files", "cmd_gvcf_to_vcf"
)
cmd_merge = command_handler("wgsextract_cli.commands.vcf.merge", "cmd_vcf_merge")
cmd_repair = command_handler("wgsextract_cli.commands.vcf.repair", "cmd_repair")
cmd_table = command_handler("wgsextract_cli.commands.vcf.export", "cmd_table")
cmd_trio = command_handler("wgsextract_cli.commands.vcf.filter_trio", "cmd_trio")


def register(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
    base_parser: argparse.ArgumentParser,
) -> None:
    parser = subparsers.add_parser("vcf", help=CLI_HELP["cmd_vcf"])
    vcf_subs = parser.add_subparsers(dest="vcf_cmd", required=True)
    add_vcf_command(
        vcf_subs,
        base_parser,
        CLI_HELP["cmd_filter"],
        VcfFilterParams,
        cmd_filter,
    )
    add_vcf_command(
        vcf_subs,
        base_parser,
        "Export one row per ALT with annotations and provenance to TSV, Parquet or SQLite.",
        VcfExportParams,
        cmd_table,
    )
    add_vcf_command(
        vcf_subs,
        base_parser,
        CLI_HELP["cmd_vcf-prepare"],
        VcfRepairParams,
        cmd_repair,
    )
    add_vcf_command(
        vcf_subs, base_parser, CLI_HELP["cmd_trio"], VcfTrioParams, cmd_trio
    )
    add_vcf_command(
        vcf_subs,
        base_parser,
        "Compare normalized small alleles across local callsets.",
        VcfCompareParams,
        cmd_compare,
    )
    add_vcf_command(
        vcf_subs,
        base_parser,
        "Predict Clair3 probabilities from precomputed tensors with ONNX Runtime CPU.",
        VcfClair3OnnxParams,
        cmd_clair3_onnx,
    )
    for help_text, cls, func in (
        (
            "Summarize a VCF, gVCF or BCF: build, samples, format and record counts.",
            VcfInfoParams,
            cmd_info,
        ),
        (
            "Index a bgzipped VCF (.tbi) or a BCF (.csi) in place.",
            VcfIndexParams,
            cmd_index,
        ),
        (
            "Delete a VCF's index files (.tbi, .csi).",
            VcfUnindexParams,
            cmd_unindex,
        ),
        (
            "Recompress a VCF as BGZF and index it.",
            VcfCompressParams,
            cmd_bgzf,
        ),
        (
            "Coordinate-sort a VCF as BGZF and index it.",
            VcfSortParams,
            cmd_sort,
        ),
        (
            "Convert gVCF variant calls to VCF.",
            VcfGvcfToVcfParams,
            cmd_gvcf_to_vcf,
        ),
        (
            "Merge one sample's VCFs into one.",
            VcfMergeParams,
            cmd_merge,
        ),
    ):
        add_vcf_command(vcf_subs, base_parser, help_text, cls, func)
