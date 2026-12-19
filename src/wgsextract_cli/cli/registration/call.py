from __future__ import annotations

import argparse

from wgsextract_cli.api._cli_args import add_typed_subcommand
from wgsextract_cli.api._specs.call import CallMtParams, CallYParams
from wgsextract_cli.api._specs.call_clair3_onnx import CallClair3OnnxParams
from wgsextract_cli.api.vcf_specs.calling import (
    CallAllParams,
    CallCnvParams,
    CallPhaseParams,
    CallSmallParams,
    CallSvParams,
)
from wgsextract_cli.api.vcf_specs.files import CallImputeParams
from wgsextract_cli.cli._lazy import command_handler
from wgsextract_cli.cli.registration._vcf_input import add_vcf_command
from wgsextract_cli.core.command_messages.extract import CLI_HELP as EXTRACT_HELP
from wgsextract_cli.core.command_messages.vcf import CLI_HELP

cmd_mito_vcf = command_handler("wgsextract_cli.commands.extract", "cmd_mito_vcf")
cmd_ydna_vcf = command_handler("wgsextract_cli.commands.extract", "cmd_ydna_vcf")
cmd_small = command_handler(
    "wgsextract_cli.commands.call.small", "run_small", CallSmallParams
)
cmd_call = command_handler("wgsextract_cli.commands.call.all", "cmd_call")
cmd_cnv = command_handler("wgsextract_cli.commands.call.structural", "cmd_cnv")
cmd_sv = command_handler("wgsextract_cli.commands.call.structural", "cmd_sv")
cmd_phase = command_handler("wgsextract_cli.commands.call.phasing", "cmd_phase")
cmd_impute = command_handler("wgsextract_cli.commands.call.imputation", "cmd_impute")
cmd_clair3_onnx = command_handler(
    "wgsextract_cli.commands.call.clair3_onnx", "run_inference", CallClair3OnnxParams
)


def register(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
    base_parser: argparse.ArgumentParser,
) -> None:
    parser = subparsers.add_parser(
        "call", help="Call variants, phase calls or impute genotypes."
    )
    subs = parser.add_subparsers(dest="call_cmd", required=True)
    for help_text, cls, func in (
        (
            CLI_HELP["cmd_small"],
            CallSmallParams,
            cmd_small,
        ),
        (CLI_HELP["cmd_call"], CallAllParams, cmd_call),
        (CLI_HELP["cmd_cnv"], CallCnvParams, cmd_cnv),
        (CLI_HELP["cmd_sv"], CallSvParams, cmd_sv),
        (EXTRACT_HELP["cmd_call-mt"], CallMtParams, cmd_mito_vcf),
        (EXTRACT_HELP["cmd_call-y"], CallYParams, cmd_ydna_vcf),
        (
            "Predict Clair3 probabilities from precomputed tensors with ONNX Runtime CPU.",
            CallClair3OnnxParams,
            cmd_clair3_onnx,
        ),
    ):
        add_typed_subcommand(subs, base_parser, cls, func, help_text=help_text)
    add_vcf_command(
        subs, base_parser, CLI_HELP["cmd_phase"], CallPhaseParams, cmd_phase
    )
    add_vcf_command(
        subs,
        base_parser,
        CLI_HELP["cmd_impute"],
        CallImputeParams,
        cmd_impute,
    )
