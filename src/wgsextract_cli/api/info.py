"""``info``: what a BAM/CRAM is (build, sequencer, sex, depth) and its coverage;
``info gene``: one gene's transcripts, variants and coverage;
``info chip``: which microarray chip a raw-data file came from."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from wgsextract_cli.core.command_messages.info import CLI_HELP
from wgsextract_cli.core.messages import CLI_HELP as SHARED_CLI_HELP
from wgsextract_cli.core.results import CommandResult

from ._params import Params, param
from ._runtime import CancelToken, ProgressCallback, execute
from ._shared import (
    input_param,
    optional_input_param,
    outdir_param,
    ref_param,
    table_format_param,
)

_ALIGNMENT = "BAM or CRAM to describe."
_TABLES = (
    "Also save the per-chromosome table and the QC stats as "
    "<input>_chromosomes and <input>_qc .tsv or .parquet (needs pyarrow); "
    "implies --detailed"
)


@dataclass(frozen=True, kw_only=True)
class InfoParams(Params):
    """Identify the reference build, file integrity and sequencing metrics of a
    BAM/CRAM. Metrics are cached in the output folder's ``manifests/`` as
    ``<input>.wgse_info.json``."""

    COMMAND = "info"
    # Without detailed or table_format, outdir only places the metrics cache,
    # which is written atomically.
    ATOMIC_WRITES = frozenset({"cache", "outdir"})

    input: Path = input_param(_ALIGNMENT, "--input required.")
    ref: Path | None = ref_param()
    outdir: Path | None = outdir_param()
    # Detailed metrics save the samtools coverage table.
    detailed: bool = param(
        False, help=CLI_HELP["arg_detailed"], action="store_true", writes=True
    )
    table_format: str | None = table_format_param(_TABLES)
    cache: bool = param(
        True,
        help="Save the metrics as manifests/<input>.wgse_info.json for later runs (default: on)",
        doc="Save the metrics as ``manifests/<input>.wgse_info.json`` for later runs; an "
        "existing cache is read either way.",
        action="boolean_optional",
        safe_value=False,
    )


@dataclass(frozen=True, kw_only=True)
class CalculateCoverageParams(Params):
    """Exact per-chromosome breadth and depth of coverage (``samtools coverage``).
    ``status`` reads nothing: its ``details`` say whether the whole-file
    reports ``with_bins`` writes are ``current`` (both newer than the input)."""

    COMMAND = "info calculate-coverage"

    input: Path | None = optional_input_param(_ALIGNMENT + " Required unless status.")
    ref: Path | None = ref_param()
    outdir: Path | None = outdir_param()
    region: str | None = param(
        None,
        help=SHARED_CLI_HELP["arg_region"]
        + "; with --by, declare the assessed scope (all targets must fit inside it); "
        "otherwise the whole alignment header is the assessed scope",
        flags=("-r", "--region"),
    )
    bins: bool = param(
        False,
        help="Report exact per-contig depth 0, 1-3, 4-7 and 8+ breadth of the "
        "non-N bases in one streaming pass.",
        action="store_true",
    )
    with_bins: bool = param(
        False,
        help="Also measure the --bins depth breadth and show its table in place "
        "of the coverage table, which info --detailed then shows; up-to-date "
        "whole-file reports are shown again instead of rescanned.",
        action="store_true",
    )
    by: Path | None = param(
        None,
        help="Report depth per target of this BED (e.g. from 'panel bed'): mean, "
        "median and the fraction at >=10x, 20x, 30x and --min-depth, plus the "
        "on- versus off-target enrichment",
        flags=("--by",),
        path="file",
        metavar="BED",
    )
    min_depth: int = param(
        30,
        help="With --by, list targets whose mean depth is below this (default: 30)",
        flags=("--min-depth",),
        metavar="N",
        minimum=0,
    )
    table_format: str | None = table_format_param(
        f"{_TABLES}. With --bins or --by, that table's format instead",
        doc=f"{_TABLES}; None saves none. With bins or by, that table's "
        "format instead (None: tsv).",
    )
    status: bool = param(
        False,
        help="Only report whether the --with-bins reports in --outdir are "
        "newer than the input (current), so a run would show them again",
        action="store_true",
        doc="Only report whether the with_bins reports in outdir are newer "
        "than the input; details ``current``, ``coverage``, ``coverage_bins``.",
    )

    def __post_init__(self) -> None:
        super().__post_init__()
        from wgsextract_cli.core.utils import UsageError

        if self.input is None and not self.status:
            raise UsageError("--input required.")
        if self.status and (self.region or self.bins or self.by is not None):
            raise UsageError(
                "--status can't be combined with --region, --bins or --by."
            )
        if self.by is not None and self.bins:
            raise UsageError("--by can't be combined with --bins.")
        if self.with_bins and (self.bins or self.by is not None):
            raise UsageError("--with-bins can't be combined with --bins or --by.")


@dataclass(frozen=True, kw_only=True)
class CoverageSampleParams(Params):
    """Estimated per-chromosome breadth of coverage from ~1,000 sampled windows."""

    COMMAND = "info coverage-sample"

    input: Path = input_param(_ALIGNMENT, "--input required.")
    ref: Path | None = ref_param()
    outdir: Path | None = outdir_param()
    region: str | None = param(
        None, help=SHARED_CLI_HELP["arg_region"], flags=("-r", "--region")
    )
    table_format: str | None = table_format_param(_TABLES)


GENE_EXPORTS = ("all", "rare-damaging", "clinvar-plp", "acmg-plp")


@dataclass(frozen=True, kw_only=True)
class InfoGeneParams(Params):
    """One gene from local data: its span and transcripts, the sample's
    variants in it with their annotations, and read depth over its exons.
    ``details`` holds the ``wgsextract.gene/1`` document; nothing is fetched.
    """

    COMMAND = "info gene"

    gene: str = param(
        help="Gene symbol or alias (RefSeq, e.g. BRCA1), from the bundled "
        "NCBI RefSeq annotations.",
        flags=("--gene",),
        metavar="SYMBOL",
        required_message="--gene is required.",
    )
    input: Path | None = optional_input_param(
        "BAM or CRAM whose read depth over the gene's exons to report."
    )
    vcf_input: Path | None = param(
        None,
        help="The sample's VCF (annotated with vep run, vcf clinvar, vcf gnomad "
        "and vcf acmg for those columns) whose variants in the gene to list.",
        flags=("--vcf-input",),
        path="file",
    )
    ref: Path | None = ref_param(local_only=True)
    outdir: Path | None = outdir_param()
    build: str | None = param(
        None,
        help="Build of the gene annotations when no input gives one (default: hg38).",
        choices=("hg38", "hg19", "t2t"),
    )
    sample: str | None = param(
        None, help="VCF sample whose genotypes to use (default: the first)."
    )
    min_depth: float | None = param(
        None,
        help="Depth an exon base needs to count as callable (default: config "
        "confidence_min_depth).",
        flags=("--min-depth",),
        metavar="N",
        minimum=0,
    )
    export: str | None = param(
        None,
        help="Also write the gene's variant rows, all or one page filter's, "
        "as <vcf stem>_<gene>_<filter>_variants.tsv.",
        choices=GENE_EXPORTS,
        writes=True,
    )

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.export and self.vcf_input is None:
            from wgsextract_cli.core.utils import UsageError

            raise UsageError("--export needs --vcf-input.")


@dataclass(frozen=True, kw_only=True)
class ChipParams(Params):
    """Identify the vendor, chip and revision of a consumer microarray
    raw-data file, compute a detailed per-chromosome/allele/reference summary
    with ``--detailed`` (saved as ``<stem>_raw_info.html`` unless html is off),
    or list the catalogued revisions (saved as ``known_chips.html`` unless html
    is off)."""

    COMMAND = "info chip"
    # html, detailed, and outdir place HTML/card reports, written atomically.
    ATOMIC_WRITES = frozenset({"detailed", "html", "outdir"})

    input: Path | None = optional_input_param(
        "Microarray raw-data file; required unless list_revisions."
    )
    ref: Path | None = ref_param()
    outdir: Path | None = outdir_param(
        "WGSEv6/ beside input (for --detailed) or config.toml's folder (for --list)"
    )
    detailed: bool = param(
        False,
        help="Compute a detailed RAW file summary (per-chromosome calls, zygosity, "
        "reference/half-variant/variant rates, ploidy, and allele table) and write "
        "an HTML report alongside the result card.",
        action="store_true",
        writes=True,
    )
    list_revisions: bool = param(
        False,
        help="List the catalogued chip revisions and their matching templates.",
        flags=("--list",),
        dest="list",
        action="store_true",
    )
    html: bool = param(
        True,
        help="Save the HTML report (known_chips.html for --list, "
        "<stem>_raw_info.html for --detailed) in the output folder (default: on)",
        doc="Save the HTML report (``known_chips.html`` for list_revisions or "
        "``<stem>_raw_info.html`` for detailed) in the output folder.",
        action="boolean_optional",
        safe_value=False,
    )

    def __post_init__(self) -> None:
        super().__post_init__()
        from wgsextract_cli.core.utils import UsageError

        if self.input is None and not self.list_revisions:
            raise UsageError("--input required (a microarray raw-data file).")
        if self.detailed and self.list_revisions:
            raise UsageError("--detailed can't be combined with --list.")

    def list_page_folder(self) -> Path | None:
        """Where --list saves known_chips.html: outdir, else config.toml's
        folder (no sample to put WGSEv6/ beside); None when it saves none."""
        if not (self.list_revisions and self.html):
            return None
        if self.outdir is not None:
            return Path(self.outdir)
        from wgsextract_cli.core.config import get_config_path

        return get_config_path().parent

    def detailed_page_folder(self) -> Path | None:
        """Where --detailed saves <stem>_raw_info.html: outdir, else
        output_directory([input]) (config.toml's output_directory or WGSEv6/
        beside the input file); None when --detailed is off or --no-html."""
        if not (self.detailed and self.html) or self.input is None:
            return None
        if self.outdir is not None:
            return Path(self.outdir)
        from wgsextract_cli.core.config import output_directory

        folder = output_directory([str(self.input)])
        if folder:
            return Path(folder)
        return self.input.expanduser().absolute().parent / "WGSEv6"

    def implied_paths(self) -> Iterator[tuple[str, Path]]:
        # The fallback folder is a write destination too: a server checks it.
        yield from super().implied_paths()
        if self.outdir is None:
            folder = self.list_page_folder() or self.detailed_page_folder()
            if folder is not None:
                yield "outdir", folder


def info(
    params: InfoParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Describe a BAM/CRAM.

    ``details`` holds the metrics (``ref_model_str``, ``gender``,
    ``sequencer``, ``avg_read_len``, ``metrics``, ...); ``metrics`` holds the
    headline numbers.
    """
    from wgsextract_cli.commands.info.runner import run_info

    return execute(params, run_info, progress=progress, cancel=cancel, check=check)


def gene(
    params: InfoGeneParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Summarise one gene from local data.

    ``details`` is the ``wgsextract.gene/1`` document: ``gene`` (span),
    ``transcripts``, ``variants`` (rows with the page ``filters`` they pass),
    ``coverage`` (gene, bins and exons against ``threshold``) and
    ``notices`` naming the command that provides what is missing.
    """
    from wgsextract_cli.commands.info.gene import run_gene

    return execute(params, run_gene, progress=progress, cancel=cancel, check=check)


def calculate_coverage(
    params: CalculateCoverageParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Exact coverage; outputs the coverage table (or the depth-bins TSV)."""
    from wgsextract_cli.commands.info.runner import run_info

    return execute(params, run_info, progress=progress, cancel=cancel, check=check)


def coverage_sample(
    params: CoverageSampleParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Sampled coverage estimate; outputs the coverage table."""
    from wgsextract_cli.commands.info.runner import run_info

    return execute(params, run_info, progress=progress, cancel=cancel, check=check)


def chip(
    params: ChipParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Identify a raw-data file's chip or (with ``detailed=True``) compute its
    full per-chromosome, reference-comparison, ploidy, and allele summary.
    ``details`` holds the candidates (and summary tables in detailed mode) and
    ``metrics`` the headline counts and rates."""
    from wgsextract_cli.commands.info.chip import run_chip

    return execute(params, run_chip, progress=progress, cancel=cancel, check=check)
