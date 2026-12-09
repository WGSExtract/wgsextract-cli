"""``info --input <file>`` describes any sample file: a BAM/CRAM itself, and
a FASTQ, VCF or microarray raw-data file through that kind's own command
(``fastq info``, ``vcf info``, ``info chip``). The run is that command's, so
its manifest, card and next steps are the same as when it is typed."""

from __future__ import annotations

import argparse
from pathlib import Path

from wgsextract_cli.cli._lazy import command_handler

# kind -> (command, its handler, the info options it also takes). Literal
# module names: CI's test selector resolves each handler statically.
_ROUTES = {
    "fastq": (
        "fastq info",
        command_handler("wgsextract_cli.commands.fastq_info", "cmd_info"),
        (),
    ),
    "vcf": (
        "vcf info",
        command_handler("wgsextract_cli.commands.vcf.info", "cmd_vcf_info"),
        (),
    ),
    "microarray": (
        "info chip",
        command_handler("wgsextract_cli.commands.info.chip", "run"),
        ("detailed",),
    ),
    "dfasta": (
        "raw info",
        command_handler("wgsextract_cli.commands.raw_info", "cmd_info"),
        ("detailed",),
    ),
}
# info's own options for a BAM/CRAM, by destination.
_ALIGNMENT_OPTIONS = {
    "detailed": "--detailed",
    "table_format": "--format",
    "csv": "--csv",
    "cache": "--cache/--no-cache",
}
_NAMES = {
    "fastq": "a FASTQ",
    "vcf": "a VCF",
    "microarray": "a microarray raw-data file",
    "dfasta": "a diploid consensus FASTA (.dfna)",
}


def route_info(args: argparse.Namespace, parser: argparse.ArgumentParser) -> None:
    """Point a bare ``info`` run at the command for its input's kind; a
    usage error (as `info`'s) for a FASTA or an option that kind
    doesn't take. With --genome and no --input, the genome's BAM/CRAM is
    described as before."""
    if getattr(args, "_command", None) != "info" or getattr(args, "info_cmd", None):
        return
    source = getattr(args, "input", None)
    typed: set[str] = getattr(args, "_explicit_dests", set())
    if not source or (getattr(args, "genome", None) and "input" not in typed):
        return
    from wgsextract_cli.core.input_kinds import input_kind

    kind = input_kind(source)
    shown = Path(source).name
    if kind == "alignment":
        return
    if kind == "dfasta":
        _usage_error(
            parser,
            f"{shown} is a diploid consensus FASTA (.dfna): info currently "
            "describes BAM/CRAM, FASTQ, VCF and microarray raw-data files. "
            "Use 'raw from-fasta' to convert it to a gVCF.",
        )
    if kind == "fasta":
        _usage_error(
            parser,
            f"{shown} is a FASTA: info describes BAM/CRAM, FASTQ, VCF and "
            "microarray raw-data files. For a reference genome use 'ref verify' "
            "or 'ref count-ns'; for a consensus FASTA, 'raw from-fasta' makes "
            "a RAW file from it.",
        )
    command, handler, kept = _ROUTES[kind]
    for dest, flag in _ALIGNMENT_OPTIONS.items():
        if dest in typed and dest not in kept:
            _usage_error(
                parser,
                f"{flag} is for a BAM/CRAM; {shown} is {_NAMES[kind]} "
                f"(info runs '{command}' for it).",
            )
    args._command = command
    args.func = handler
    if kind == "vcf":
        # As `vcf info` registers it: --input is the one VCF it reads.
        args.vcf_input = None
        args._one_vcf_input = True


def _usage_error(parser: argparse.ArgumentParser, message: str) -> None:
    from wgsextract_cli.cli.help import resolve_command

    resolve_command(parser, ["info"]).error(message)
