"""Parameter declarations for the ``consensus`` API and command runners."""

from __future__ import annotations

import os
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from wgsextract_cli.api._params import Params, param
from wgsextract_cli.api._shared import (
    input_param,
    outdir_param,
    ref_param,
    threads_param,
)
from wgsextract_cli.api._specs._extract_common import _ExtractParams
from wgsextract_cli.api.vcf_specs.shared import (
    _region_param,
    _vcf_input_param,
    _VcfFileParams,
)
from wgsextract_cli.core import messages, online_only, read_scope
from wgsextract_cli.core.dataless_io import OnlineOnlyError
from wgsextract_cli.core.paths import absolute_path, append_suffix
from wgsextract_cli.core.ref_library.assets import ReferenceProbe, ReferenceProbeLimit
from wgsextract_cli.core.utils import UsageError

SHARED_CLI_HELP = messages.CLI_HELP


def _yield_ref_companions(
    ref: Path | None, input_path: Path, *, cfa_header: bool
) -> Iterator[tuple[str, Path]]:
    """Yield the resolved reference FASTA and its ``.fai``/``.gzi`` companions."""
    resolved: Path | None = None
    if ref is not None and not ref.is_dir():
        resolved = ref
    else:
        try:
            if cfa_header:
                from wgsextract_cli.core.raw._io import resolve_ref_for_cfa

                with online_only.local_reads_only():
                    found = (
                        resolve_ref_for_cfa(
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
            if not cfa_header and ".." in resolved.parts
            else resolved
        )
        yield "ref", ref_p
        yield "ref", append_suffix(ref_p, ".fai")
        yield "ref", append_suffix(ref_p, ".gzi")


@dataclass(frozen=True, kw_only=True)
class ConsensusCfastaParams(Params):
    """Build a coordinate-preserving consensus multi-FASTA
    (``<stem>.cfa.gz`` + ``.fai``/``.gzi``, ``<stem>.cfa`` with
    ``--no-compress``, or ``<stem>.bfa`` with ``--binary``) from a gVCF or VCF
    and its matching reference FASTA.

    Encodes heterozygous SNVs with standard IUPAC codes (``RYSWKM``),
    heterozygous deletions with overloaded tertiary codes (``BDHV`` =
    ``-A/-C/-G/-T``), homozygous deletions with ``-``, unread / undetermined
    sites with ``N``, and insertions via lowercase anchor bases (and ``=`` for
    a lowercase ``-``) paired with trailing ``<chrom>_<pos>`` insertion contigs
    so every reference chromosome keeps exact 1:1 coordinate concordance.
    Alphabetic case changes only when an insertion occurs immediately after the
    base.

    From a BAM/CRAM it first reuses or creates the sample's SNP, InDel and CNV
    gVCF in the output folder (``<stem>_snp.indel.cnv.g.vcf.gz``, as
    ``call all --types snp,indel,cnv --reference-evidence gvcf --merge`` writes
    it), then converts that.
    """

    COMMAND = "consensus cfasta"

    input: Path = input_param("Input gVCF/VCF/BCF or BAM/CRAM alignment.")
    ref: Path | None = ref_param()
    outdir: Path | None = outdir_param("WGSEv6/ beside --input")
    output: Path | None = param(
        None,
        help="Explicit output path ending in .cfa.gz, .cfa, or .bfa (default: "
        "<outdir>/<stem>.cfa.gz, .cfa with --no-compress, or .bfa with --binary).",
        path="file",
        writes=True,
    )
    compress: bool = param(
        True,
        help="BGZF-compress the output as .cfa.gz and build .fai/.gzi indexes "
        "(default: on; use --no-compress for plain .cfa + .fai).",
        action="boolean_optional",
    )
    binary: bool = param(
        False,
        help="Write binary consensus FASTA (.bfa) with 8-bit base encoding and embedded index.",
        action="store_true",
    )
    threads: int | None = threads_param()
    sample: str | None = param(
        None,
        help="Sample from a multi-sample gVCF/VCF.",
        sample_role="input_selector",
    )
    region: str | None = param(
        None,
        help=SHARED_CLI_HELP["arg_region"],
        flags=("-r", "--region"),
    )
    uncalled: str = param(
        "n",
        help="Uncalled sites: n ('N', default), ref (reference base), or auto.",
        choices=("n", "ref", "auto"),
    )
    min_dp: int = param(
        0,
        help="Minimum DP/MIN_DP; lower becomes unread (default: 0).",
        minimum=0,
    )
    min_gq: int = param(
        0,
        help="Minimum GQ; lower becomes unread (default: 0).",
        minimum=0,
    )
    include_filtered: bool = param(
        False,
        help="Include non-PASS records.",
        action="store_true",
    )
    mask: Path | None = param(
        None,
        help="BED file of regions to mark unread ('N').",
        path="file",
    )
    reference_code: str | None = param(
        None,
        help="Header [reference=...] tag override (default: from --ref).",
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
        yield from _yield_ref_companions(self.ref, self.input, cfa_header=False)


HAPLOID_TARGETS = ("mt", "y")


@dataclass(frozen=True, kw_only=True)
class ConsensusHfastaParams(Params):
    """Build a single-contig haploid consensus FASTA (``.hfna.gz`` +
    ``.fai``/``.gzi``) for chrM (``mt``) or chrY (``y``) from a BAM/CRAM,
    gVCF/VCF/BCF, or ``.cfa`` file, preserving indels without IUPAC ambiguity.
    """

    COMMAND = "consensus hfasta"

    input: Path = input_param("Input BAM/CRAM, gVCF/VCF/BCF, or .cfa file.")
    target: str = param(
        help="Haploid target: mt (chrM) or y (chrY).",
        choices=HAPLOID_TARGETS,
        required_message="--target is required.",
    )
    ref: Path | None = ref_param()
    outdir: Path | None = outdir_param("WGSEv6/ beside --input")
    output: Path | None = param(
        None,
        help="Output .hfna.gz or .hfna path.",
        path="file",
        writes=True,
    )
    compress: bool = param(
        True,
        help="BGZF-compress as .hfna.gz with .fai/.gzi (default: on).",
        action="boolean_optional",
    )
    threads: int | None = threads_param()
    sample: str | None = param(
        None,
        help="Sample from a multi-sample VCF.",
        sample_role="input_selector",
    )
    uncalled: str = param(
        "n",
        help="Uncalled sites: n (default), ref, or auto.",
        choices=("n", "ref", "auto"),
    )
    het_policy: str = param(
        "n",
        help="Diploid het calls on haploid target: n (mask, default) or alt.",
        choices=("n", "alt"),
    )
    min_dp: int = param(
        0,
        help="Minimum DP; lower becomes N (default: 0).",
        minimum=0,
    )
    min_gq: int = param(
        0,
        help="Minimum GQ; lower becomes N (default: 0).",
        minimum=0,
    )
    include_filtered: bool = param(
        False,
        help="Include non-PASS records.",
        action="store_true",
    )
    mask: Path | None = param(
        None,
        help="BED regions to mask as N.",
        path="file",
    )
    reference_code: str | None = param(
        None,
        help="Header [reference=...] tag override.",
    )

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.min_dp < 0:
            raise UsageError("--min-dp must be >= 0.")
        if self.min_gq < 0:
            raise UsageError("--min-gq must be >= 0.")

    def implied_paths(self) -> Iterator[tuple[str, Path]]:
        from wgsextract_cli.core.raw.reader import is_cfasta_path

        for name, path in (
            ("input", self.input),
            ("ref", self.ref),
            ("outdir", self.outdir),
            ("output", self.output),
            ("mask", self.mask),
        ):
            if path is not None and ".." in path.parts:
                yield name, absolute_path(path)
        yield from _yield_ref_companions(
            self.ref, self.input, cfa_header=is_cfasta_path(self.input)
        )


@dataclass(frozen=True, kw_only=True)
class ConsensusToGvcfParams(Params):
    """Convert a ``.cfa`` / ``.hfna`` consensus FASTA back into a bgzipped,
    tabix-indexed gVCF (``<stem>.g.vcf.gz`` + ``.tbi``).
    """

    COMMAND = "consensus to-gvcf"

    input: Path = input_param(
        "Input consensus FASTA (.cfa, .bfa, .hfna, or .fa, optionally .gz)."
    )
    ref: Path | None = ref_param()
    outdir: Path | None = outdir_param("WGSEv6/ beside --input")
    output: Path | None = param(
        None,
        help="Explicit .g.vcf.gz or .vcf.gz output path.",
        path="file",
        writes=True,
    )
    threads: int | None = threads_param()
    sample: str | None = param(
        None,
        help="Sample name for the VCF genotype column (default: [name=...] "
        "from the .cfa header, else the input file stem).",
        sample_role="output_label",
    )
    region: str | None = param(
        None,
        help=SHARED_CLI_HELP["arg_region"],
        flags=("-r", "--region"),
    )
    haploid_contigs: str | None = param(
        None,
        help="Comma-separated haploid contigs, e.g. 'chrY,chrM'.",
    )
    emit_nocall_blocks: bool = param(
        False,
        help="Emit ./. gVCF blocks for unread ('N') stretches.",
        action="store_true",
    )
    verify_md5: bool = param(
        True,
        help="Verify [M5=...] tags against --ref (default: on).",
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
        yield from _yield_ref_companions(self.ref, self.input, cfa_header=True)


@dataclass(frozen=True, kw_only=True)
class ConsensusCompareParams(Params):
    """Compare any two files: two consensus FASTAs (``.cfa`` / ``.bfa``) for
    GEDMatch-style shared segment matching (>= 1 cM), one cFASTA against a
    microarray RAW file (projected to the same microarray form), or two
    microarray RAW files.
    """

    COMMAND = "consensus compare"

    input: Path = input_param(
        "First file (.cfa/.cfa.gz/.bfa or consumer microarray RAW)."
    )
    input2: Path = param(
        help="Second file (.cfa/.cfa.gz/.bfa or consumer microarray RAW).",
        path="file",
    )
    region: str | None = param(
        None,
        help=SHARED_CLI_HELP["arg_region"],
        flags=("-r", "--region"),
    )
    ref: Path | None = ref_param()
    min_cm: float = param(
        7.0,
        help="Minimum shared segment length in centiMorgans (default: 7.0).",
        minimum=0.0,
    )
    min_snps: int = param(
        300,
        help="SNP window size threshold: minimum number of consecutive matching SNPs/sites required to call a shared segment (default: 300).",
        minimum=1,
    )
    prevent_hard_breaks: bool = param(
        False,
        help="Prevent splitting a shared segment across large physical gaps (> 500 kb, up to 25 Mb) such as centromeres or N regions.",
        action="boolean_optional",
    )
    sections: str = param(
        "segments,snps",
        help="Comma-separated comparison sections to show: segments, snps (default: segments,snps).",
    )
    max_mismatches: int = param(
        100_000,
        help="Maximum discordant rows in the mismatches TSV (default: 100000).",
        minimum=0,
    )
    html: bool = param(
        True,
        help="Write a standalone HTML report (default: on).",
        action="boolean_optional",
    )
    outdir: Path | None = outdir_param("WGSEv6/ beside --input")

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.max_mismatches < 0:
            raise UsageError("--max-mismatches must be >= 0.")
        if self.min_cm < 0:
            raise UsageError("--min-cm must be >= 0.")
        if self.min_snps < 1:
            raise UsageError("--min-snps must be >= 1.")
        tokens = self._section_tokens()
        if not tokens:
            raise UsageError("--sections must include at least one of: segments, snps.")
        unknown = tokens - {"segments", "snps"}
        if unknown:
            bad = ", ".join(sorted(unknown))
            raise UsageError(
                f"Unknown --sections value(s): {bad}. Choose from: segments, snps."
            )

    def _section_tokens(self) -> frozenset[str]:
        return frozenset(
            tok.strip().lower() for tok in self.sections.split(",") if tok.strip()
        )

    @property
    def show_segments(self) -> bool:
        return "segments" in self._section_tokens()

    @property
    def show_snps(self) -> bool:
        return "snps" in self._section_tokens()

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
class ConsensusPhaseParams(Params):
    """Phase a child's consensus FASTA (``.cfa`` / ``.cfa.gz``) or microarray RAW
    file into maternal and paternal phased outputs using one or both parent files
    via Mendelian transmission.
    """

    COMMAND = "consensus phase"

    input: Path = input_param(
        "Child cFASTA (.cfa/.cfa.gz) or consumer microarray RAW file."
    )
    mother: Path | None = param(
        None,
        help="Maternal cFASTA (.cfa/.cfa.gz) or microarray RAW file.",
        path="file",
    )
    father: Path | None = param(
        None,
        help="Paternal cFASTA (.cfa/.cfa.gz) or microarray RAW file.",
        path="file",
    )
    region: str | None = param(
        None,
        help=SHARED_CLI_HELP["arg_region"],
        flags=("-r", "--region"),
    )
    unphased: str = param(
        "iupac",
        help="Unphaseable heterozygous sites: iupac (keep code, default) or n (mask as N).",
        choices=("iupac", "n"),
    )
    compress: bool = param(
        True,
        help="BGZF-compress as .hfna.gz with .fai/.gzi (default: on).",
        action="boolean_optional",
    )
    html: bool = param(
        True,
        help="Write a standalone HTML summary report (default: on).",
        action="boolean_optional",
    )
    threads: int | None = threads_param()
    outdir: Path | None = outdir_param("WGSEv6/ beside --input")

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.mother is None and self.father is None:
            raise UsageError(
                "consensus phase requires at least one parent cFASTA (--mother and/or --father)."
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


@dataclass(frozen=True, kw_only=True)
class ConsensusMtParams(_ExtractParams):
    """The mitochondrial consensus sequence as ``<input>_MT.fasta``: chrM
    reads called haploid with bcftools and applied to the reference's chrM."""

    COMMAND = "consensus mt"


HAPLOTYPES = ("iupac", "alt", "1", "2")


@dataclass(frozen=True, kw_only=True)
class ConsensusApplyParams(_VcfFileParams):
    """The reference with the VCF's variants applied, as
    ``<stem>_consensus.fa.gz`` (and optionally a liftover chain)."""

    COMMAND = "consensus apply"

    vcf_input: Path | None = _vcf_input_param(SHARED_CLI_HELP["arg_vcf_input"])
    ref: Path | None = ref_param()
    threads: int | None = threads_param()
    region: str | None = _region_param(
        "Only build this region (e.g. chr21 or 21:30000000-31000000); "
        "default: the whole reference."
    )
    sample: str | None = param(
        None,
        help="Sample to use from a multi-sample VCF.",
        sample_role="input_selector",
    )
    haplotype: str = param(
        "iupac",
        help="How genotypes are applied: iupac (default) writes heterozygous "
        "SNVs as IUPAC codes (e.g. R for A/G) and applies homozygous ALTs; alt "
        "applies every ALT; 1 or 2 applies that haplotype of a phased VCF (for "
        "unphased genotypes, the first or second allele, so 1 keeps the "
        "reference at heterozygous sites).",
        choices=HAPLOTYPES,
    )
    uncalled: str = param(
        "auto",
        help="What to write where the VCF has no passing call: n (an N), ref "
        "(the reference base), or auto (default): n for a gVCF, whose reference "
        "blocks say which positions were called, ref for a variant-only VCF.",
        choices=("auto", "n", "ref"),
    )
    include_filtered: bool = param(
        False,
        help="Also apply variants whose FILTER is not PASS.",
        action="store_true",
    )
    mask: Path | None = param(
        None,
        help="BED file of regions to replace with N (e.g. low coverage).",
        path="file",
    )
    chain: bool = param(
        False,
        help="Also write a chain file mapping reference coordinates to the "
        "consensus (indels shift positions).",
        action="store_true",
    )
