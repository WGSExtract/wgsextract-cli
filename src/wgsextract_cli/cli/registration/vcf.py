from __future__ import annotations

import argparse

from wgsextract_cli.api._clair3_onnx import VcfClair3OnnxParams
from wgsextract_cli.api.vcf_specs.compare import VcfCompareParams
from wgsextract_cli.api.vcf_specs.files import (
    VcfCompressParams,
    VcfConvertParams,
    VcfExportParams,
    VcfFilterParams,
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
from wgsextract_cli.core.command_messages.vcf import CLI_HELP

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
cmd_convert = command_handler(
    "wgsextract_cli.commands.vcf.index_files", "cmd_vcf_convert"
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
            "Convert a gVCF's variant calls to VCF (--to vcf).",
            VcfConvertParams,
            cmd_convert,
        ),
        (
            "Merge one sample's VCFs into one.",
            VcfMergeParams,
            cmd_merge,
        ),
    ):
        add_vcf_command(vcf_subs, base_parser, help_text, cls, func)
