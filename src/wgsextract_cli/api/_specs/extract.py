"""Parameter declarations for the extract API and command runners."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from wgsextract_cli.core import messages
from wgsextract_cli.core.builds import canonical_build
from wgsextract_cli.core.utils import UsageError
from wgsextract_cli.core.y_contigs import Y_SCOPES

from .._params import Params, param
from .._shared import input_param, memory_param, outdir_param, ref_param, threads_param

SHARED_CLI_HELP = messages.CLI_HELP
_GENE_HELP = "Filter by Gene Name (e.g. BRCA1, KCNQ2)"
_GENE_DOC = (
    "A gene name (e.g. BRCA1) to extract, looked up in the reference library's "
    "gene map (hg19/hg38 only); the region wins when both are set."
)


def _y_scope_param() -> Any:
    return param(
        "primary",
        help="Y contigs to read: primary (chrY only) or associated (also the "
        "reference's qualified Y-associated contigs, as WGS Extract v4 did; GRCh38 "
        "chrY_KI270740v1_random). Written as <input>_..._associated.",
        choices=Y_SCOPES,
        metavar="SCOPE",
    )


def _ybrowse_paths(enabled: bool) -> Iterator[tuple[str, Path]]:
    if enabled:
        from wgsextract_cli.core.ref_library.assets import resolve_reference_library

        yield "ybrowse", Path(resolve_reference_library()) / "ybrowse"


@dataclass(frozen=True, kw_only=True)
class HirisPlexParams(Params):
    """Export a CSV for Erasmus MC's third-party HIrisPlex-S calculator.
    WGS Extract makes no prediction and sends nothing. Uploading the CSV
    yourself sends these genotypes to Erasmus MC.
    """

    COMMAND = "extract hirisplex-s"

    input: Path = input_param("Local BAM, CRAM, VCF/BCF, .dfna or microarray file.")
    outdir: Path | None = outdir_param()
    ref: Path | None = ref_param()
    build: str | None = param(
        None,
        help="Input assembly: GRCh37, GRCh38 or T2T CHM13 v2.0 (default: detect).",
        metavar="BUILD",
    )
    sample: str | None = param(
        None,
        help="Select one sample from a multi-sample VCF/BCF.",
        sample_role="input_selector",
    )
    min_dp: int = param(
        10, help="Mark sites with known depth below this as NA (0 disables the cut)."
    )

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.build is not None and canonical_build(self.build, exact=True) not in {
            "hg19",
            "hg38",
            "t2t",
        }:
            raise UsageError("--build must be GRCh37, GRCh38 or T2T CHM13 v2.0.")
        if self.min_dp < 0:
            raise UsageError("--min-dp must be non-negative.")

    def output_folder(self) -> Path:
        if self.outdir is not None:
            return self.outdir.expanduser().absolute()
        from wgsextract_cli.core.config import output_directory

        folder = output_directory([str(self.input)])
        return (
            Path(folder).expanduser().absolute()
            if folder
            else self.input.expanduser().absolute().parent / "WGSEv6"
        )

    def implied_paths(self) -> Iterator[tuple[str, Path]]:
        yield from super().implied_paths()
        if self.outdir is None:
            yield "outdir", self.output_folder()


@dataclass(frozen=True, kw_only=True)
class _ExtractParams(Params):
    input: Path = input_param("BAM or CRAM to extract from.")
    ref: Path | None = ref_param()
    outdir: Path | None = outdir_param()
    threads: int | None = threads_param()
    memory: str | None = memory_param()


@dataclass(frozen=True, kw_only=True)
class ConsensusMtParams(_ExtractParams):
    """The mitochondrial consensus sequence as ``<input>_MT.fasta``: chrM
    reads called haploid with bcftools and applied to the reference's chrM."""

    COMMAND = "consensus mt"


@dataclass(frozen=True, kw_only=True)
class CallMtParams(_ExtractParams):
    """Mitochondrial variants as ``<input>_MT.vcf.gz``, called haploid."""

    COMMAND = "call mt"


@dataclass(frozen=True, kw_only=True)
class CallYParams(_ExtractParams):
    """Y-chromosome variants as ``<input>_Y.vcf.gz``, called haploid.
    ``y_scope="associated"`` also calls the reference's Y-associated contigs,
    writing ``<input>_Y_associated.vcf.gz``. ``ybrowse`` instead calls the
    installed primary-Y SNP targets as ``<input>_Y_ybrowse.vcf.gz``."""

    COMMAND = "call y"

    ybrowse: bool = param(
        False,
        help="Call installed, allele-annotated yBrowse SNP targets (GRCh38, or "
        "GRCh37 after ref ybrowse --grch37; no downloads).",
        action="store_true",
    )
    y_scope: str = _y_scope_param()

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.ybrowse and self.y_scope != "primary":
            raise UsageError("--ybrowse cannot be used with --y-scope associated.")

    def implied_paths(self) -> Iterator[tuple[str, Path]]:
        yield from _ybrowse_paths(self.ybrowse)


@dataclass(frozen=True, kw_only=True)
class ReadsExtractParams(_ExtractParams):
    """Extract reads from an alignment, keeping each preset's BAM filename
    and output role. With a coordinate region, BED or gene, write a sorted
    BAM with each read once. The unmapped preset can also export FASTQ."""

    COMMAND = "reads extract"

    poz: bool = param(
        False,
        help="Restrict Y reads to the bundled CombBED/McDonald/Poznik union "
        "(GRCh37, GRCh38 or T2T).",
        action="store_true",
    )
    y_scope: str = _y_scope_param()

    t2t: bool = param(
        False,
        help="Write the chrY and chrM reads on T2T CHM13 v2.0 (for yFull) as "
        "<input>_Y_MT_T2T.bam, realigning them to the library's T2T CHM13 v2.0 "
        "when the input is on another build",
        action="store_true",
    )

    fastq: bool = param(
        False,
        help="Also write paired, single-end and singleton unmapped FASTQs.",
        action="store_true",
    )

    region: str | None = param(
        None,
        help="mt, y, ymt (Y and mtDNA), unmapped, a coordinate region, a comma-separated list or a BED file.",
        flags=("-r", "--region"),
        doc="Preset: mt, y, ymt (Y and mtDNA), unmapped; or a region (chrY:10000-20000), comma-separated regions, or a BED file.",
        may_name_file=True,
    )
    literal_region: str | None = param(
        None,
        help="Region or BED name, never a preset (use instead of --region).",
        may_name_file=True,
    )
    gene: str | None = param(None, help=_GENE_HELP, doc=_GENE_DOC)

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.region and self.literal_region:
            raise UsageError("Use either --region or --literal-region, not both.")
        if not (self.region or self.literal_region or self.gene):
            raise UsageError("--region, --literal-region or --gene is required.")
        if self.poz and self.region != "y":
            raise UsageError("--poz requires --region y.")
        if self.fastq and self.region != "unmapped":
            raise UsageError("--fastq requires --region unmapped.")
        if self.t2t and self.region != "ymt":
            raise UsageError("--t2t requires --region ymt.")
        if self.y_scope != "primary" and (
            self.region not in ("y", "ymt") or self.poz or self.t2t
        ):
            raise UsageError(
                "--y-scope associated requires --region y or ymt without --poz or --t2t."
            )


REGION_TARGETS = ("mt", "y", "ymt", "autox")


REGION_FORMATS = ("fasta", "bam", "vcf")


@dataclass(frozen=True, kw_only=True)
class ExtractRegionParams(_ExtractParams):
    """One region of the genome in each chosen format: ``target`` is ``mt``
    (chrM), ``y`` (chrY), ``ymt`` (chrY and chrM) or ``autox`` (chromosomes
    1-22 and X); ``formats`` lists one or more of ``fasta``, ``bam`` and ``vcf``
    (comma-separated).

    The BAM is ``<input>_mtDNA.bam``, ``<input>_Y.bam`` (``<input>_Y_poz.bam``
    with ``poz``), ``<input>_Y_MT.bam`` or ``<input>_autosomes_X.bam``; the VCF
    and FASTA are ``<input>_<MT|Y|Y_MT|autosomes_X>.vcf.gz`` and ``.fasta``.
    With ``y_scope="associated"`` the y and ymt targets also cover the
    reference's Y-associated contigs, named ``<input>_Y_associated.*`` and
    ``<input>_Y_MT_associated.*``.
    chrM and chrY are called haploid with bcftools, indels included; autosomes
    and X are SNPs called contig by contig with the sex-aware ploidy of
    ``call small``. The FASTA is the region's reference with those calls applied,
    a heterozygous SNP as its IUPAC code. VCF and FASTA need the matching
    reference. Warns when a Y target's sample appears female, whose chrY reads
    are mismapped."""

    COMMAND = "extract region"

    target: str = param(
        help="Region to extract: mt (chrM), y (chrY), ymt (chrY and chrM) or "
        "autox (autosomes and chrX).",
        choices=REGION_TARGETS,
        required_message="--target is required.",
    )
    formats: str | None = param(
        None,
        help="Comma-separated formats to write: fasta (consensus sequence), bam "
        "(reads) and vcf (variant calls), e.g. bam,vcf.",
        metavar="LIST",
    )
    poz: bool = param(
        False,
        help="With --target y and the bam format: restrict the BAM's Y reads to the "
        "bundled "
        "CombBED/McDonald/Poznik union (GRCh37, GRCh38 or T2T).",
        action="store_true",
    )
    y_scope: str = _y_scope_param()
    ybrowse: bool = param(
        False,
        help="With --target y and the vcf format: call installed, allele-annotated "
        "yBrowse "
        "SNP targets (GRCh38, or GRCh37 after ref ybrowse --grch37; no "
        "downloads) into <input>_Y_ybrowse.vcf.gz "
        "instead.",
        action="store_true",
    )

    def implied_paths(self) -> Iterator[tuple[str, Path]]:
        yield from _ybrowse_paths(self.ybrowse)

    def __post_init__(self) -> None:
        super().__post_init__()
        chosen = self._chosen()
        unknown = sorted(chosen - set(REGION_FORMATS))
        if unknown or not chosen:
            raise UsageError(
                f"--formats takes one or more of {', '.join(REGION_FORMATS)}"
                + (f", not {', '.join(unknown)}." if unknown else ".")
            )
        if self.poz and not (self.target == "y" and self.bam):
            raise UsageError("--poz applies only to --target y with the bam format.")
        if self.y_scope != "primary" and self.target not in ("y", "ymt"):
            raise UsageError("--y-scope applies only to --target y or ymt.")
        if self.poz and self.y_scope != "primary":
            raise UsageError("--poz selects chrY regions; it takes no --y-scope.")
        if self.ybrowse and self.y_scope != "primary":
            raise UsageError("--ybrowse calls chrY targets; it takes no --y-scope.")
        if self.ybrowse and not (self.target == "y" and self.vcf):
            raise UsageError(
                "--ybrowse applies only to --target y with the vcf format."
            )

    def _chosen(self) -> set[str]:
        return {f.strip().lower() for f in (self.formats or "").split(",") if f.strip()}

    @property
    def fasta(self) -> bool:
        return "fasta" in self._chosen()

    @property
    def bam(self) -> bool:
        return "bam" in self._chosen()

    @property
    def vcf(self) -> bool:
        return "vcf" in self._chosen()
