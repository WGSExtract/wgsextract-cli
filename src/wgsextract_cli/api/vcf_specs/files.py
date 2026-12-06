"""VCF files parameter declarations and their field helpers."""

from __future__ import annotations

import math
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from wgsextract_cli.api._params import Params, param
from wgsextract_cli.api._shared import (
    check_confidence,
    confidence_depth_param,
    confidence_gq_param,
    memory_param,
    optional_input_param,
    outdir_param,
    ref_param,
    threads_param,
)
from wgsextract_cli.core.command_messages.vcf import CLI_HELP
from wgsextract_cli.core.messages import CLI_HELP as SHARED_CLI_HELP
from wgsextract_cli.core.panel_presets import PRESETS
from wgsextract_cli.core.paths import append_suffix
from wgsextract_cli.core.table_writer import FORMATS, table_format_type
from wgsextract_cli.core.utils import UsageError

from .shared import (
    _region_param,
    _resource_param,
    _vcf_input_param,
    _VcfFileParams,
)

HAPLOTYPES = ("iupac", "alt", "1", "2")


@dataclass(frozen=True, kw_only=True)
class VcfInfoParams(_VcfFileParams):
    """Inspect a VCF, gVCF, or BCF file: reference build/model, samples, counts, and format."""

    COMMAND = "vcf info"

    vcf_input: Path | None = _vcf_input_param(SHARED_CLI_HELP["arg_vcf_input"])
    ref: Path | None = ref_param()


@dataclass(frozen=True, kw_only=True)
class VcfIndexParams(_VcfFileParams):
    """Index a bgzipped VCF (``.tbi``, or ``.csi`` for contigs over 512 Mb)
    or a BCF (``.csi``) in place, replacing any index it has. A plain or
    gzip (not BGZF) VCF can't be indexed: ``vcf bgzf`` recompresses it."""

    COMMAND = "vcf index"

    vcf_input: Path | None = _vcf_input_param(SHARED_CLI_HELP["arg_vcf_input"])

    def write_folders(self) -> Iterator[Path]:
        # The index goes beside the VCF, whatever outdir says.
        chosen = self.vcf_input or self.input
        if chosen is not None:
            yield chosen.expanduser().parent


@dataclass(frozen=True, kw_only=True)
class VcfUnindexParams(_VcfFileParams):
    """Delete the VCF's index files (``.tbi``, ``.csi``)."""

    COMMAND = "vcf unindex"
    DELETES = True

    vcf_input: Path | None = _vcf_input_param(SHARED_CLI_HELP["arg_vcf_input"])

    def write_folders(self) -> Iterator[Path]:
        # The indexes it deletes are beside the VCF, whatever outdir says.
        chosen = self.vcf_input or self.input
        if chosen is not None:
            yield chosen.expanduser().parent


@dataclass(frozen=True, kw_only=True)
class VcfBgzfParams(_VcfFileParams):
    """BGZF-compress and index a plain or gzip VCF without changing its
    contents or replacing the input. Rejects BGZF and BCF inputs."""

    COMMAND = "vcf bgzf"

    vcf_input: Path | None = _vcf_input_param(SHARED_CLI_HELP["arg_vcf_input"])
    output: Path | None = param(
        None,
        help="Destination (default: input name in --outdir, adding .gz as needed).",
        path="file",
    )
    new_copy: bool = param(
        False,
        help="Write an indexed BGZF copy beside a plain or gzip VCF; never overwrite.",
        action="store_true",
    )

    def implied_paths(self) -> Iterator[tuple[str, Path]]:
        from wgsextract_cli.core.vcf_repair import copy_companions, copy_destination

        if self.new_copy and (source := self.vcf_input or self.input):
            output = copy_destination(source)
            for path in (output, *copy_companions(output)):
                yield "output", path

    def preflight(self) -> None:
        import os

        from wgsextract_cli.core.bgzf import is_bgzf
        from wgsextract_cli.core.paths import file_generation, is_cloud_offline_path
        from wgsextract_cli.core.vcf_repair import (
            COPY_SUFFIXES,
            copy_conflict,
            copy_destination,
            probe_vcf_header,
            vcf_order_problem,
        )

        if not self.new_copy:
            return
        source = self.vcf_input or self.input
        if (
            not source
            or not source.name.lower().endswith(COPY_SUFFIXES)
            or not source.is_file()
        ):
            raise UsageError("Choose an existing plain or gzip VCF for the new copy.")
        final = copy_destination(source)
        if self.output is not None and self.output.absolute() != final.absolute():
            raise UsageError(
                f"The new copy must be written beside the original as {final.name}."
            )
        if not os.access(final.parent, os.W_OK):
            raise UsageError("The file's folder isn't writable.")
        if problem := copy_conflict(final):
            raise UsageError(problem)
        if is_cloud_offline_path(source):
            return
        header = probe_vcf_header(source)
        if header.problem:
            raise UsageError(header.problem)
        if is_bgzf(str(source)):
            raise UsageError("This VCF already uses BGZF compression.")
        if problem := vcf_order_problem(
            source, file_generation(source), compressed=not header.plain
        ):
            raise UsageError(problem)

    def write_folders(self) -> Iterator[Path]:
        if self.new_copy and (source := self.vcf_input or self.input):
            yield source.parent
        elif self.output is not None:
            yield self.output.parent


@dataclass(frozen=True, kw_only=True)
class VcfSortParams(_VcfFileParams):
    """Coordinate-sort a VCF, gVCF, or BCF into a BGZF-compressed VCF and
    index it without modifying the input."""

    COMMAND = "vcf sort"

    vcf_input: Path | None = _vcf_input_param(SHARED_CLI_HELP["arg_vcf_input"])
    output: Path | None = param(
        None,
        help="Destination .vcf.gz (default: <stem>_sorted.vcf.gz in --outdir).",
        path="file",
    )
    new_copy: bool = param(
        False,
        help="Write a sorted, indexed BGZF copy beside the input; never overwrite.",
        action="store_true",
    )
    memory: str | None = memory_param()
    threads: int | None = threads_param()

    def implied_paths(self) -> Iterator[tuple[str, Path]]:
        from wgsextract_cli.core.vcf_repair import copy_companions, sort_destination

        if self.new_copy and (source := self.vcf_input or self.input):
            output = sort_destination(source)
            for path in (output, *copy_companions(output)):
                yield "output", path

    def preflight(self) -> None:
        import os

        from wgsextract_cli.core.paths import is_cloud_offline_path
        from wgsextract_cli.core.vcf_repair import (
            SORT_SUFFIXES,
            probe_vcf_header,
            sort_conflict,
            sort_destination,
            vcf_sort_memory_bytes,
        )

        if self.memory is not None:
            vcf_sort_memory_bytes(self.memory)
        if not self.new_copy:
            return
        source = self.vcf_input or self.input
        if (
            not source
            or not source.name.lower().endswith(SORT_SUFFIXES)
            or not source.is_file()
        ):
            raise UsageError(
                "Choose an existing VCF, gVCF, or BCF for the sorted copy."
            )
        final = sort_destination(source)
        if self.output is not None and self.output.absolute() != final.absolute():
            raise UsageError(
                f"The sorted copy must be written beside the original as {final.name}."
            )
        if not os.access(final.parent, os.W_OK):
            raise UsageError("The file's folder isn't writable.")
        if problem := sort_conflict(final):
            raise UsageError(problem)
        if is_cloud_offline_path(source):
            return
        if not source.name.lower().endswith(".bcf"):
            header = probe_vcf_header(source)
            if header.problem:
                raise UsageError(header.problem)

    def write_folders(self) -> Iterator[Path]:
        if self.new_copy and (source := self.vcf_input or self.input):
            yield source.parent
        elif self.output is not None:
            yield self.output.parent


@dataclass(frozen=True, kw_only=True)
class VcfGvcfToVcfParams(_VcfFileParams):
    """A regular VCF of a gVCF's variant calls, with its index: reference
    blocks and no-calls are dropped, the symbolic ``<NON_REF>``/``<*>``
    alleles trimmed, and ``END`` and the gVCF header lines removed. Written
    as ``<stem>.vcf.gz`` (``sample.g.vcf.gz`` gives ``sample.vcf.gz``), else
    ``<stem>_variants.vcf.gz``. A VCF that isn't a gVCF is refused."""

    COMMAND = "vcf gvcf-to-vcf"

    vcf_input: Path | None = _vcf_input_param(SHARED_CLI_HELP["arg_vcf_input"])
    output: Path | None = param(
        None,
        help="VCF to write, ending in .vcf.gz (default: <outdir>/<stem>.vcf.gz).",
        doc="VCF to write, ending in .vcf.gz (default: ``<outdir>/<stem>.vcf.gz``"
        "); never the input itself.",
        path="file",
    )

    def write_folders(self) -> Iterator[Path]:
        if self.output is not None:
            yield self.output.parent


@dataclass(frozen=True, kw_only=True)
class VcfMergeParams(_VcfFileParams):
    """Join one sample's VCFs (from different callers or variant types, such
    as SNPs from one caller and SVs from another) into one, sorted by
    position, with its index. Every record of every file is kept, so a variant
    two callers found appears twice. Choose the sample in any multi-sample
    inputs. A part whose sample is named differently (Sniffles names it after
    the file) is renamed to the first file's sample, with a warning. Files
    called on different reference builds are refused."""

    COMMAND = "vcf merge"

    vcf_input: Path | None = _vcf_input_param(SHARED_CLI_HELP["arg_vcf_input"])
    sample: str | None = param(
        None, help="Name in multi-sample inputs.", sample_role="input_selector"
    )
    extra_vcf: tuple[Path, ...] | None = param(
        None,
        help="Another VCF of the same sample to merge in (repeat for each).",
        doc="The other VCFs of the same sample to merge with ``vcf_input``; at "
        "least one.",
        metavar="FILE",
        action="append",
        path="file",
    )
    output: Path | None = param(
        None,
        help="VCF to write, ending in .vcf.gz (default: <outdir>/<stem>_merged.vcf.gz).",
        doc="VCF to write, ending in .vcf.gz (default: "
        "``<outdir>/<stem>_merged.vcf.gz``, from the first VCF); never an input.",
        path="file",
    )

    def write_folders(self) -> Iterator[Path]:
        if self.output is not None:
            yield self.output.parent


@dataclass(frozen=True, kw_only=True)
class VcfVariantQcParams(_VcfFileParams):
    """Run DISCVRSeq VariantQC to write an interactive HTML VCF quality report."""

    COMMAND = "vcf variantqc"

    vcf_input: Path | None = _vcf_input_param(SHARED_CLI_HELP["arg_vcf_input"])
    extra_vcf: tuple[Path, ...] | None = param(
        None,
        help="Additional VCF file(s) to analyze together in the same VariantQC report (repeat flag for multiple).",
        metavar="FILE",
        action="append",
        path="file",
    )
    ref: Path | None = ref_param()
    memory: str | None = memory_param()
    pedigree: Path | None = param(
        None,
        help="Optional pedigree file (.ped) for sex- and family-aware VariantQC metrics.",
        metavar="FILE",
        path="file",
    )
    discvrseq_jar: Path | None = param(
        None,
        help="Path to DISCVRseq.jar (default: config discvrseq_jar or jar_directory).",
        metavar="FILE",
        path="file",
        config_key="discvrseq_jar",
    )


@dataclass(frozen=True, kw_only=True)
class VcfGraniteQcParams(_VcfFileParams):
    """Run granite qcVCF (dbmi-bgm/granite) to compute single-sample or family VCF QC metrics."""

    COMMAND = "vcf granite-qc"

    vcf_input: Path | None = _vcf_input_param(SHARED_CLI_HELP["arg_vcf_input"])
    pedigree: Path | None = param(
        None,
        help="Optional granite pedigree JSON file (auto-generated from VCF samples if omitted).",
        metavar="FILE",
        path="file",
    )
    samples: str | None = param(
        None,
        help="Comma-separated sample IDs to include (default: all samples in the VCF header).",
    )
    trio_errors: bool = param(
        False,
        help="Include Mendelian trio error statistics (requires a pedigree with parents).",
        action="store_true",
    )
    granite_path: Path | None = param(
        None,
        help="Path to the granite executable (default: config granite_executable or PATH).",
        metavar="FILE",
        path="file",
        config_key="granite_executable",
    )


@dataclass(frozen=True, kw_only=True)
class VcfAnnotateParams(_VcfFileParams):
    """Copy columns from an annotation VCF or tab file into ``annotated.vcf.gz``."""

    COMMAND = "vcf annotate"

    vcf_input: Path | None = _vcf_input_param(SHARED_CLI_HELP["arg_vcf_input"])
    ref: Path | None = ref_param()
    ann_vcf: Path | None = param(
        None,
        help="Annotation VCF file (auto-resolved from --ref if possible)",
        path="file",
    )
    cols: str | None = param(
        None,
        help="Columns to annotate (e.g. ID,INFO/HG)",
        doc="bcftools annotate -c columns; default: inferred from the "
        "annotation file's header.",
    )


@dataclass(frozen=True, kw_only=True)
class _VcfSliceParams(_VcfFileParams):
    ref: Path | None = ref_param()
    gene: str | None = param(
        None, help="Keep a gene by symbol (repeatable).", action="append"
    )
    genes: tuple[str, ...] = param(
        (), help="Comma-separated gene symbols (repeatable).", action="append"
    )
    gene_file: Path | None = param(
        None,
        help="File of gene symbols (whitespace or comma-separated; # starts a comment).",
        path="file",
        metavar="FILE",
    )
    presets: tuple[str, ...] = param(
        (),
        help="Gene panel preset (repeatable): " + ", ".join(PRESETS),
        flags=("--preset",),
        choices=tuple(PRESETS),
        action="append",
        metavar="NAME",
    )
    bed: Path | None = param(
        None,
        help="BED or BED.gz panel, unioned with the selected gene spans.",
        path="file",
        metavar="FILE",
    )
    pad_kb: float = param(
        0.0,
        help="Padding on each side of a gene span, in kb (default: 0).",
        minimum=0,
    )
    region: str | None = _region_param(
        "Chromosomal region(s); when a panel is given, restrict its union to these regions."
    )

    def __post_init__(self) -> None:
        # Repeated CLI --gene values and the existing scalar API field have
        # the same meaning as a comma-separated list.
        if isinstance(self.gene, tuple):
            object.__setattr__(self, "gene", ",".join(self.gene))
        for name in ("genes", "presets"):
            object.__setattr__(self, name, tuple(getattr(self, name) or ()))
        super().__post_init__()
        if not math.isfinite(self.pad_kb):
            raise UsageError("--pad-kb must be finite.")
        if self.pad_kb and not self.has_gene_panel:
            raise UsageError(
                "--pad-kb requires --gene, --genes, --gene-file or --preset."
            )

    @property
    def has_gene_panel(self) -> bool:
        return self.gene is not None or bool(
            self.genes or self.gene_file or self.presets
        )

    def implied_paths(self) -> Iterator[tuple[str, Path]]:
        if self.has_gene_panel and self.ref is not None and not self.ref.is_dir():
            yield "ref_index", append_suffix(self.ref, ".fai")


@dataclass(frozen=True, kw_only=True)
class VcfFilterParams(_VcfSliceParams):
    """Keep the calls in a region or panel, matching an expression, into
    ``filtered.vcf.gz``."""

    COMMAND = "vcf filter"

    vcf_input: Path | None = _vcf_input_param(SHARED_CLI_HELP["arg_vcf_input"])
    expr: str | None = param(
        None, help="bcftools filter expression (e.g. 'QUAL>30')", expression=True
    )
    exclude_near_gaps: bool = param(
        False,
        help="Exclude variants in or near genomic gaps (requires Count Ns output)",
        action="store_true",
    )


@dataclass(frozen=True, kw_only=True)
class VcfTableParams(_VcfSliceParams):
    """One row per ALT with offline annotations, as ``<stem>_variants.tsv``
    (or ``.parquet``) and SQLite. Reports ClinVar significance provenance and
    split multiallelic records alongside the other annotations."""

    COMMAND = "vcf table"

    vcf_input: Path | None = _vcf_input_param(SHARED_CLI_HELP["arg_vcf_input"])
    sample: str | None = param(
        None,
        help="Sample whose genotypes to use (default: the first).",
        sample_role="input_selector",
    )
    all_alleles: bool = param(
        False,
        help="Also export ALT alleles the sample doesn't carry (0/0 calls, "
        "no-calls, the other ALT of a 0/1 multi-allelic site).",
        action="store_true",
    )
    pharmcat_json: Path | None = param(
        None,
        help="PharmCAT's <stem>.phenotype.json (from 'vcf pharmcat'), to add its "
        "diplotype and phenotype to rows in those genes.",
        metavar="FILE",
        path="file",
    )
    no_sqlite: bool = param(
        False, help="Write only the table file.", action="store_true"
    )
    table_format: str = param(
        "tsv",
        help="Table file format: tsv, or parquet (needs pyarrow) (default: tsv)",
        flags=("--format",),
        choices=FORMATS,
        cli_type=table_format_type(),
    )


@dataclass(frozen=True, kw_only=True)
class VcfCallabilityParams(_VcfFileParams):
    """Which coding exons of a gene list the sample's reference evidence (a
    gVCF) could read, as ``exon_callability.tsv`` (one row per exon) and
    ``exon_callability.json`` (per gene, with the sources and thresholds).
    The input is a gVCF, or a VCF whose caller also wrote one
    (``--reference-evidence gvcf``). A technical result, not a clinical test:
    see docs/exon-callability.md."""

    COMMAND = "vcf callability"

    vcf_input: Path | None = _vcf_input_param(
        "Input gVCF, or a VCF whose caller wrote one (--reference-evidence gvcf)."
    )
    sample: str | None = param(
        None, help="VCF sample name.", sample_role="input_selector"
    )
    gene_list: str | None = param(
        None,
        help="Built-in ACMG list, gene TSV or BED (default: config report_gene_list, else acmg-sf-3.3).",
        metavar="LIST",
        config_key="report_gene_list",
        may_name_file=True,
    )
    genes: tuple[str, ...] = param(
        (), help="Comma-separated gene symbols (repeatable).", action="append"
    )
    gene_file: Path | None = param(
        None,
        help="Gene symbols, separated by whitespace or commas; # starts a comment.",
        path="file",
        metavar="FILE",
    )
    panel: Path | None = param(
        None,
        help="Genes in a wgsextract.panel/1 file (TOML or JSON).",
        path="file",
        metavar="FILE",
    )
    exons: Path | None = param(
        None,
        help="Exon model TSV override (default: bundled exons or GRCh38 MANE).",
        metavar="FILE",
        path="file",
    )
    ref: Path | None = param(
        None,
        help="Reference library folder (default: config reference_library).",
        path="directory",
        shared=True,
    )
    download: bool = param(
        False,
        help="Fetch missing GRCh38 MANE exons from WGSExtract GitHub; sends no sample data.",
        action="store_true",
    )
    flank: int = param(
        2,
        help="Intronic bases assessed on each side of a coding exon, 0-50 "
        "(default 2: the splice-site dinucleotides)",
        minimum=0,
    )
    confidence_depth: tuple[float, float] | None = confidence_depth_param()
    confidence_gq: tuple[float, float] | None = confidence_gq_param()

    def __post_init__(self) -> None:
        object.__setattr__(self, "genes", tuple(self.genes or ()))
        super().__post_init__()
        if not 0 <= self.flank <= 50:
            raise UsageError("--flank must be between 0 and 50.")
        check_confidence(self)

    @property
    def has_gene_selection(self) -> bool:
        return bool(self.genes or self.gene_file or self.panel)

    def preflight(self) -> None:
        if self.has_gene_selection and self.explicitly_set("gene_list"):
            raise UsageError(
                "Use --gene-list or --genes, --gene-file and --panel, not both."
            )

    def write_folders(self) -> Iterator[Path]:
        yield from super().write_folders()
        if self.download and self.exons is None:
            from wgsextract_cli.core.panel_reference import MANE_NAME, panel_asset_path

            yield panel_asset_path(self.ref, MANE_NAME).parent


@dataclass(frozen=True, kw_only=True)
class VcfToFastaParams(_VcfFileParams):
    """The reference with the VCF's variants applied, as
    ``<stem>_consensus.fa.gz`` (and optionally a liftover chain)."""

    COMMAND = "vcf to-fasta"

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


@dataclass(frozen=True, kw_only=True)
class VcfPrepareParams(_VcfFileParams):
    """Repair a VCF that downstream tools reject (plain gzip, unsorted, missing
    or stale index, undeclared contigs or IDs, other contig names than the
    reference) into ``<stem>_prepared.vcf.gz`` with its index; never changes
    the input. With ``ref``, contigs take the reference's names, order and
    lengths and REFs are checked; ``normalize`` also splits multiallelic
    records and left-aligns indels. Each repair is a structured warning."""

    COMMAND = "vcf prepare"

    vcf_input: Path | None = _vcf_input_param(SHARED_CLI_HELP["arg_vcf_input"])
    ref: Path | None = ref_param()
    threads: int | None = threads_param()
    output: Path | None = param(
        None,
        help="Prepared VCF to write, ending in .vcf.gz (default: "
        "<outdir>/<input>_prepared.vcf.gz).",
        doc="Prepared VCF to write, ending in .vcf.gz (default: "
        "<outdir>/<input stem>_prepared.vcf.gz); never the input itself.",
        path="file",
    )
    normalize: bool = param(
        False,
        help="Also split multiallelic records and left-align indels against "
        "--ref (bcftools norm -m -any); originals are kept in INFO.",
        action="store_true",
    )

    def write_folders(self) -> Iterator[Path]:
        if self.output is not None:
            yield self.output.parent


@dataclass(frozen=True, kw_only=True)
class VcfTrioParams(_VcfFileParams):
    """Find inheritance patterns in selected samples from same-assembly VCFs,
    or jointly call a family from BAM/CRAMs."""

    COMMAND = "vcf trio"

    vcf_input: Path | None = _vcf_input_param(SHARED_CLI_HELP["arg_vcf_input"])
    ref: Path | None = ref_param()
    threads: int | None = threads_param()
    mother: Path | None = _resource_param(CLI_HELP["arg_mother"], "mother_vcf_path")
    father: Path | None = _resource_param(CLI_HELP["arg_father"], "father_vcf_path")
    proband: Path | None = param(
        None,
        help="Child's VCF or BAM/CRAM; overrides --vcf-input/--input.",
        path="file",
    )
    proband_sample: str | None = param(
        None, help="Child's sample in a multi-sample VCF."
    )
    mother_sample: str | None = param(
        None, help="Mother's sample in a multi-sample VCF."
    )
    father_sample: str | None = param(
        None, help="Father's sample in a multi-sample VCF."
    )
    mode: str = param(
        "denovo",
        help="Inheritance mode to filter for",
        choices=("denovo", "recessive", "comphet", "all"),
    )
    min_depth: int | None = param(
        None,
        help="BAM/CRAM: minimum read depth per person (default 15).",
    )
    proband_sex: str | None = param(
        None,
        help="BAM/CRAM: child's sex for chrX ploidy (default: inferred).",
        choices=("male", "female"),
    )
    region: str | None = _region_param()


@dataclass(frozen=True, kw_only=True)
class VcfImputeParams(Params):
    """Impute one GRCh38 sample's genotypes from the 1000 Genomes 30x panel
    into ``imputed.vcf.gz``: low-coverage reads (``input``) with GLIMPSE2, or
    a genotype-only VCF such as microarray calls (``vcf_input``) with Beagle 5.

    Every imputed record carries INFO/IMP, the header a
    ``##wgsextract_imputation`` line, and records whose most likely genotype
    has GP below ``min_gp`` (GLIMPSE2: 0.9, Beagle: 0.95) are FILTERed
    ``ImpLowConf``. Site INFO/DR2 is not a single-sample confidence measure:
    ``min_info`` is an explicit opt-in site filter, meaningful only for
    multi-sample cohorts. Install panel chromosomes with ``ref imputation``.

    GLIMPSE2 runs ``threads`` chunks at once, one thread each, largest
    first, as many as fit the memory available (or ``memory`` per chunk);
    the output doesn't depend on how many.
    """

    COMMAND = "vcf impute"
    UI_INPUT_ALTERNATIVES = (("input",), ("vcf_input", "sample"))

    input: Path | None = optional_input_param(
        "Low-coverage BAM or CRAM to impute with GLIMPSE2 (about 0.5-8x)."
    )
    vcf_input: Path | None = param(
        None,
        help="Genotype-only VCF (e.g. chip calls) to impute with Beagle instead.",
        path="file",
    )
    sample: str | None = param(
        None, help="VCF sample name.", sample_role="input_selector"
    )
    ref: Path | None = ref_param()
    outdir: Path | None = outdir_param()
    threads: int | None = threads_param()
    memory: str | None = memory_param()
    chromosomes: str | None = param(
        None,
        help="Chromosomes, e.g. chr20 or chr1-22 (default: every installed one).",
    )
    min_gp: float | None = param(
        None,
        help="Minimum max GP (default: GLIMPSE2 0.9; Beagle 0.95).",
        minimum=0.0,
    )
    min_info: float | None = param(
        None,
        help="Opt-in INFO/DR2 site filter; meaningful only for multi-sample cohorts.",
        minimum=0.0,
    )

    @property
    def gp_threshold(self) -> float:
        """Effective per-genotype threshold, including explicit zero."""
        if self.min_gp is not None:
            return self.min_gp
        return 0.9 if self.input is not None else 0.95

    def __post_init__(self) -> None:
        super().__post_init__()
        if (self.input is None) == (self.vcf_input is None):
            raise UsageError(
                "Give either --input (low-coverage reads) or --vcf-input "
                "(genotype-only VCF) to impute."
            )
        if self.sample is not None and self.vcf_input is None:
            raise UsageError("--sample requires --vcf-input.")

    def write_folders(self) -> Iterator[Path]:
        if self.outdir is None:
            source = self.input or self.vcf_input
            assert source is not None
            yield Path(source).expanduser().absolute().parent

    def implied_paths(self) -> Iterator[tuple[str, Path]]:
        from wgsextract_cli.api._params import with_config_defaults
        from wgsextract_cli.api._ref_library import _library_named
        from wgsextract_cli.core import imputation_panel
        from wgsextract_cli.core.ref_library.assets import (
            resolve_reference_library,
        )

        ref = with_config_defaults(self).ref
        if ref is not None:
            yield "ref", ref.expanduser()
        library = (
            _library_named(ref)
            if ref is not None
            else Path(resolve_reference_library())
        )
        yield "ref", library
        for path in imputation_panel.guarded_paths(str(library), self.chromosomes):
            yield "ref", path
