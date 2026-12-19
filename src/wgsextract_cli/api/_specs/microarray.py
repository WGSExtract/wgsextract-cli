"""Parameter declarations for the microarray API and command runners."""

from __future__ import annotations

import argparse
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

from wgsextract_cli.core import messages
from wgsextract_cli.core.command_messages.microarray import CLI_HELP
from wgsextract_cli.core.microarray.quirks import MODES
from wgsextract_cli.core.utils import UsageError

from .._params import Params, param
from .._shared import (
    depth_param,
    input_param,
    optional_input_param,
    outdir_param,
    ref_param,
    table_format_param,
    threads_param,
)

SHARED_CLI_HELP = messages.CLI_HELP


def _check_formats(formats: str) -> None:
    """Refuse unknown names: each becomes part of template and output paths."""
    from wgsextract_cli.core.microarray.aadr import aadr_panel
    from wgsextract_cli.core.microarray.formats import resolve_format_key

    for item in formats.split(","):
        if aadr_panel(item) is None:
            resolve_format_key(item)


def _formats_type(text: str) -> str:
    """--formats, checked while parsing, before the input is opened."""
    try:
        _check_formats(text)
    except UsageError as e:
        raise argparse.ArgumentTypeError(str(e)) from None
    return text


@dataclass(frozen=True, kw_only=True)
class MicroarrayMakeParams(Params):
    """Generate a CombinedKit file and the selected vendor or AADR
    formats from a BAM, CRAM, VCF/gVCF, or diploid consensus FASTA (.dfna).

    Fields left at ``None`` fall back to config.toml (``microarray_*``
    settings) and then to the documented default. liftOver chains come from
    the reference bootstrap; nothing is downloaded.
    """

    COMMAND = "microarray make"

    input: Path = input_param("BAM, CRAM, VCF/gVCF, or dFASTA (.dfna) to genotype.")
    ref: Path | None = ref_param()
    outdir: Path | None = outdir_param()
    threads: int | None = threads_param()
    formats: str = param(
        "all",
        help=CLI_HELP["micro_formats_help"],
        cli_type=_formats_type,
        doc="Comma-separated formats to generate, e.g. "
        '"23andme_v5,ancestry_v2" (default: "all", CombinedKit only); see '
        "`wgsextract microarray make --help` for the list.",
    )
    table_format: str | None = table_format_param(
        "Also save the genotypes as <input>_genotypes.tsv or .parquet (needs "
        "pyarrow): rsID, chrom, pos (in the input's build) and genotype",
        hint="--format is the genotype table's format; pick vendor formats with "
        "--formats.",
    )
    indel_manifest: tuple[str, ...] = param(
        (),
        help="Opt-in sequence-defined I/D probes from a matching GRCh37 Illumina "
        "CSV, gzip or ZIP; repeat per selected format",
        metavar="FORMAT=PATH",
        action="append",
        local_only=True,
    )
    strand_ambiguous: str | None = param(
        None,
        help="Keep/no-call biallelic A/T or C/G input SNPs; unknown probe alleles "
        "are not inferred (default: config or keep)",
        choices=("keep", "no-call"),
    )
    resolve_rsids: bool | None = param(
        None,
        help="Resolve packaged dbSNP aliases and no-call retired/ambiguous marker "
        "IDs (default: config or false)",
        action="boolean_optional",
    )
    quirks: str | None = param(
        None,
        help="corrected: forward-strand calls; vendor: reverse-strand calls where "
        "a template's vendor revision reported them so (default: config or "
        "corrected)",
        choices=MODES,
    )
    min_gq: int | None = param(
        None,
        help="Minimum sample GQ; missing GQ becomes a no-call (default: config or "
        "20; 0 disables filtering)",
    )
    min_dp: int | None = param(
        None,
        help="Minimum sample DP; missing DP becomes a no-call (default: config or "
        "10; 0 disables filtering)",
    )
    assume_hom_ref: bool | None = param(
        None,
        help="Assume absent VCF markers are reference on represented contigs "
        "(unsafe opt-in; default: config or false; also requires --min-dp 0 "
        "--min-gq 0)",
        action="boolean_optional",
    )
    exclude_filtered: bool | None = param(
        None,
        help="No-call VCF records failing FILTER (default: config or true)",
        action="boolean_optional",
    )
    call_reasons: bool | None = param(
        None,
        help="Also write CombinedKit_reasons.tsv with explicit reasons (default: "
        "config or false)",
        action="boolean_optional",
    )
    aadr_sample_id: str = param(
        "sample",
        help="Non-identifying sample label for AADR .fam/.ind (default: sample)",
    )
    aadr_sex: str = param(
        "U",
        help="AADR metadata sex only; does not change genotype calling (default: U)",
        choices=("U", "M", "F"),
    )
    parallel: bool | None = param(
        None,
        help="Call chromosomes in parallel workers (default: on with --threads "
        "above 1; calls are identical to one stream)",
        action="boolean_optional",
    )
    ref_vcf_tab: Path | None = param(
        None,
        help="Master tabulated list of all consumer microarray SNPs (auto-resolved "
        "from --ref if possible)",
        path="file",
    )
    ploidy_file: Path | None = param(
        None,
        help="File defining ploidy per chromosome (auto-resolved from --ref if "
        "possible)",
        doc="Ploidy file for calling a BAM or CRAM (default: the reference "
        "library's, else the GRCh37 or GRCh38 preset). Other builds need one, "
        "except CHM13, which uses its own PAR ploidy and doesn't take one.",
        path="file",
    )
    sample: str | None = param(
        None,
        help="Sample to use from a multi-sample VCF (e.g. a joint-called "
        "nf-core/sarek VCF); required when the VCF has more than one",
        sample_role="input_selector",
    )
    region: str | None = param(
        None, help=SHARED_CLI_HELP["arg_region"], flags=("-r", "--region")
    )
    qc_min_depth: float | None = depth_param()

    def __post_init__(self) -> None:
        super().__post_init__()
        _check_formats(self.formats)


@dataclass(frozen=True, kw_only=True)
class MicroarrayCompareParams(Params):
    """Compare two consumer microarray RAW files (23andMe, AncestryDNA,
    MyHeritage, FTDNA, LivingDNA, ...), reconciling XY PAR (always diploid)
    vs non-PAR X (haploid in males), writing a mismatches TSV and optional
    standalone HTML report alongside the Result Card."""

    COMMAND = "microarray compare"

    input: Path = input_param(
        "First consumer microarray RAW file (plain text, .gz, or .zip)."
    )
    input2: Path = param(
        flags=("--input2",),
        help="Second consumer microarray RAW file (plain text, .gz, or .zip).",
        path="file",
        required_message="--input2 is required (a second microarray raw-data file).",
    )
    ref: Path | None = ref_param()
    outdir: Path | None = outdir_param("WGSEv6/ beside --input")
    html: bool = param(
        True,
        help="Save the standalone HTML report (<stem1>_vs_<stem2>_compare.html) "
        "alongside the mismatches TSV (default: on).",
        action="boolean_optional",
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
        yield from super().implied_paths()
        if self.outdir is None:
            yield "outdir", self.output_folder()


def _check_merge_formats(formats: str) -> None:
    from wgsextract_cli.core.microarray.formats import (
        get_template_format,
        resolve_format_key,
    )
    from wgsextract_cli.core.microarray.raw_merge_render import VENDOR_STYLE_ALIASES

    for raw in formats.split(","):
        token = raw.strip()
        if not token:
            continue
        if token.lower() in VENDOR_STYLE_ALIASES:
            continue
        name = resolve_format_key(token)
        if name is None or get_template_format(name) is None:
            raise UsageError(
                f"Format {token!r} is not a supported vendor style "
                "(23andme, ancestry, ftdna, myheritage) or chip template."
            )


def _merge_formats_type(text: str) -> str:
    try:
        _check_merge_formats(text)
    except UsageError as error:
        raise argparse.ArgumentTypeError(str(error)) from None
    return text


@dataclass(frozen=True, kw_only=True)
class MicroarrayMergeParams(Params):
    """Merge 2 to 10 consumer microarray RAW files (23andMe, AncestryDNA,
    MyHeritage, FTDNA, LivingDNA, ...) into a 23andMe-style 4-column superkit
    TSV, reconciling XY PAR (diploid) vs male non-PAR X / Y / MT (haploid),
    and optionally exporting selected vendor template formats."""

    COMMAND = "microarray merge"

    inputs: tuple[Path, ...] = param(
        help="Two to ten consumer microarray RAW files (plain text, .gz, or .zip) "
        "on the same reference build, ordered by priority.",
        metavar="FILE",
        path="file",
        positional=True,
        required_message="microarray merge needs at least two input files.",
        doc="Two to ten consumer microarray RAW files on the same reference build.",
    )
    conflict: str = param(
        "nocall",
        help="How to resolve genotype disagreements across files: nocall emits '--' "
        "(default), priority keeps the earliest file's call, majority keeps a strict "
        "majority consensus (over half of called files, falling back to '--').",
        choices=("nocall", "priority", "majority"),
    )
    formats: str | None = param(
        None,
        help="Optional comma-separated vendor styles (23andme, ancestry, ftdna, "
        "myheritage) or specific chip templates to export from the merged superkit.",
        cli_type=_merge_formats_type,
    )
    output: str | None = param(
        None,
        help="Output superkit name or path (a bare name goes in --outdir; "
        "default: <first_stem>_merged.txt).",
        doc="Output superkit file name or path; a bare name goes in outdir.",
        may_name_file=True,
    )
    ref: Path | None = ref_param()
    outdir: Path | None = outdir_param("WGSEv6/ beside the first input")
    html: bool = param(
        True,
        help="Save the standalone HTML merge report (<stem>_merge.html) alongside "
        "the merged superkit and conflicts TSV (default: on).",
        action="boolean_optional",
    )

    def __post_init__(self) -> None:
        super().__post_init__()
        if len(self.inputs) < 2:
            raise UsageError(
                f"microarray merge needs at least 2 input files (got {len(self.inputs)})."
            )
        if len(self.inputs) > 10:
            raise UsageError(
                f"microarray merge supports at most 10 input files (got {len(self.inputs)})."
            )
        if self.formats:
            _check_merge_formats(self.formats)

    def output_folder(self) -> Path:
        """Destination folder: outdir, else output_directory([inputs[0]]) or WGSEv6/."""
        if self.outdir is not None:
            return Path(self.outdir)
        from wgsextract_cli.core.config import output_directory

        folder = output_directory([str(self.inputs[0])])
        if folder:
            return Path(folder)
        return self.inputs[0].expanduser().absolute().parent / "WGSEv6"

    def implied_paths(self) -> Iterator[tuple[str, Path]]:
        yield from super().implied_paths()
        if self.outdir is None:
            yield "outdir", self.output_folder()


def _build_type(flag: str) -> Callable[[str], str]:
    """--target/--source-build, checked while parsing."""

    def parse(text: str) -> str:
        from wgsextract_cli.core.microarray.raw_liftover_chains import parse_build

        try:
            parse_build(text, flag)
        except UsageError as error:
            raise argparse.ArgumentTypeError(str(error)) from None
        return text

    return parse


@dataclass(frozen=True, kw_only=True)
class MicroarrayLiftoverParams(Params):
    """Lift one consumer microarray RAW file (23andMe, AncestryDNA, FTDNA,
    MyHeritage, ...) to another reference build, keeping the vendor's layout.

    Markers the liftOver chains don't place exactly once on the same
    chromosome are dropped and counted; calls in regions inverted between the
    builds are complemented. The liftOver chains ship with the reference
    bootstrap; the genotypes never leave this computer.
    """

    COMMAND = "microarray liftover"

    input: Path | None = optional_input_param(
        "Consumer microarray RAW file (plain text, .gz, or .zip) to lift."
    )
    target: str | None = param(
        None,
        flags=("--target",),
        help="Build to write: 36 (NCBI36), 37 (GRCh37), 38 (GRCh38) or t2t "
        "(T2T CHM13 v2.0). Only builds a liftOver chain reaches are accepted; "
        "--targets lists them.",
        cli_type=_build_type("--target"),
        metavar="BUILD",
    )
    source_build: str | None = param(
        None,
        flags=("--source-build",),
        help="The input's build when detection is wrong (default: detected from "
        "the chip revision or the file header, else GRCh37).",
        cli_type=_build_type("--source-build"),
        metavar="BUILD",
    )
    targets: bool = param(
        False,
        help="List the builds this reference library can lift the input to "
        "(or, without --input, any RAW file to), and why the others are not "
        "available, then exit.",
        action="store_true",
    )
    values: bool = param(
        False,
        help="With --targets, print a compact values JSON object for GUI data sources.",
        action="store_true",
    )
    ref: Path | None = ref_param()
    outdir: Path | None = outdir_param("WGSEv6/ beside --input")

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.targets:
            return
        if self.input is None:
            raise UsageError("--input is required (a microarray RAW file to lift).")
        if self.target is None:
            raise UsageError(
                "--target is required: 36, 37, 38 or t2t (see --targets for the "
                "builds this library can reach)."
            )

    def output_folder(self) -> Path:
        """Destination folder: outdir, else output_directory([input]) or WGSEv6/."""
        if self.outdir is not None:
            return Path(self.outdir)
        if self.input is None:
            return Path.cwd()
        from wgsextract_cli.core.config import output_directory

        folder = output_directory([str(self.input)])
        if folder:
            return Path(folder)
        return self.input.expanduser().absolute().parent / "WGSEv6"

    def implied_paths(self) -> Iterator[tuple[str, Path]]:
        yield from super().implied_paths()
        if self.outdir is None and self.input is not None and not self.targets:
            yield "outdir", self.output_folder()


@dataclass(frozen=True, kw_only=True)
class MicroarrayIdentifyParams(Params):
    """Identify a microarray raw-data file's vendor, chip and revision, compute
    a ``--detailed`` summary (``<stem>_raw_info.html``), or list catalogued
    revisions (``known_chips.html``)."""

    COMMAND = "microarray identify"
    # html and outdir only place the --list page, which is written atomically.
    # detailed is intentionally NOT exempted so HTML, card, and manifest stay locked together.
    ATOMIC_WRITES = frozenset({"html", "outdir"})

    input: Path | None = optional_input_param(
        "Microarray raw-data file; required unless list_revisions without detailed."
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
        if self.detailed and self.input is None:
            raise UsageError(
                "--input required with --detailed (a microarray raw-data file)."
            )
        if self.input is None and not self.list_revisions:
            raise UsageError("--input required (a microarray raw-data file).")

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
        # The fallback folders are write destinations too: a server checks them.
        yield from super().implied_paths()
        if self.outdir is None:
            seen: set[Path] = set()
            for folder in (self.detailed_page_folder(), self.list_page_folder()):
                if folder is None:
                    continue
                key = folder.expanduser().absolute()
                if key not in seen:
                    seen.add(key)
                    yield "outdir", folder


@dataclass(frozen=True, kw_only=True)
class MicroarrayToVcfParams(Params):
    """Export reference-checked SNP calls offline, not imputed WGS calls.

    No-calls, I/D codes, unresolved strand and possible palindromes are masked.
    This includes A/T or C/G heterozygotes and homozygotes complementing REF
    without an independently matched probe rule. No absent sites are filled.
    """

    COMMAND = "microarray to-vcf"

    input: Path = input_param("Microarray RAW file (plain text, .gz or .zip).")
    source_build: str | None = param(
        None,
        help="Source build when not declared; never assumed. Conflicting evidence is rejected.",
        cli_type=_build_type("--source-build"),
        metavar="BUILD",
    )
    target: str | None = param(
        None,
        help="Opt-in destination build using local chains (default: keep source build).",
        cli_type=_build_type("--target"),
        metavar="BUILD",
    )
    ref: Path | None = ref_param()
    outdir: Path | None = outdir_param("WGSEv6/ beside --input")

    def output_folder(self) -> Path:
        from wgsextract_cli.core.config import output_directory

        return (
            Path(self.outdir)
            if self.outdir is not None
            else Path(
                output_directory([str(self.input)])
                or self.input.expanduser().absolute().parent / "WGSEv6"
            )
        )

    def implied_paths(self) -> Iterator[tuple[str, Path]]:
        yield from super().implied_paths()
        if self.outdir is None:
            yield "outdir", self.output_folder()
