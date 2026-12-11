"""Parameter declarations for the qc API and command runners."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from wgsextract_cli.core.builds import BUILD_CHOICES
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
    ``bcftools stats`` files and WGS Extract result manifests. Runs offline,
    with MultiQC's AI summaries off."""

    COMMAND = "qc multiqc"

    input: Path = _reports_input(
        "A report or result manifest, or a folder searched for them.",
        "--input is required: choose FastQC reports, bcftools stats or result "
        "manifests.",
    )
    outdir: Path | None = outdir_param("the input folder, or the input's folder")
    force: bool = param(
        False,
        help="Replace an existing MultiQC report.",
        action="store_true",
        doc="Replace an existing report instead of failing.",
    )


@dataclass(frozen=True, kw_only=True)
class MultiqcMetricsParams(Params):
    """MultiQC custom-content files (``wgsextract_*_mqc.json``) from the
    metrics in WGS Extract result manifests; MultiQC isn't needed."""

    COMMAND = "qc multiqc-metrics"

    input: Path = _reports_input(
        "A result manifest, or a folder searched for them.",
        "--input is required: choose result manifests or a directory of them.",
    )
    outdir: Path | None = outdir_param("the input folder, or the input's folder")


@dataclass(frozen=True, kw_only=True)
class QcVcfParams(_VcfFileParams):
    """Report VCF quality with bcftools, DISCVRSeq VariantQC or granite."""

    COMMAND = "qc vcf"

    vcf_input: Path | None = _vcf_input_param(CLI_HELP["arg_vcf_input"])
    engine: str = param(
        "bcftools",
        help="QC engine: bcftools for text statistics, variantqc for HTML, granite for JSON.",
        choices=("bcftools", "variantqc", "granite"),
    )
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
        help="Pedigree: VariantQC takes .ped; granite takes JSON.",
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
    (FREEMIX) with VerifyBamID2 at 1000 Genomes sites (GRCh37/hg19 or
    GRCh38). Writes ``<stem>.contamination.selfSM`` and ``.Ancestry``.
    Metrics: ``freemix``, ``freemix_sites``, ``freemix_depth`` and the
    ancestry PCs; recorded as the sample's ``contamination`` fact. Optional
    (``pixi install -e verifybamid2``); not on Windows."""

    COMMAND = "qc contamination"

    input: Path = input_param(
        "Indexed BAM or CRAM aligned to GRCh37/hg19 or GRCh38.",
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


@dataclass(frozen=True, kw_only=True)
class FakeDataParams(Params):
    """Generate a small fake genome for tests: reference, reads and calls
    named ``fake*``, reproducible from ``seed``. Uses the build's installed
    reference when there is one."""

    COMMAND = "qc fake-data"

    coverage: float = param(1.0, help="Coverage depth (e.g. 30.0)")
    build: str = param(
        "hg38",
        help="Human genome build naming convention.",
        choices=tuple(BUILD_CHOICES),
    )
    types: str = param(
        "cram",
        help="Comma-separated list of types to generate (vcf, cram, bam, fastq, "
        "all). Default: cram",
        flags=("--type",),
        dest="type",
    )
    full_size: bool = param(
        False,
        help="Use real human chromosome lengths. The default scaled mode uses "
        "shorter chromosomes.",
        action="store_true",
    )
    legacy_bam: bool = param(
        False,
        help="Use the older scaled fake BAM generator. Slower and unavailable "
        "with --full-size, but includes randomized placement and indel CIGARs.",
        action="store_true",
    )
    seed: int = param(42, help="Random seed for reproducibility")
    ref: Path | None = ref_param()
    outdir: Path | None = outdir_param("the current folder")
