"""Parameter declarations for the ``raw`` API and command runners."""

from __future__ import annotations

import os
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from wgsextract_cli.core import messages, online_only, read_scope
from wgsextract_cli.core.dataless_io import OnlineOnlyError
from wgsextract_cli.core.paths import absolute_path, append_suffix
from wgsextract_cli.core.ref_library.assets import ReferenceProbe, ReferenceProbeLimit
from wgsextract_cli.core.utils import UsageError

from .._params import Params, param
from .._shared import input_param, outdir_param, ref_param, threads_param

SHARED_CLI_HELP = messages.CLI_HELP


def _yield_ref_companions(
    ref: Path | None, input_path: Path, *, dfna_header: bool
) -> Iterator[tuple[str, Path]]:
    """Yield the resolved reference FASTA and its ``.fai``/``.gzi`` companions."""
    resolved: Path | None = None
    if ref is not None and not ref.is_dir():
        resolved = ref
    else:
        try:
            if dfna_header:
                from wgsextract_cli.core.raw._io import resolve_ref_for_dfna

                with online_only.local_reads_only():
                    found = (
                        resolve_ref_for_dfna(
                            ref, os.fspath(input_path), probe=ReferenceProbe()
                        )
                        if read_scope.may_follow(input_path)
                        else None
                    )
            else:
                from wgsextract_cli.core.ref_library.resolver import ReferenceLibrary

                in_arg = os.fspath(input_path) if input_path.is_file() else None
                found = ReferenceLibrary(ref, None, input_path=in_arg).fasta
            if found:
                resolved = Path(found)
        except (OSError, OnlineOnlyError, ReferenceProbeLimit):
            resolved = None
    if resolved is not None:
        ref_p = (
            absolute_path(resolved)
            if not dfna_header and ".." in resolved.parts
            else resolved
        )
        yield "ref", ref_p
        yield "ref", append_suffix(ref_p, ".fai")
        yield "ref", append_suffix(ref_p, ".gzi")


@dataclass(frozen=True, kw_only=True)
class ConsensusDfastaParams(Params):
    """Build a coordinate-preserving diploid consensus multi-FASTA
    (``<stem>.dfna.gz`` + ``.fai``/``.gzi``, or ``<stem>.dfna`` with
    ``--no-compress``) from a gVCF or VCF and its matching reference FASTA.

    Encodes heterozygous SNVs with standard IUPAC codes (``RYSWKM``),
    heterozygous deletions with overloaded tertiary codes (``BDHV`` =
    ``-A/-C/-G/-T``), homozygous deletions with ``-``, unread / undetermined
    sites with ``N``, and insertions via lowercase anchor bases paired with
    trailing ``<chrom>_<pos>`` insertion contigs so every reference chromosome
    keeps exact 1:1 coordinate concordance. Alphabetic case changes only when
    an insertion occurs immediately after the base.

    From a BAM/CRAM it first reuses or creates the sample's SNP, InDel and CNV
    gVCF in the output folder (``<stem>_snp.indel.cnv.g.vcf.gz``, as
    ``call all --types snp,indel,cnv --reference-evidence gvcf --merge`` writes
    it), then converts that.
    """

    COMMAND = "consensus dfasta"

    input: Path = input_param(
        "Input gVCF or VCF file (.g.vcf.gz, .vcf.gz, .bcf, or .vcf), or a "
        "BAM/CRAM to call the gVCF from first."
    )
    ref: Path | None = ref_param()
    outdir: Path | None = outdir_param("WGSEv6/ beside --input")
    output: Path | None = param(
        None,
        help="Explicit output path ending in .dfna.gz or .dfna (default: "
        "<outdir>/<stem>.dfna.gz, or .dfna with --no-compress).",
        path="file",
        writes=True,
    )
    compress: bool = param(
        True,
        help="BGZF-compress the output as .dfna.gz and build .fai/.gzi indexes "
        "(default: on; use --no-compress for plain .dfna + .fai).",
        action="boolean_optional",
    )
    threads: int | None = threads_param()
    sample: str | None = param(
        None,
        help="Sample to use from a multi-sample gVCF/VCF.",
        sample_role="input_selector",
    )
    region: str | None = param(
        None,
        help=SHARED_CLI_HELP["arg_region"],
        flags=("-r", "--region"),
    )
    uncalled: str = param(
        "n",
        help="What to write where the input has no passing call: n ('N', "
        "default — unread or undetermined sites are never assumed to match the "
        "reference), ref (fill uncalled sites with the reference base), or "
        "auto (n for a gVCF, ref for a variant-only VCF).",
        choices=("n", "ref", "auto"),
    )
    min_dp: int = param(
        0,
        help="Minimum sample DP (or reference-block MIN_DP); lower depth becomes "
        "unread (default: 0, disabled).",
        minimum=0,
    )
    min_gq: int = param(
        0,
        help="Minimum sample GQ; lower GQ becomes unread (default: 0, disabled).",
        minimum=0,
    )
    include_filtered: bool = param(
        False,
        help="Include records whose FILTER is not PASS or '.'.",
        action="store_true",
    )
    mask: Path | None = param(
        None,
        help="BED file of regions to mark unread ('N').",
        path="file",
    )
    reference_code: str | None = param(
        None,
        help="Reference code to record in the first sequence's [reference=...] "
        "header tag (default: inferred from --ref).",
    )

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.min_dp < 0:
            raise UsageError("--min-dp must be >= 0.")
        if self.min_gq < 0:
            raise UsageError("--min-gq must be >= 0.")

    def implied_paths(self) -> Iterator[tuple[str, Path]]:
        for name, path in (
            ("input", self.input),
            ("ref", self.ref),
            ("outdir", self.outdir),
            ("output", self.output),
            ("mask", self.mask),
        ):
            if path is not None and ".." in path.parts:
                yield name, absolute_path(path)
        yield from _yield_ref_companions(self.ref, self.input, dfna_header=False)


@dataclass(frozen=True, kw_only=True)
class ConsensusToGvcfParams(Params):
    """Convert a diploid consensus multi-FASTA (``.dfna`` or ``.dfna.gz``) back
    into a standard bgzipped and tabix-indexed gVCF (``<stem>.g.vcf.gz`` +
    ``.tbi``) using the matching reference genome FASTA.
    """

    COMMAND = "consensus to-gvcf"

    input: Path = input_param(
        "Input diploid consensus FASTA file (.dfna, .dfna.gz, .fa, or .fa.gz)."
    )
    ref: Path | None = ref_param()
    outdir: Path | None = outdir_param("WGSEv6/ beside --input")
    output: Path | None = param(
        None,
        help="Explicit output gVCF path ending in .g.vcf.gz or .vcf.gz "
        "(default: <outdir>/<stem>.g.vcf.gz).",
        path="file",
        writes=True,
    )
    threads: int | None = threads_param()
    sample: str | None = param(
        None,
        help="Sample name for the VCF genotype column (default: [name=...] "
        "from the .dfna header, else the input file stem).",
        sample_role="output_label",
    )
    region: str | None = param(
        None,
        help=SHARED_CLI_HELP["arg_region"],
        flags=("-r", "--region"),
    )
    haploid_contigs: str | None = param(
        None,
        help="Comma-separated contig names to emit with haploid genotypes "
        "(0/1/.), e.g. 'chrY,chrM'.",
    )
    emit_nocall_blocks: bool = param(
        False,
        help="Emit explicit ./. gVCF blocks for unread ('N') stretches instead "
        "of leaving coverage gaps.",
        action="store_true",
    )
    verify_md5: bool = param(
        True,
        help="Verify each contig's [M5=...] header tag against --ref (default: on).",
        action="boolean_optional",
    )

    def implied_paths(self) -> Iterator[tuple[str, Path]]:
        for name, path in (
            ("input", self.input),
            ("ref", self.ref),
            ("outdir", self.outdir),
            ("output", self.output),
        ):
            if path is not None and ".." in path.parts:
                yield name, absolute_path(path)
        yield from _yield_ref_companions(self.ref, self.input, dfna_header=True)


@dataclass(frozen=True, kw_only=True)
class RawInfoParams(Params):
    """Inspect a diploid consensus FASTA (``.dfna`` / ``.dfna.gz``): header
    provenance, build, index readiness, and (with ``--detailed``) per-contig
    callability, heterozygosity, indels, sex inference, integrity checks, and
    an HTML summary.
    """

    COMMAND = "raw info"

    input: Path = input_param(
        "Input diploid consensus FASTA file (.dfna, .dfna.gz, or .dfna.bgz)."
    )
    detailed: bool = param(
        False,
        help="Scan all contigs for base composition, heterozygosity, indels, "
        "sex inference, integrity checks, and HTML report.",
        action="store_true",
    )
    ref: Path | None = ref_param()
    verify_md5: bool = param(
        False,
        help="Verify each contig's [M5=...] header tag against --ref (implies --detailed).",
        action="store_true",
    )
    html: bool = param(
        True,
        help="Write a standalone HTML report in --detailed mode (default: on).",
        action="boolean_optional",
    )
    outdir: Path | None = outdir_param("WGSEv6/ beside --input")

    def detailed_html_folder(self) -> Path:
        """Default destination for detailed HTML reports (``WGSEv6/`` beside ``--input``)."""
        if self.outdir is not None:
            return absolute_path(self.outdir)
        parent = absolute_path(self.input).parent
        if parent.name.lower() in {"wgsev6", "wgse"}:
            return parent
        return parent / "WGSEv6"

    def implied_paths(self) -> Iterator[tuple[str, Path]]:
        for name, path in (
            ("input", self.input),
            ("ref", self.ref),
            ("outdir", self.outdir),
        ):
            if path is not None and ".." in path.parts:
                yield name, absolute_path(path)
        if (self.detailed or self.verify_md5) and self.html and self.outdir is None:
            yield "outdir", self.detailed_html_folder()
        if self.verify_md5:
            yield from _yield_ref_companions(self.ref, self.input, dfna_header=True)


@dataclass(frozen=True, kw_only=True)
class RawCompareParams(Params):
    """Compare two diploid consensus FASTA files (``.dfna`` / ``.dfna.gz``) or
    compare a ``.dfna`` file against a consumer microarray RAW file.
    """

    COMMAND = "raw compare"

    input: Path = input_param(
        "First file to compare (.dfna/.dfna.gz, or microarray RAW when --input2 is .dfna)."
    )
    input2: Path = param(
        help="Second file to compare (.dfna/.dfna.gz or consumer microarray RAW).",
        path="file",
    )
    region: str | None = param(
        None,
        help=SHARED_CLI_HELP["arg_region"],
        flags=("-r", "--region"),
    )
    ref: Path | None = ref_param()
    max_mismatches: int = param(
        100_000,
        help="Maximum discordant rows to write to the mismatches TSV (default: 100000).",
        minimum=0,
    )
    html: bool = param(
        True,
        help="Write a standalone HTML comparison report (default: on).",
        action="boolean_optional",
    )
    outdir: Path | None = outdir_param("WGSEv6/ beside --input")

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.max_mismatches < 0:
            raise UsageError("--max-mismatches must be >= 0.")

    def output_folder(self) -> Path:
        """Destination folder: outdir, else output_directory([input]) or WGSEv6/ beside input."""
        if self.outdir is not None:
            return Path(self.outdir)
        from wgsextract_cli.core.config import output_directory

        folder = output_directory([str(self.input)])
        if folder:
            return Path(folder)
        return self.input.expanduser().absolute().parent / "WGSEv6"

    def implied_paths(self) -> Iterator[tuple[str, Path]]:
        for name, path in (
            ("input", self.input),
            ("input2", self.input2),
            ("ref", self.ref),
            ("outdir", self.outdir),
        ):
            if path is not None and ".." in path.parts:
                yield name, absolute_path(path)
        if self.outdir is None:
            yield "outdir", self.output_folder()


@dataclass(frozen=True, kw_only=True)
class RawPhaseParams(Params):
    """Phase a child's diploid consensus FASTA (``.dfna`` / ``.dfna.gz``) into
    maternal and paternal haploid FASTAs (``.hfna.gz``) using one or both parent
    ``.dfna`` files via Mendelian transmission.
    """

    COMMAND = "raw phase"

    input: Path = input_param(
        "Child (proband) diploid consensus FASTA (.dfna or .dfna.gz)."
    )
    mother: Path | None = param(
        None,
        help="Maternal diploid consensus FASTA (.dfna or .dfna.gz).",
        path="file",
    )
    father: Path | None = param(
        None,
        help="Paternal diploid consensus FASTA (.dfna or .dfna.gz).",
        path="file",
    )
    region: str | None = param(
        None,
        help=SHARED_CLI_HELP["arg_region"],
        flags=("-r", "--region"),
    )
    unphased: str = param(
        "iupac",
        help="How to write unphaseable heterozygous sites: iupac (keep code, default) or n (mask as N).",
        choices=("iupac", "n"),
    )
    compress: bool = param(
        True,
        help="BGZF-compress outputs as .hfna.gz with .fai/.gzi (default: on).",
        action="boolean_optional",
    )
    html: bool = param(
        True,
        help="Write a standalone HTML phasing summary report (default: on).",
        action="boolean_optional",
    )
    threads: int | None = threads_param()
    outdir: Path | None = outdir_param("WGSEv6/ beside --input")

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.mother is None and self.father is None:
            raise UsageError(
                "raw phase requires at least one parent dFASTA (--mother and/or --father)."
            )

    def output_folder(self) -> Path:
        """Destination folder: outdir, else output_directory([input]) or WGSEv6/ beside input."""
        if self.outdir is not None:
            return Path(self.outdir)
        from wgsextract_cli.core.config import output_directory

        folder = output_directory([str(self.input)])
        if folder:
            return Path(folder)
        return self.input.expanduser().absolute().parent / "WGSEv6"

    def implied_paths(self) -> Iterator[tuple[str, Path]]:
        for name, path in (
            ("input", self.input),
            ("mother", self.mother),
            ("father", self.father),
            ("outdir", self.outdir),
        ):
            if path is not None and ".." in path.parts:
                yield name, absolute_path(path)
        if self.outdir is None:
            yield "outdir", self.output_folder()
