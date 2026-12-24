"""Reject unavailable features before resolving inputs or creating outputs."""

from __future__ import annotations

import argparse
import platform
import sys

from wgsextract_cli.api._params import Params
from wgsextract_cli.core.native_support import (
    require_installable_tool,
    require_native_tool,
)
from wgsextract_cli.core.reference_resolver import ReferenceLibrary
from wgsextract_cli.core.tool_catalog import (
    clair3_host_supported,
    imputation_host_supported,
)
from wgsextract_cli.core.utils import UsageError, WGSExtractError
from wgsextract_cli.core.windows_arm64 import (
    assert_native_windows_python,
    unsupported_windows_arm64_tool,
)

PHASING_WINDOWS_UNSUPPORTED = (
    "WhatsHap and LongPhase are not available on Windows (Bioconda builds them "
    "for Linux and macOS only). Run `call phase` on Linux or macOS, for example "
    "under WSL2."
)
CLAIR3_WINDOWS_UNSUPPORTED = (
    "Clair3 is not available on Windows (Bioconda builds it for Linux and macOS "
    "only). Run `call small --caller clair3` on Linux, for example under WSL2."
)
SOMALIER_WINDOWS_UNSUPPORTED = (
    "somalier is not available on Windows (Bioconda builds it for Linux and "
    "macOS only). Run `ancestry relate` on Linux or macOS, for example under WSL2."
)
MODKIT_WINDOWS_UNSUPPORTED = (
    "modkit is not available on Windows (Bioconda and ONT build it for Linux "
    "and macOS only). Run this methylation command on Linux or macOS, for example "
    "under WSL2."
)


def require_gpu_host() -> None:
    """Refuse --gpu where neither Parabricks nor Google's ULTIMA GPU image
    runs: both are x86-64 Linux only."""
    if not sys.platform.startswith("linux"):
        raise UsageError(
            "--gpu is not supported on this platform; use Linux with an NVIDIA GPU."
        )
    if platform.machine().lower() not in {"x86_64", "amd64"}:
        raise UsageError(
            "--gpu is not supported on Linux ARM64: Parabricks and Google's "
            "ULTIMA GPU image are x86-64 only. Use the native CPU pipeline instead."
        )


def require_clair3_platform() -> None:
    if sys.platform == "win32":
        raise WGSExtractError(CLAIR3_WINDOWS_UNSUPPORTED)
    if not clair3_host_supported():
        raise WGSExtractError(
            "Clair3 runs on Linux (x86-64, ARM64) and Apple Silicon macOS only; "
            "Bioconda has no Clair3 2.x build for this host. Use `call small --caller deepvariant` "
            "(the ONT default) here."
        )


def _require_windows_deepvariant() -> None:
    """DeepVariant on Windows x64 is the optional wgse-deepvariant package:
    refuse without it, or with deepvariant_native = "off"."""
    from wgsextract_cli.core import native_deepvariant
    from wgsextract_cli.core.config import settings

    if native_deepvariant.installed():
        return
    setting = native_deepvariant.ENGINE_SETTING
    off = str(settings.get(setting) or "").lower() == "off"
    raise WGSExtractError(
        "DeepVariant is not supported on Windows "
        + (f'with {setting} = "off" in config.toml' if off else "without its package")
        + "; use this feature on Linux or macOS"
        + (
            f', or set {setting} = "auto" to run the wgse-deepvariant package.'
            if off
            else f". {native_deepvariant.WINDOWS_INSTALL_HINT}"
        )
    )


def require_phasing_platform() -> None:
    if sys.platform == "win32":
        raise WGSExtractError(PHASING_WINDOWS_UNSUPPORTED)


def require_somalier_platform() -> None:
    if sys.platform == "win32":
        raise WGSExtractError(SOMALIER_WINDOWS_UNSUPPORTED)


def require_modkit_platform() -> None:
    if sys.platform == "win32":
        raise WGSExtractError(MODKIT_WINDOWS_UNSUPPORTED)


_WINDOWS_SMALL_CALLERS = {
    "freebayes": "FreeBayes",
}
_WINDOWS_HEALTH_TOOLS = {
    "cyp2d6": "Cyrius",
    "smn": "SMNCopyNumberCaller",
    "hla": "T1K",
    "repeats": "ExpansionHunter",
}
_BACKEND_SMALL_CALLERS = {
    "VcfSnpParams": "bcftools",
    "VcfIndelParams": "bcftools",
    "VcfFreebayesParams": "freebayes",
    "VcfGatkParams": "gatk",
    "VcfDeepvariantParams": "deepvariant",
    "VcfClair3Params": "clair3",
}
_SUBCOMMAND_ATTRS = {
    "call": "call_cmd",
    "annotate": "annotate_cmd",
    "reads": "reads_cmd",
    "health": "health_cmd",
    "ancestry": "ancestry_cmd",
    "methylation": "methylation_cmd",
    "qc": "qc_cmd",
    "ref": "ref_cmd",
    "data": "data_cmd",
}


def _command_parts(
    target: Params | argparse.Namespace,
) -> tuple[str | None, str | None]:
    """Return ``(group, subcommand)`` for either a Params instance or parsed CLI args."""
    if isinstance(target, Params):
        words = target.COMMAND.split()
        return (words[0] if words else None, words[1] if len(words) > 1 else None)
    command = getattr(target, "command", None)
    if command is None:
        raw = str(getattr(target, "_command", "") or "").split()
        return (raw[0] if raw else None, raw[1] if len(raw) > 1 else None)
    sub_attr = _SUBCOMMAND_ATTRS.get(str(command))
    sub = getattr(target, sub_attr, None) if sub_attr else None
    return str(command), (str(sub) if sub is not None else None)


def _small_caller(
    target: Params | argparse.Namespace, command: str | None, subcommand: str | None
) -> str | None:
    if command != "call" or subcommand != "small":
        return None
    caller = getattr(target, "caller", None)
    if caller is not None:
        return str(caller)
    return _BACKEND_SMALL_CALLERS.get(type(target).__name__)


def _phylop_needs_bigwig(args: Params | argparse.Namespace) -> bool:
    from wgsextract_cli.core.vcf_input import select_vcf_input

    resource = getattr(args, "phylop_file", None)
    if not resource:
        # Library resolution reads metadata only, without preparing the input
        # or creating outputs. Keep table-backed annotation available.
        ref = getattr(args, "ref", None)
        lib = ReferenceLibrary(
            str(ref) if ref is not None else None,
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


def _rgatk_bypasses_java_gatk_block(args: Params | argparse.Namespace) -> bool:
    """Whether a CPU GATK-backed command resolves to native Rust ``rgatk``."""
    if (
        getattr(args, "gpu", False)
        or getattr(args, "pair_hmm_neon", None) is not None
        or getattr(args, "pair_hmm_cuda", None) is not None
    ):
        return False
    from wgsextract_cli.core.gatk_engines import configured_engine

    engine = configured_engine()
    if engine == "rgatk":
        return True
    if engine != "auto":
        return False
    from wgsextract_cli.core.dependencies import get_tool_path

    try:
        return get_tool_path("rgatk") is not None
    except AttributeError:
        # Simulated win32 on POSIX lacks shutil._winapi.
        return False


def verify_platform_support(args: Params | argparse.Namespace) -> None:
    """Refuse what this platform can't run: a usage error (exit 2) when only
    the chosen options are unsupported, a failure (exit 1) when the command or
    the input itself is."""
    command, subcommand = _command_parts(args)
    is_align_cmd = command == "reads" and subcommand in {"align", "realign"}
    if is_align_cmd and getattr(args, "gpu", False):
        _require_for_option("parabricks")
    if is_align_cmd and getattr(args, "platform", None) == "ultima":
        require_native_tool(
            "rgatk" if _rgatk_bypasses_java_gatk_block(args) else "gatk"
        )
    if command == "tools" and (tools_tool := getattr(args, "tool", None)):
        name = (
            args.COMMAND if isinstance(args, Params) else getattr(args, "_command", "")
        )
        if name == "tools install":
            require_installable_tool(str(tools_tool))
        else:
            require_native_tool(str(tools_tool))
    small_caller = _small_caller(args, command, subcommand)
    if small_caller:
        if small_caller in {"gatk", "deepvariant"}:
            if small_caller == "gatk":
                require_native_tool(
                    "rgatk" if _rgatk_bypasses_java_gatk_block(args) else "gatk"
                )
            else:
                require_native_tool("run_deepvariant")
            if getattr(args, "gpu", False) and small_caller == "deepvariant":
                require_gpu_host()
            elif getattr(args, "gpu", False):
                _require_for_option("parabricks")
        elif small_caller == "clair3":
            require_clair3_platform()
    if command == "call":
        if subcommand == "impute":
            if not imputation_host_supported():
                raise WGSExtractError(
                    "Imputation supports Linux and macOS (x86-64 and ARM64), "
                    "and Windows x64. Windows ARM64 is not supported."
                )
        elif subcommand == "phase":
            require_phasing_platform()
    if command == "health" and subcommand == "acmg":
        from wgsextract_cli.core.acmg import require_opt_in

        require_opt_in(bool(getattr(args, "research_acmg", False)))
    if command == "ancestry" and subcommand == "relate":
        require_somalier_platform()
    if command == "methylation" and subcommand == "pileup":
        require_modkit_platform()
    if (
        not sys.platform.startswith("linux")
        and getattr(args, "gpu", False)
        and (is_align_cmd or (small_caller in ("gatk", "deepvariant")))
    ):
        raise UsageError(
            "--gpu is not supported on this platform; use Linux with an NVIDIA GPU."
        )
    if sys.platform != "win32":
        return
    if small_caller:
        reason = unsupported_windows_arm64_tool(small_caller)
        if reason and small_caller == "gatk" and _rgatk_bypasses_java_gatk_block(args):
            reason = None
        if reason:
            raise WGSExtractError(reason)
    try:
        assert_native_windows_python()
    except ValueError as error:
        raise WGSExtractError(str(error)) from error
    tool = None
    # The tool is unsupported only because an option chose it.
    chosen_by_option = False
    if (
        command == "data"
        and subcommand in ("get", "check")
        and getattr(args, "dataset", None) == "vep"
    ) or (command == "annotate" and subcommand == "vep"):
        from wgsextract_cli.core.config import settings
        from wgsextract_cli.core.vep_engines import vep_engine

        engine = vep_engine(getattr(args, "engine", None) or settings.get("vep_engine"))
        if not engine.supported_here():
            raise WGSExtractError(
                f"{engine.label} is not supported on Windows; use --engine vep-rs "
                '(or set vep_engine = "vep-rs" in config.toml).'
            )
    elif small_caller == "deepvariant":
        _require_windows_deepvariant()
    elif small_caller:
        tool = _WINDOWS_SMALL_CALLERS.get(small_caller)
    elif command == "annotate":
        if subcommand == "gerp" or (
            subcommand == "phylop" and _phylop_needs_bigwig(args)
        ):
            tool = "pyBigWig"
    elif command == "call":
        if subcommand == "cnv":
            tool = "delly"
        if subcommand == "all":
            from wgsextract_cli.api._command_kinds import call_types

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
        if subcommand == "sv":
            tool = getattr(args, "caller", None) or (
                "pbsv/sniffles"
                if getattr(args, "pacbio", False)
                else "sniffles"
                if getattr(args, "ont", False) or getattr(args, "long_read", False)
                else "delly"
            )
    elif command == "qc" and subcommand == "contamination":
        tool = "VerifyBamID2"
    elif command == "health":
        tool = _WINDOWS_HEALTH_TOOLS.get(subcommand or "")
    elif (
        command == "data"
        and subcommand == "get"
        and getattr(args, "dataset", None) in ("phylop", "gerp")
    ):
        # Only the bigWig download needs pyBigWig; `data check` also verifies
        # tabix-indexed PhyloP tables, which work on Windows.
        tool = "pyBigWig"
    elif is_align_cmd and getattr(args, "aligner", None) == "pbmm2":
        tool = "pbmm2"
        chosen_by_option = True
    if tool:
        error_type = UsageError if chosen_by_option else WGSExtractError
        raise error_type(
            f"{tool} is not supported on Windows; use this feature on Linux or macOS."
        )
