"""Reject unavailable features before resolving inputs or creating outputs."""

import argparse
import sys

from wgsextract_cli.core.native_support import require_native_tool
from wgsextract_cli.core.reference_resolver import ReferenceLibrary
from wgsextract_cli.core.utils import UsageError, WGSExtractError
from wgsextract_cli.core.windows_arm64 import (
    assert_native_windows_python,
    unsupported_windows_arm64_tool,
)

_WINDOWS_VCF_TOOLS = {
    "freebayes": "FreeBayes",
    "deepvariant": "DeepVariant",
}
_WINDOWS_HEALTH_TOOLS = {
    "cyp2d6": "Cyrius",
    "smn": "SMNCopyNumberCaller",
    "hla": "T1K",
    "repeats": "ExpansionHunter",
}


def _phylop_needs_bigwig(args: argparse.Namespace) -> bool:
    from wgsextract_cli.core.vcf_input import select_vcf_input

    resource = getattr(args, "phylop_file", None)
    if not resource:
        # Library resolution reads metadata only, without preparing the input
        # or creating outputs. Keep table-backed annotation available.
        lib = ReferenceLibrary(
            getattr(args, "ref", None),
            input_path=select_vcf_input(args),
        )
        resource = lib.phylop_file
    return not resource or str(resource).lower().endswith((".bw", ".bigwig"))


def _require_for_option(tool: str) -> None:
    """A tool only an option (such as --gpu) asked for: refusing it is a usage
    error (exit 2), since the command runs without that option."""
    try:
        require_native_tool(tool)
    except WGSExtractError as error:
        raise UsageError(str(error)) from error


def verify_platform_support(args: argparse.Namespace) -> None:
    """Refuse what this platform can't run: a usage error (exit 2) when only
    the chosen options are unsupported, a failure (exit 1) when the command or
    the input itself is."""
    command = getattr(args, "command", None)
    call_cmd = getattr(args, "call_cmd", None)
    annotate_cmd = getattr(args, "annotate_cmd", None)
    reads_cmd = getattr(args, "reads_cmd", None)
    is_align_cmd = command == "reads" and reads_cmd in {"align", "realign"}
    if is_align_cmd and getattr(args, "gpu", False):
        _require_for_option("parabricks")
    if is_align_cmd and getattr(args, "platform", None) == "ultima":
        require_native_tool("gatk")
    if command == "deps" and getattr(args, "tool", None):
        require_native_tool(args.tool)
    if command == "vcf":
        subcommand = getattr(args, "vcf_cmd", None)
        if subcommand in {"gatk", "deepvariant"}:
            require_native_tool("gatk" if subcommand == "gatk" else "run_deepvariant")
            if getattr(args, "gpu", False) and subcommand == "deepvariant":
                from wgsextract_cli.commands.vcf.deepvariant import require_gpu_host

                require_gpu_host()
            elif getattr(args, "gpu", False):
                _require_for_option("parabricks")
        elif subcommand == "clair3":
            from wgsextract_cli.commands.vcf.clair3 import require_supported_platform

            require_supported_platform()
    if command == "call":
        if call_cmd == "impute":
            from wgsextract_cli.commands.call.imputation import (
                require_supported_platform as require_imputation_platform,
            )

            require_imputation_platform()
        elif call_cmd == "phase":
            from wgsextract_cli.commands.call.phasing import (
                require_supported_platform as require_phasing_platform,
            )

            require_phasing_platform()
    if command == "health" and getattr(args, "health_cmd", None) == "acmg":
        from wgsextract_cli.core.acmg import require_opt_in

        require_opt_in(bool(getattr(args, "research_acmg", False)))
    if command == "ancestry" and getattr(args, "ancestry_cmd", None) == "relate":
        from wgsextract_cli.commands.ancestry.relate import (
            require_supported_platform as require_somalier_platform,
        )

        require_somalier_platform()
    if command == "methylation" and getattr(args, "methylation_cmd", None) == "pileup":
        from wgsextract_cli.commands.methylation import (
            require_supported_platform as require_modkit_platform,
        )

        require_modkit_platform()
    if (
        not sys.platform.startswith("linux")
        and getattr(args, "gpu", False)
        and (
            is_align_cmd
            or (
                command == "vcf"
                and getattr(args, "vcf_cmd", None) in ("gatk", "deepvariant")
            )
        )
    ):
        raise UsageError(
            "--gpu is not supported on this platform; use Linux with an NVIDIA GPU."
        )
    if sys.platform != "win32":
        return
    if command == "vcf":
        reason = unsupported_windows_arm64_tool(getattr(args, "vcf_cmd", "") or "")
        if reason:
            raise WGSExtractError(reason)
    try:
        assert_native_windows_python()
    except ValueError as error:
        raise WGSExtractError(str(error)) from error
    tool = None
    # The tool is unsupported only because an option chose it.
    chosen_by_option = False
    if command == "vep" or (command == "annotate" and annotate_cmd == "vep"):
        from wgsextract_cli.core.config import settings
        from wgsextract_cli.core.vep_engines import vep_engine

        engine = vep_engine(getattr(args, "engine", None) or settings.get("vep_engine"))
        if not engine.supported_here():
            raise WGSExtractError(
                f"{engine.label} is not supported on Windows; use --engine vep-rs "
                '(or set vep_engine = "vep-rs" in config.toml).'
            )
    elif command == "vcf":
        subcommand = getattr(args, "vcf_cmd", "") or ""
        tool = _WINDOWS_VCF_TOOLS.get(subcommand)
    elif command == "annotate":
        if annotate_cmd == "gerp" or (
            annotate_cmd == "phylop" and _phylop_needs_bigwig(args)
        ):
            tool = "pyBigWig"
    elif command == "call":
        if call_cmd == "cnv":
            tool = "delly"
        if call_cmd == "all":
            from wgsextract_cli.api.vcf_specs.calling import call_types

            types = call_types(getattr(args, "types", None) or "snp,indel")
            # SV and CNV are unsupported only because --types chose them.
            chosen_by_option = True
            if "sv" in types:
                tool = getattr(args, "sv_caller", None) or (
                    "pbsv/sniffles"
                    if getattr(args, "pacbio", False)
                    else "sniffles"
                    if getattr(args, "ont", False) or getattr(args, "long_read", False)
                    else "delly"
                )
            elif "cnv" in types:
                tool = "delly"
        if call_cmd == "sv":
            tool = getattr(args, "caller", None) or (
                "pbsv/sniffles"
                if getattr(args, "pacbio", False)
                else "sniffles"
                if getattr(args, "ont", False) or getattr(args, "long_read", False)
                else "delly"
            )
    elif command == "qc" and getattr(args, "qc_cmd", None) == "contamination":
        tool = "VerifyBamID2"
    elif command == "health":
        tool = _WINDOWS_HEALTH_TOOLS.get(getattr(args, "health_cmd", "") or "")
    elif command == "ref" and getattr(args, "ref_cmd", None) in ("phylop", "gerp"):
        tool = "pyBigWig"
    elif is_align_cmd and getattr(args, "aligner", None) == "pbmm2":
        tool = "pbmm2"
        chosen_by_option = True
    if tool:
        error_type = UsageError if chosen_by_option else WGSExtractError
        raise error_type(
            f"{tool} is not supported on Windows; use this feature on Linux or macOS."
        )
