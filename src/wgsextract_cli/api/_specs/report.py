"""Parameter declarations for the report API and command runners."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from wgsextract_cli.core import gene_lists
from wgsextract_cli.core.builds import canonical_build
from wgsextract_cli.core.table_writer import FORMATS, table_format_type
from wgsextract_cli.core.utils import UsageError

from .._network import DownloadParams
from .._params import Params, param
from .._shared import input_param, optional_input_param, outdir_param, ref_param


def _workspace_param() -> Any:
    return param(
        None,
        help="Sample folder whose results are reported (default: the --genome "
        "folder, else the --input's folder).",
        path="directory",
        metavar="DIR",
    )


@dataclass(frozen=True, kw_only=True)
class ReportMakeParams(DownloadParams):
    """Summarise a sample's results as <sample>_personal_report.html, .md and .json
    plus a findings table, from the result manifests in its folder."""

    COMMAND = "report make"

    input: Path | None = optional_input_param(
        "BAM, CRAM or VCF of the sample: only its runs (and runs on files made "
        "from it) are reported. Its folder holds the results unless workspace "
        "is given."
    )
    workspace: Path | None = _workspace_param()
    sample: str | None = param(
        None, help="VCF sample name.", sample_role="input_selector"
    )
    outdir: Path | None = outdir_param("the sample folder")
    results: tuple[Path, ...] = param(
        (),
        help="Also read result manifests from this folder (repeatable); only "
        "runs on this sample's files are used. The --outdir is always read.",
        flags=("--results",),
        metavar="DIR",
        action="append",
    )
    table_format: str = param(
        "tsv",
        help="Format of the findings table, <sample>_personal_report_findings.tsv or "
        ".parquet (needs pyarrow) (default: tsv)",
        flags=("--format",),
        choices=FORMATS,
        cli_type=table_format_type(),
    )
    gene_list: str | None = param(
        None,
        help="Genes for the ClinVar section: a built-in list "
        f"({', '.join(gene_lists.builtin_ids())}; missing lists need --download), "
        "or a TSV (column gene; optional hg19_/hg38_ or "
        "build-free chrom, start, end spans) or BED file (gene symbol in column "
        f"4) (default: config report_gene_list, else {gene_lists.default_id()})",
        metavar="LIST",
        config_key="report_gene_list",
        may_name_file=True,
    )

    pgx_context: Path | None = param(
        None,
        help="Review these medications against CPIC guidance: a local TOML file "
        "listing them (see docs/personal-report.md); it is never uploaded. The "
        "pinned CPIC database release needs --download the first time.",
        path="file",
        metavar="FILE",
    )

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "results", tuple(Path(p) for p in self.results or () if p)
        )
        super().__post_init__()
        if self.input is None and self.workspace is None:
            raise UsageError("Give --genome, --workspace or --input.")

    @property
    def folder(self) -> Path:
        """The sample folder."""
        if self.workspace is not None:
            return self.workspace.expanduser().absolute()
        assert self.input is not None
        return self.input.expanduser().absolute().parent


@dataclass(frozen=True, kw_only=True)
class ReportDiffParams(Params):
    """Compare two runs' result manifests semantically: findings added,
    removed, reclassified or with changed review evidence, genotype,
    confidence or ambiguity; sections that failed or didn't run; changed
    resource releases and provenance. Timestamps and ordering are ignored.
    ``details`` is the ``wgsextract.delta/1`` document."""

    COMMAND = "report diff"

    before: Path = param(
        help="The earlier run's result manifest, e.g. <sample>_personal_report.manifest.json.",
        path="file",
        metavar="MANIFEST",
        required_message="--before MANIFEST required.",
    )
    after: Path = param(
        help="The later run's result manifest, of the same command and sample.",
        path="file",
        metavar="MANIFEST",
        required_message="--after MANIFEST required.",
    )


@dataclass(frozen=True, kw_only=True)
class HirisPlexParams(Params):
    """Export a CSV for Erasmus MC's third-party HIrisPlex-S calculator.
    WGS Extract makes no prediction and sends nothing. Uploading the CSV
    yourself sends these genotypes to Erasmus MC.
    """

    COMMAND = "report hirisplex-s"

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
