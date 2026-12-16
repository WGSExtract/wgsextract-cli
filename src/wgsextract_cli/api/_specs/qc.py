"""Parameter declarations for the qc API and command runners."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from wgsextract_cli.core.messages import CLI_HELP
from wgsextract_cli.core.utils import UsageError

from .._params import Params, param
from .._shared import (
    input_param,
    memory_param,
    outdir_param,
    ref_param,
    threads_param,
)
from ..vcf_specs.shared import _vcf_input_param, _VcfFileParams


@dataclass(frozen=True, kw_only=True)
class FastpParams(Params):
    """Trim and filter reads with fastp into ``<reads>_fp_1.fastq.gz`` (and
    ``_fp_2`` for pairs) plus JSON and HTML reports. The read counts, Q30
    rate and duplication rate are metrics."""

    COMMAND = "qc fastp"

    r1: Path | None = param(
        None, help=CLI_HELP["arg_r1"], path="file", doc="Read 1 FASTQ (required)."
    )
    r2: Path | None = param(
        None, help=CLI_HELP["arg_r2"], path="file", doc="Read 2 FASTQ, for pairs."
    )
    outdir: Path | None = outdir_param("the R1 file's folder")
    threads: int | None = threads_param()

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.r1 is None:
            # Optional on the command line, where --genome may find the reads.
            raise UsageError("--r1 is required unless --genome resolves FASTQ inputs.")


@dataclass(frozen=True, kw_only=True)
class FastqcParams(Params):
    """A FastQC report on a FASTQ, BAM or SAM file as ``<input>_fastqc.html``
    and ``.zip``, and on ``r2`` too when set. Module PASS/WARN/FAIL counts and
    the read count are metrics (``r2_``-prefixed for ``r2``). With ``r2``,
    ``multiqc`` merges the reports in ``outdir`` into ``multiqc_report.html``."""

    COMMAND = "qc fastqc"

    input: Path = input_param("FASTQ, BAM or SAM file.")
    r2: Path | None = param(
        None,
        help="Read 2 FASTQ, reported on too",
        path="file",
        doc="Read 2 FASTQ, reported on too.",
    )
    multiqc: bool = param(
        False,
        help="With --r2, merge the reports in --outdir into multiqc_report.html, "
        "replacing an earlier one",
        action="store_true",
        doc="With r2, merge the reports in outdir into ``multiqc_report.html``, "
        "replacing an earlier one.",
    )
    outdir: Path | None = outdir_param()
    threads: int | None = threads_param()


def _reports_input(doc: str, required_message: str) -> Any:
    return param(
        doc=doc,
        flags=("--input", "-i"),
        path="file_or_directory",
        shared=True,
        required_message=required_message,
    )


@dataclass(frozen=True, kw_only=True)
class MultiqcParams(Params):
    """One MultiQC HTML report, ``multiqc_report.html``, from FastQC reports,
    ``bcftools stats`` files and WGS Extract result manifests, or only the
    MultiQC custom-content files (``wgsextract_*_mqc.json``) with
    ``metrics_only`` (MultiQC isn't needed). Runs offline, with MultiQC's AI
    summaries off."""

    COMMAND = "qc multiqc"

    input: Path = _reports_input(
        "A report or result manifest, or a folder searched for them.",
        "--input is required: choose FastQC reports, bcftools stats or result "
        "manifests.",
    )
    outdir: Path | None = outdir_param("the input folder, or the input's folder")
    force: bool = param(
        False,
        help="Replace an existing MultiQC HTML report (no-op with --metrics-only, "
        "which always refreshes wgsextract_*_mqc.json files).",
        action="store_true",
        doc="Replace an existing MultiQC HTML report instead of failing "
        "(no-op with ``metrics_only``, which always refreshes "
        "``wgsextract_*_mqc.json`` files).",
    )
    metrics_only: bool = param(
        False,
        help="Write only MultiQC custom-content files (wgsextract_*_mqc.json) "
        "from result manifests; MultiQC isn't needed.",
        action="store_true",
        doc="Write only MultiQC custom-content files (``wgsextract_*_mqc.json``) "
        "from result manifests; MultiQC isn't needed.",
    )


@dataclass(frozen=True, kw_only=True)
class QcVcfParams(_VcfFileParams):
    """Report VCF quality with bcftools, DISCVRSeq VariantQC or granite."""

    COMMAND = "qc vcf"

    vcf_input: Path | None = _vcf_input_param(CLI_HELP["arg_vcf_input"])
    engine: str = param(
        "bcftools",
        help="Report format: bcftools text, VariantQC HTML or granite JSON.",
        choices=("bcftools", "variantqc", "granite"),
    )
    extra_vcf: tuple[Path, ...] | None = param(
        None,
        help="Extra VCF for VariantQC (repeatable).",
        metavar="FILE",
        action="append",
        path="file",
    )
    ref: Path | None = ref_param()
    memory: str | None = memory_param()
    pedigree: Path | None = param(
        None,
        help="Pedigree: VariantQC takes .ped; granite takes JSON.",
        metavar="FILE",
        path="file",
    )
    discvrseq_jar: Path | None = param(
        None,
        help="VariantQC JAR (default: discvrseq_jar or jar_directory).",
        metavar="FILE",
        path="file",
    )
    samples: str | None = param(
        None,
        help="Granite sample IDs (comma-separated; default: all).",
    )
    trio_errors: bool = param(
        False,
        help="Count Mendelian errors; needs a pedigree with parents.",
        action="store_true",
    )
    granite_path: Path | None = param(
        None,
        help="Granite executable (default: granite_executable or PATH).",
        metavar="FILE",
        path="file",
    )

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.input is None and self.vcf_input is None:
            raise UsageError("--input is required.")
        for name, engines in (
            ("extra_vcf", ("variantqc",)),
            ("discvrseq_jar", ("variantqc",)),
            ("pedigree", ("variantqc", "granite")),
            ("samples", ("granite",)),
            ("trio_errors", ("granite",)),
            ("granite_path", ("granite",)),
        ):
            if self.engine not in engines and getattr(self, name):
                flag = name.replace("_", "-")
                raise UsageError(f"--{flag} requires --engine {' or '.join(engines)}.")


# The files of a VerifyBamID2 panel (``--svd-prefix``); .V is optional.
SVD_PANEL_SUFFIXES = (".UD", ".mu", ".bed", ".V")


@dataclass(frozen=True, kw_only=True)
class QcContaminationParams(Params):
    """Estimate how much of a BAM/CRAM's DNA comes from another person
    (FREEMIX) with VerifyBamID2 at 1000 Genomes sites (build 37 or
    build 38). Writes ``<stem>.contamination.selfSM`` and ``.Ancestry``.
    Metrics: ``freemix``, ``freemix_sites``, ``freemix_depth`` and the
    ancestry PCs; recorded as the sample's ``contamination`` fact. Optional
    (``pixi install -e verifybamid2``); not on Windows."""

    COMMAND = "qc contamination"

    input: Path = input_param(
        "Indexed BAM or CRAM aligned to build 37 or build 38.",
        "--input (a BAM or CRAM file) is required.",
    )
    ref: Path | None = ref_param()
    outdir: Path | None = outdir_param()
    threads: int | None = threads_param()
    sites: str = param(
        "100k",
        help="1000 Genomes marker set: 100k (default) or 10k, faster and "
        "noisier, for low coverage",
        choices=("100k", "10k"),
    )
    svd_prefix: str | None = param(
        None,
        help="Your own VerifyBamID2 resource prefix (<prefix>.UD, .mu, .bed, "
        ".V), e.g. one built with --RefVCF for T2T; replaces --sites",
        doc="Your own VerifyBamID2 resource prefix (``<prefix>.UD``, ``.mu``, "
        "``.bed``, ``.V``); any build is then accepted. None uses the bundled "
        "1000 Genomes resources for the input's build.",
        metavar="PREFIX",
    )

    def implied_paths(self) -> Iterator[tuple[str, Path]]:
        # The panel files the prefix names; the server checks each one,
        # following symlinks, as it checks path fields.
        if self.svd_prefix:
            for suffix in SVD_PANEL_SUFFIXES:
                yield "svd_prefix", Path(self.svd_prefix + suffix)
