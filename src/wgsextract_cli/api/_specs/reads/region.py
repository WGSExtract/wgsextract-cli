"""Parameter declaration for ``reads region``."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from wgsextract_cli.api._params import param
from wgsextract_cli.api._specs._extract_common import (
    _ExtractParams,
    _y_scope_param,
    _ybrowse_paths,
)
from wgsextract_cli.core.utils import UsageError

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

    COMMAND = "reads region"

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
        "SNP targets (GRCh38, or GRCh37 after data get ybrowse --grch37; no "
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
