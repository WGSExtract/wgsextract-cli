"""Parameter declarations for ``reads align``, ``reads realign`` and ``reads basecall``."""

from __future__ import annotations

from collections.abc import Collection, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from wgsextract_cli.core import messages, native_aligners
from wgsextract_cli.core.alignment.profiles import OUTPUT_PROFILES
from wgsextract_cli.core.alignment.read_group_values import validate_read_group_value
from wgsextract_cli.core.command_messages.align import CLI_HELP
from wgsextract_cli.core.utils import UsageError

from ..._network import DownloadParams
from ..._params import Params, param
from ..._shared import (
    dry_run_param,
    force_steps_param,
    input_param,
    memory_param,
    no_gpu_memory_check_param,
    no_preflight_param,
    optional_input_param,
    outdir_param,
    ref_param,
    restart_param,
    threads_param,
)

NATIVE_ALIGNER_SETTINGS = native_aligners.SETTINGS
SHARED_CLI_HELP = messages.CLI_HELP
PLATFORMS = ("illumina", "dnbseq", "ultima", "pacbio", "hifi", "clr", "ont", "nanopore")
ALIGNERS = ("auto", "bwa", "bwa-mem2", "bwa-mem3", "minimap2", "pbmm2", "bonefish")
PRESETS = ("sr", "map-pb", "map-hifi", "map-ont", "ccs", "subread")
SPECIES = ("human", "dog", "cat")
REALIGN_STEPS = ("extract", "align", "index")


def _native_aligners_param() -> Any:
    return param(
        None,
        help="Use installed native aligners (auto) or upstream tools (off); see native/README.md.",
        doc="auto (default/config) uses installed WGS Extract native aligners; off uses upstream tools.",
        choices=NATIVE_ALIGNER_SETTINGS,
        config_key="native_aligners",
    )


def _dense_suffix_array_param() -> Any:
    return param(
        None,
        help="Use wgse-bwa's dense suffix-array file (`ref index --dense-sa`) in RAM; warns if unused. Default: config dense_suffix_array or off.",
        doc="Opt in to wgse-bwa's dense suffix-array file (``ref index --dense-sa``) in RAM; None uses config or off.",
        action="boolean_optional",
        config_key="dense_suffix_array",
    )


def _prefer_native_gpu_param() -> Any:
    return param(
        None,
        help="Prefer native GPU alignment (Windows CUDA is automatic when it fits).",
        doc="Windows CUDA is automatic within RAM/commit limits; false forces CPU.",
        action="boolean_optional",
        config_key="prefer_native_gpu",
    )


GPU_HELP = (
    "NVIDIA/Parabricks (Linux/Docker: BWA-MEM short reads, minimap2 HiFi; "
    "docs/hardware.md). ONT needs CPU for MM/ML tags."
)


_FORMAT_DOC = "Default: BAM. CRAM is written with the target reference."


def _output_profile_param() -> Any:
    return param(
        None,
        help="Lossless CRAM profile (default keeps --format). See docs/ont.md.",
        choices=OUTPUT_PROFILES,
        config_key="output_profile",
    )


def _fast_param() -> Any:
    return param(
        False,
        help="Use bwa-mem3 --fast (~2x faster, implies --aligner bwa-mem3; warns bwa_mem3_fast as records differ from BWA).",
        action="store_true",
    )


_ENGINE_UI = {
    "aligner": ("aligner", "Aligner", 0, False),
    "platform": ("aligner", "Sequencing platform", 1, False),
    "preset": ("aligner", "Mapping preset", 2, True),
    "fast": ("aligner", "Prefer faster settings", 3, True),
    "gpu": ("aligner", "Use GPU", 4, True),
    "native_aligners": ("aligner", "Native aligners", 5, True),
    "prefer_native_gpu": ("aligner", "Prefer native GPU", 6, True),
    "dense_suffix_array": ("aligner", "Dense suffix array", 7, True),
    "no_gpu_memory_check": ("aligner", "Skip GPU memory check", 8, True),
    "format": ("essentials", "Output format", 20, False),
    "output_profile": ("essentials", "Output profile", 21, True),
    "input_ref": ("essentials", "Source reference", 22, True),
    "long_read": ("aligner", "Long-read alignment", 9, True),
}


@dataclass(frozen=True, kw_only=True)
class ReadsAlignParams(Params):
    """Align FASTQ reads (or a BAM/CRAM of long or Ultima reads) to ``ref`` as ``<reads stem>_aligned.bam`` (or ``.cram``) with its index.
    With ``species`` set to ``dog`` or ``cat``, aligns FASTQ reads against the
    species reference (a FASTA or a reference library whose ``genomes`` folder
    holds the NCBI reference) as ``<reads stem>_<species>.bam`` (or ``.cram``)
    and calls variants to ``<reads stem>_<species>.vcf.gz``.
    ``r1`` is required; the CLI's ``--genome`` may fill it in from a sample
    workspace."""

    COMMAND = "reads align"
    UI_FIELDS = {
        **_ENGINE_UI,
        "r1": ("essentials", "Read 1", -2, False),
        "r2": ("essentials", "Read 2", -1, False),
        "species": ("essentials", "Species", 23, True),
        "input": ("essentials", "Aligned sample for reference detection", 25, True),
    }

    r1: Path | None = param(
        None,
        help=SHARED_CLI_HELP["arg_r1"],
        doc=(
            "Read 1 FASTQ (or FASTA of long reads), or a BAM/CRAM of long reads "
            "(PacBio is detected) or of Ultima reads. Short reads in a BAM/CRAM "
            "go through reads realign."
        ),
        path="file",
    )
    r2: Path | None = param(
        None,
        help=SHARED_CLI_HELP["arg_r2"],
        doc="Read 2 FASTQ, for pairs.",
        path="file",
    )
    species: str = param(
        "human",
        help="Species to align (default: human). dog or cat aligns reads "
        "against the species reference and calls variants to a VCF.",
        choices=SPECIES,
    )
    preset: str | None = param(
        None,
        help="minimap2 preset for non-BWA alignment. Defaults to map-hifi for "
        "PacBio and map-ont for ONT.",
        choices=PRESETS,
    )
    platform: str | None = param(
        None,
        help="Sequencing platform (default: auto-detected, else illumina).",
        choices=PLATFORMS,
    )
    aligner: str = param(
        "auto",
        help="Aligner: auto (bwa-mem2/bwa short, pbmm2/minimap2 long), bwa, bwa-mem2, bwa-mem3, minimap2, pbmm2, or bonefish.",
        choices=ALIGNERS,
    )
    fast: bool = _fast_param()
    native_aligners: str | None = _native_aligners_param()
    prefer_native_gpu: bool | None = _prefer_native_gpu_param()
    dense_suffix_array: bool | None = _dense_suffix_array_param()
    gpu: bool = param(False, help=GPU_HELP, action="store_true")
    no_gpu_memory_check: bool = no_gpu_memory_check_param()
    sample: str | None = param(
        None,
        help="Sample name for the read group (default: the reads' file name).",
        sample_role="output_label",
    )
    long_read: bool = param(
        False,
        help=CLI_HELP["arg_long_read"],
        doc="Treat the reads as long reads (PacBio/ONT) and align them with "
        "pbmm2, minimap2, or an explicitly selected bonefish.",
        action="store_true",
    )
    format: str | None = param(
        None,
        help="Output format (default: BAM)",
        doc=_FORMAT_DOC,
        choices=("BAM", "CRAM"),
    )
    output_profile: str | None = _output_profile_param()
    input: Path | None = optional_input_param(
        "An aligned BAM/CRAM of the same sample whose header picks the "
        "reference from the library when ref is unset."
    )
    ref: Path | None = ref_param()
    input_ref: Path | None = param(
        None,
        help="Reference FASTA a CRAM --r1 was encoded with (default: --ref when "
        "its sequence names, lengths and MD5s match the CRAM).",
        path="file",
    )
    outdir: Path | None = outdir_param("the input's folder, else the reads'")
    threads: int | None = threads_param()
    memory: str | None = memory_param()

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.r1 is None:
            # Optional on the command line, where --genome may find the reads.
            raise UsageError("--r1 is required unless --genome resolves read inputs.")
        if self.species != "human":
            for flag, is_set in (
                ("--preset", self.preset is not None),
                ("--platform", self.platform is not None),
                ("--aligner", self.aligner != "auto"),
                ("--fast", self.fast),
                ("--gpu", self.gpu),
                ("--no-gpu-memory-check", self.no_gpu_memory_check),
                ("--sample", self.sample is not None),
                ("--long-read", self.long_read),
                ("--input", self.input is not None),
                ("--input-ref", self.input_ref is not None),
            ):
                if is_set:
                    raise UsageError(
                        f"{flag} does not apply to --species {self.species}."
                    )
        validate_read_group_value("--sample", self.sample)
        validate_read_group_value("--r1 file name", self.r1.name)

    def ignored_config_defaults(self) -> Collection[str]:
        if self.species != "human":
            return ("input",)
        return ()

    def preflight(self) -> None:
        super().preflight()
        if self.species != "human":
            for name, flag in (
                ("native_aligners", "--native-aligners"),
                ("prefer_native_gpu", "--prefer-native-gpu"),
                ("dense_suffix_array", "--dense-suffix-array"),
                ("output_profile", "--output-profile"),
            ):
                if self.explicitly_set(name):
                    raise UsageError(
                        f"{flag} does not apply to --species {self.species}."
                    )


@dataclass(frozen=True, kw_only=True)
class ReadsRealignParams(Params):
    """Re-align a BAM/CRAM to ``ref`` (possibly a different build) as
    ``<input stem>_aligned.bam`` (or ``.cram``) with its index.

    The reads are extracted to FASTQ first, or streamed into the aligner when
    the machine has the memory; FASTQs from an earlier extraction (beside the
    input or in ``outdir``) or given as ``r1``/``r2`` are reused. Single-end
    ONT and PacBio reads (detected, or ``platform``) stream each read's primary
    record with its MM/ML tags into minimap2 or experimental bonefish. Free disk
    space is checked first. Completed steps (extract, align, index) are
    recorded in ``<output>.steps.json`` and skipped on a rerun whose inputs,
    settings and tools are unchanged."""

    COMMAND = "reads realign"
    UI_FIELDS = {
        **_ENGINE_UI,
        "r1": ("essentials", "Use existing read 1 FASTQ", 23, True),
        "r2": ("essentials", "Use existing read 2 FASTQ", 24, True),
    }

    r1: Path | None = param(
        None,
        help=SHARED_CLI_HELP["arg_r1"],
        doc="Read 1 FASTQ already extracted from the input, to align instead "
        "of extracting it.",
        path="file",
    )
    r2: Path | None = param(
        None, help=SHARED_CLI_HELP["arg_r2"], doc="Read 2 FASTQ, with r1.", path="file"
    )
    aligner: str = param(
        "auto",
        help="Aligner to use (matches 'reads align').",
        doc="Aligner: auto, bwa, bwa-mem2, bwa-mem3, minimap2, pbmm2 or "
        "experimental bonefish, chosen as for reads align.",
        choices=ALIGNERS,
    )
    fast: bool = _fast_param()
    native_aligners: str | None = _native_aligners_param()
    prefer_native_gpu: bool | None = _prefer_native_gpu_param()
    dense_suffix_array: bool | None = _dense_suffix_array_param()
    gpu: bool = param(False, help=GPU_HELP, action="store_true")
    no_gpu_memory_check: bool = no_gpu_memory_check_param()
    platform: str | None = param(
        None,
        help="Sequencing platform (default: detected from read groups or read "
        "names, else illumina).",
        choices=PLATFORMS,
    )
    preset: str | None = param(None, help="minimap2/pbmm2 preset.", choices=PRESETS)
    input_ref: Path | None = param(
        None,
        help="FASTA decoding input CRAM (default: --ref if matching, else library).",
        path="file",
    )
    sample: str | None = param(
        None,
        help="Sample name for read-group metadata.",
        sample_role="output_label",
    )
    long_read: bool = param(
        False, help="Treat input as long-read data (PacBio/ONT).", action="store_true"
    )
    format: str | None = param(
        None,
        help="Output format (default: BAM)",
        doc=_FORMAT_DOC,
        choices=("BAM", "CRAM"),
    )
    output_profile: str | None = _output_profile_param()
    keep_fastq: bool = param(
        False,
        help="Keep extracted FASTQs instead of deleting them.",
        action="store_true",
    )
    force_extract: bool = param(
        False,
        help="Re-extract FASTQs even if a matching pair exists.",
        action="store_true",
    )
    chunk_size: str = param(
        "4G",
        help="ONT/PacBio chunk size (K/M/G/T; 0: one pass; sorted indexed input + minimap2).",
    )
    no_preflight: bool = no_preflight_param()
    restart: bool = restart_param()
    force_steps: tuple[str, ...] | None = force_steps_param(REALIGN_STEPS)
    dry_run: bool = dry_run_param()
    input: Path | str = input_param(
        "The aligned BAM or CRAM to realign. ONT and PacBio reads may also be "
        "an http(s) URL of one (command line and Python only), streamed "
        "without a local copy; its index is downloaded beside the output.",
        required_message="--input <BAM|CRAM> is required for reads realign. Pass it "
        "before the subcommand or via --input.",
        url=True,
    )
    ref: Path | None = ref_param()
    outdir: Path | None = outdir_param()
    threads: int | None = threads_param()
    memory: str | None = memory_param()

    def __post_init__(self) -> None:
        super().__post_init__()
        validate_read_group_value("--sample", self.sample)
        if self.r1 is not None:
            validate_read_group_value("--r1 file name", self.r1.name)
        elif isinstance(self.input, Path):
            validate_read_group_value("--input file name", self.input.name)


DORADO_MODELS = ("fast", "hac", "sup")


@dataclass(frozen=True, kw_only=True)
class ReadsBasecallParams(DownloadParams):
    """Basecall Nanopore POD5 signal with ONT's Dorado into an unaligned BAM,
    ``<input stem>.<model>[.<modifications>].bam``, that keeps the MM/ML
    base-modification tags and feeds ``reads align`` (``r1``) directly. Dorado
    is an optional tool the user installs; ``download`` permits model selection
    and downloads into ``models_dir`` (including chemistry/model identifiers
    sent to Oxford Nanopore). Without it, use a local model directory."""

    COMMAND = "reads basecall"

    input: Path = param(
        doc="A POD5 file, or a folder searched (recursively) for them.",
        flags=("--input", "-i"),
        path="file_or_directory",
        shared=True,
        required_message="--input <POD5 file or folder> is required.",
    )
    model: str = param(
        "hac",
        help="Dorado model: fast, hac or sup (optionally pinned, e.g. "
        "sup@v5.2.0; picked for the run's chemistry), or a model folder "
        "(default: hac)",
        metavar="MODEL",
        may_name_file=True,
    )
    modified_bases: str | None = param(
        None,
        help="Also call base modifications, e.g. 5mCG_5hmCG (CpG methylation) "
        "or 5mC_5hmC; comma-separated for several. Writes MM/ML tags.",
        metavar="CODES",
    )
    device: str = param(
        "auto",
        help="auto (Apple silicon GPU, else an NVIDIA GPU nvidia-smi lists, "
        "else CPU), cpu, metal, cuda:all or cuda:<id>[,<id>...] (default: auto)",
        metavar="DEVICE",
    )
    read_ids: Path | None = param(
        None,
        help="Basecall only the reads named in this file (one read ID per line).",
        path="file",
        metavar="FILE",
    )
    regions_bed: Path | None = param(
        None,
        help="Re-basecall only the reads --alignment places in these regions "
        "(a panel BED), e.g. with --model sup.",
        path="file",
        metavar="BED",
    )
    alignment: Path | None = param(
        None,
        help="Aligned BAM/CRAM of the same run whose reads in --regions-bed "
        "are re-basecalled.",
        path="file",
        metavar="BAM",
    )
    models_dir: Path | None = param(
        None,
        help="Folder Dorado downloads models into and reuses them from "
        "(default: config dorado_models_directory, else the wgsextract cache's "
        "dorado-models)",
        path="directory",
        config_key="dorado_models_directory",
        local_only=True,
    )
    dorado_path: str | None = param(
        None,
        help="Path to the dorado executable (optional if in PATH)",
        config_key="dorado_executable",
        local_only=True,
    )
    ref: Path | None = ref_param()
    outdir: Path | None = outdir_param(
        "the POD5 file's folder, or the POD5 folder's parent"
    )

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.read_ids and (self.regions_bed or self.alignment):
            raise UsageError("Give --read-ids or --regions-bed, not both.")
        if bool(self.regions_bed) != bool(self.alignment):
            raise UsageError("--regions-bed and --alignment go together.")

    def write_folders(self) -> Iterator[Path]:
        yield models_directory(self.models_dir)


def models_directory(value: Path | str | None) -> Path:
    """Where Dorado keeps its models: the given folder, else the cache's."""
    from wgsextract_cli.core.dev_download_cache import wgsextract_cache_root

    if value:
        return Path(value).expanduser()
    return wgsextract_cache_root() / "dorado-models"
