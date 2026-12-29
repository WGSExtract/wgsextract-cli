"""Parameter declarations for the ancestry API and command runners."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from wgsextract_cli.core.table_writer import FORMATS, table_format_type
from wgsextract_cli.core.utils import UsageError

from .._network import DownloadParams
from .._params import Params, param
from .._shared import input_param, outdir_param, ref_param, threads_param

if TYPE_CHECKING:
    from .qc import QcSegmentsParams

_ROH_BUILDS = ("hg19", "hg38", "t2t")


@dataclass(frozen=True, kw_only=True)
class AncestryRelateParams(Params):
    """Sex, relatedness and continental ancestry with somalier.

    Requires optional somalier (Linux/macOS) and sites from
    ``data get somalier`` or ``--sites``. See docs/relate.md for
    sketch reuse, output tables and sample-swap checks."""

    COMMAND = "ancestry relate"

    inputs: tuple[Path, ...] = param(
        help="BAMs, CRAMs, VCFs or saved .somalier sketches.",
        metavar="FILE",
        path="file",
        positional=True,
        required_message="ancestry relate needs at least one input file.",
    )
    require_pair: bool = param(
        False,
        help="Require two or more samples; a joint VCF can supply both.",
        action="store_true",
    )
    ref: Path | None = ref_param()
    outdir: Path | None = outdir_param("the first input's folder")
    threads: int | None = threads_param()
    sites: Path | None = param(
        None,
        help="Sites VCF to genotype (default: from 'data get somalier').",
        path="file",
    )
    ped: Path | None = param(
        None,
        help="PED/FAM file to check expected kinship and sex.",
        path="file",
    )
    pedigree_records: tuple[str, ...] = param(
        (),
        flags=("--pedigree-record",),
        action="append",
        metavar="INPUT,FATHER,MOTHER,SEX",
        help="Repeatable alternative to --ped. Use 1-based FILE positions "
        "(one sample per file), 0 for unknown parents or sex, 1 for male "
        "and 2 for female.",
    )
    ancestry: bool | None = param(
        None,
        help="Predict superpopulation (auto with installed 1000 Genomes sketches).",
        action="boolean_optional",
    )
    segments: bool = param(
        False,
        help="Also find each pair's shared segments, as qc segments does (VCF inputs only).",
        action="store_true",
    )
    segment_sites: Path | None = param(
        None,
        help="Local SNP sites VCF to compare segments at; required with --segments.",
        path="file",
    )
    segment_min_cm: float | None = param(
        None,
        help="Minimum estimated segment length in cM (default: at least 6 Mb instead).",
        minimum=0.000001,
    )
    segment_block_size: int | None = param(
        None,
        help="Segment block width in bases (100000); a sparse panel needs wider blocks.",
        minimum=1,
    )
    table_format: str = param(
        "tsv",
        help="Table format; Parquet needs pyarrow.",
        flags=("--format",),
        choices=FORMATS,
        cli_type=table_format_type(),
    )

    def segment_thresholds(self) -> QcSegmentsParams | None:
        """The ``qc segments`` settings each pair is compared with, if asked for."""
        from .qc import QcSegmentsParams

        if not self.segments:
            return None
        return QcSegmentsParams(
            input=self.inputs[0],
            input2=self.inputs[-1],
            sites=self.segment_sites,
            min_cm=self.segment_min_cm,
            block_size=self.segment_block_size,
        )

    def __post_init__(self) -> None:
        super().__post_init__()
        if not self.inputs:
            raise UsageError("ancestry relate needs at least one input file.")

    def default_outdir(self) -> Path:
        """The first input's folder; for a sketch in an earlier run's
        ``somalier/`` folder, that run's folder."""
        first = self.inputs[0].expanduser().absolute()
        folder = first.parent
        if first.suffix == ".somalier" and folder.name == "somalier":
            return folder.parent
        return folder

    def preflight(self) -> None:
        from wgsextract_cli.core.pedigree import parse_records

        if self.ped and self.pedigree_records:
            raise UsageError("Choose either --ped or --pedigree-record, not both.")
        parse_records(self.pedigree_records, len(self.inputs))
        if self.segments and self.segment_sites is None:
            raise UsageError(
                "--segments needs --segment-sites: a local SNP panel VCF to compare at."
            )
        if not self.segments and any(
            value is not None
            for value in (
                self.segment_sites,
                self.segment_min_cm,
                self.segment_block_size,
            )
        ):
            raise UsageError("--segment-* options need --segments.")

    def write_folders(self) -> Iterator[Path]:
        outdir = self.outdir.expanduser() if self.outdir else self.default_outdir()
        yield from (outdir, outdir / "somalier")
        # An unindexed reference FASTA is indexed beside itself.
        ref = self.ref.expanduser() if self.ref else None
        if ref is not None and not ref.is_dir():
            yield ref.absolute().parent


@dataclass(frozen=True, kw_only=True)
class AncestryAdmixtureParams(DownloadParams):
    """Ancestral Roots (Admixture) mixture shares of 7 continental and 12
    sub-continental HGDP+1KG reference components (not an ethnicity), with 95%
    intervals, from a BAM/CRAM, VCF, consensus FASTA or microarray file. Writes
    ``<stem>.ancestry.tsv`` and the ``ancestry`` fact, and with ``--paint``
    ``<stem>.ancestry.painting.tsv``; see docs/ancestry.md."""

    COMMAND = "ancestry admixture"

    input: Path = input_param(
        "Indexed BAM or CRAM, VCF, consensus FASTA (.cfa.gz) or microarray "
        "raw-data file.",
        "--input (a BAM, CRAM, VCF, consensus FASTA or microarray file) is required.",
    )
    ref: Path | None = ref_param()
    outdir: Path | None = outdir_param()
    threads: int | None = threads_param()
    sample: str | None = param(
        None,
        help="The sample of a multi-sample VCF",
        metavar="NAME",
        sample_role="input_selector",
    )
    build: str | None = param(
        None,
        help="The input's build, when its header doesn't tell",
        choices=("hg19", "hg38", "t2t"),
    )
    bootstrap: int = param(
        100,
        help="Bootstrap replicates for the 95%% intervals; 0 skips them",
        metavar="N",
    )
    paint: str | None = param(
        None,
        help="Also paint each chromosome with local ancestry, by the seven "
        "continental genetic regions ('continental') or the 12 sub-continental "
        "components ('subcontinental', whole-genome density only). A BAM/CRAM "
        "or gVCF is read through its consensus FASTA, made first when missing; "
        "a BAM/CRAM too shallow for diploid calls is read directly",
        choices=("continental", "subcontinental"),
    )

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.bootstrap < 0:
            raise UsageError("--bootstrap must be 0 or more.")

    def write_folders(self) -> Iterator[Path]:
        # The first run downloads the reference into the library.
        from wgsextract_cli.core import ancestry_reference
        from wgsextract_cli.core.paths import expand_path

        from .._params import with_config_defaults

        ref = with_config_defaults(self).ref
        library = ancestry_reference.library_for(expand_path(ref) if ref else None)
        yield ancestry_reference.folder(library)


@dataclass(frozen=True, kw_only=True)
class AncestryRohParams(Params):
    """Runs of homozygosity (ROH) in a VCF sample with ``bcftools roh``, using
    your local population allele frequencies (``af_file``, e.g. gnomAD or 1000
    Genomes) on the sample's build. Writes ``<stem>.roh.tsv`` (segments),
    ``<stem>.roh.json`` (``wgsextract.roh/1``: segments, marker evidence,
    scope, F_ROH and provenance) and ``<stem>.roh.markers.tsv.gz``. A long run
    overlapping an imprinted region (e.g. 15q11-q13) gets an educational
    "investigate possible isodisomy" flag; ROH can't show which parent a
    chromosome came from, and it isn't a diagnosis. See docs/roh.md."""

    COMMAND = "ancestry roh"

    input: Path = input_param(
        "VCF/BCF of the sample's genotypes (GRCh37, GRCh38 or T2T).",
        "--input (a VCF or BCF file) is required.",
    )
    af_file: Path = param(
        help="Local population allele frequencies on the sample's build: a "
        "gnomAD/1000 Genomes sites VCF/BCF or a bcftools roh table",
        path="file",
        metavar="FILE",
        required_message="ancestry roh needs --af-file: local population allele "
        "frequencies (a gnomAD or 1000 Genomes sites VCF, or a CHROM POS "
        "REF,ALT AF table) on the sample's build. See docs/roh.md.",
    )
    af_tag: str = param(
        "AF",
        help="INFO field of --af-file holding the frequency, e.g. AF_nfe (default: AF)",
        metavar="TAG",
    )
    af_build: str | None = param(
        None,
        help="Build of --af-file, when its header doesn't give contig lengths",
        choices=_ROH_BUILDS,
    )
    af_release: str | None = param(
        None,
        help="Release of --af-file to record, e.g. 'gnomAD v4.1 genomes'",
        metavar="TEXT",
    )
    outdir: Path | None = outdir_param()
    sample: str | None = param(
        None,
        help="The sample of a multi-sample VCF",
        metavar="NAME",
        sample_role="input_selector",
    )
    build: str | None = param(
        None,
        help="The input's build, when its header doesn't tell",
        choices=_ROH_BUILDS,
    )
    regions: str | None = param(
        None,
        help="Assessed scope: comma-separated autosomes or ranges, e.g. chr20 or "
        "chr15:20000000-30000000 (default: every autosome in the header)",
        metavar="REGIONS",
    )
    imprinted_regions: Path | None = param(
        None,
        help="Your own BED of imprinted regions, with a 'track db=hg38' line "
        "(default: the bundled list for the sample's build)",
        path="file",
        metavar="BED",
    )
    min_gq: int = param(
        20,
        help="Leave out genotypes with GQ below this; a VCF without GQ needs 0 "
        "(default: 20)",
        minimum=0,
        metavar="GQ",
    )
    flag_terminal_mb: float = param(
        5.0,
        help="Flag a run reaching a chromosome end from this length (default: 5)",
        minimum=0,
        metavar="MB",
    )
    flag_interstitial_mb: float = param(
        10.0,
        help="Flag any other run from this length (default: 10)",
        minimum=0,
        metavar="MB",
    )

    def _af_cache(self) -> Path | None:
        from wgsextract_cli.core.roh_af import cache_root

        return cache_root()

    def implied_paths(self) -> Iterator[tuple[str, Path]]:
        # The AF table prepared from af_file is kept in the reference library.
        if (cache := self._af_cache()) is not None:
            yield "af_file", cache

    def write_folders(self) -> Iterator[Path]:
        if (cache := self._af_cache()) is not None:
            yield cache
