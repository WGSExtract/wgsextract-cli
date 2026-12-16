"""Parameter declarations for the ``inspect`` API and command runners."""

from __future__ import annotations

from collections.abc import Collection, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from wgsextract_cli.core.input_kinds import (
    InputKind,
    detect_input_kind,
    input_kind_by_suffix,
)
from wgsextract_cli.core.paths import absolute_path
from wgsextract_cli.core.utils import UsageError

from .._params import Params, param
from .._shared import (
    input_param,
    outdir_param,
    ref_param,
    table_format_param,
)
from .raw import _yield_ref_companions

_TABLES = (
    "Also save the BAM/CRAM per-chromosome table and QC stats as "
    "<input>_chromosomes and <input>_qc .tsv or .parquet (needs pyarrow); "
    "implies --detailed."
)

_KIND_LABELS: dict[InputKind, str] = {
    "alignment": "a BAM/CRAM",
    "fastq": "a FASTQ",
    "vcf": "a VCF",
    "dfasta": "a diploid consensus FASTA (.dfna)",
    "fasta": "a FASTA",
    "microarray": "a microarray raw-data file",
}


def validate_inspect_kind(path: Path, kind: InputKind | None) -> None:
    """Reject unsupported input kinds with actionable guidance."""
    shown = path.name
    if kind == "fasta":
        raise UsageError(
            f"{shown} is a FASTA: inspect describes BAM/CRAM, FASTQ, "
            "VCF/gVCF/BCF and diploid consensus FASTA (.dfna) files. For a "
            "reference genome use 'ref check' (or 'ref check --count-ns'); for a "
            "consensus FASTA, 'consensus to-gvcf' makes a RAW file from it."
        )
    if kind == "microarray":
        raise UsageError(
            f"{shown} is a microarray raw-data file; describe it with 'info chip'."
        )


@dataclass(frozen=True, kw_only=True)
class InspectParams(Params):
    """Inspect a BAM/CRAM alignment, FASTQ read set, VCF/gVCF/BCF, or diploid
    consensus FASTA (``.dfna`` / ``.dfna.gz``).

    Auto-detects the input format and reports the matching summary:

    - **BAM/CRAM**: reference build, file integrity, sequencer/origin, and
      sequencing metrics (cached in ``manifests/<input>.wgse_info.json``).
    - **FASTQ**: sibling files by lane, run and mate, exact or sampled read
      counts, read lengths, base quality, sequencer and platform. Writes nothing.
    - **VCF/gVCF/BCF**: reference build/model, samples, record counts, caller,
      index status and container format. Writes nothing.
    - **dFASTA (``.dfna``)**: header provenance, build, index readiness, and
      (with ``detailed``) per-contig callability, heterozygosity, indels, sex
      inference, integrity checks and HTML report.
    """

    COMMAND = "inspect"
    # Without detailed, table_format or verify_md5, outdir only places the
    # BAM/CRAM metrics cache, which is written atomically.
    ATOMIC_WRITES = frozenset({"cache", "html", "outdir"})

    input: Path = input_param(
        "BAM/CRAM, FASTQ, VCF/gVCF/BCF, or diploid consensus FASTA (.dfna) file to inspect.",
        "--input required.",
    )
    ref: Path | None = ref_param()
    outdir: Path | None = outdir_param()
    detailed: bool = param(
        False,
        help="Full analysis: BAM/CRAM index and coverage metrics, or dFASTA "
        "per-contig composition, heterozygosity, indels, sex inference, "
        "integrity checks and HTML report.",
        action="store_true",
        writes=True,
    )
    table_format: str | None = table_format_param(_TABLES)
    cache: bool | None = param(
        None,
        help="Save BAM/CRAM metrics as manifests/<input>.wgse_info.json for later runs (default: on for BAM/CRAM).",
        doc="Save BAM/CRAM metrics as ``manifests/<input>.wgse_info.json`` for later runs; an "
        "existing cache is read either way (default: on for BAM/CRAM).",
        action="boolean_optional",
        safe_value=False,
    )
    verify_md5: bool = param(
        False,
        help="Verify each dFASTA contig's [M5=...] header tag against --ref "
        "(implies --detailed; dFASTA only).",
        action="store_true",
        writes=True,
    )
    html: bool | None = param(
        None,
        help="Write a standalone HTML report in dFASTA --detailed mode (default: on for dFASTA).",
        action="boolean_optional",
    )

    @classmethod
    def read_only_allows(cls, field: str, values: Mapping[str, Any]) -> bool:
        """dFASTA ``detailed``/``verify_md5`` with explicit ``html=False`` writes no
        files; ``__post_init__``/``preflight`` still rejects ``html=False`` for
        non-dFASTA inputs."""
        return field in ("detailed", "verify_md5") and values.get("html") is False

    def read_only_overrides(self, *, allow_io: bool = False) -> dict[str, object]:
        """In read-only mode, disable BAM/CRAM cache for alignment inputs.

        Before path admission (``allow_io=False``) this checks only the suffix;
        after ``guard.check_request`` inside ``read_scope`` (``allow_io=True``)
        content-detected alignments (e.g. an extensionless BAM) also get
        ``cache=False`` before output-folder inference."""
        kind = self.input_format if allow_io else input_kind_by_suffix(self.input)
        if kind == "alignment":
            return {"cache": False}
        return {}

    @property
    def input_format(self) -> InputKind | None:
        """Detected input format (suffix first, sniffing only existing local files in read_scope)."""
        return detect_input_kind(self.input)

    def detailed_html_folder(self) -> Path:
        """Default destination for dFASTA detailed HTML reports (``WGSEv6/`` beside ``--input``)."""
        if self.outdir is not None:
            return absolute_path(self.outdir)
        parent = absolute_path(self.input).parent
        if parent.name.lower() in {"wgsev6", "wgse"}:
            return parent
        return parent / "WGSEv6"

    def ignored_config_defaults(self) -> Collection[str]:
        kind = self.input_format
        if kind == "fastq":
            return ("ref", "outdir")
        if kind == "vcf":
            return ("outdir",)
        if kind == "dfasta" and (
            (not self.detailed and not self.verify_md5) or self.html is False
        ):
            return ("outdir",)
        if (
            self.cache is False
            and not self.detailed
            and not self.table_format
            and not self.verify_md5
        ):
            return ("outdir",)
        return ()

    def implied_paths(self) -> Iterator[tuple[str, Path]]:
        yield from super().implied_paths()
        kind = self.input_format
        if kind == "fastq":
            from wgsextract_cli.core.fastq_reads import sibling_paths

            for sibling in sibling_paths(self.input.expanduser()):
                yield "input", sibling
        elif kind == "dfasta":
            for name, path in (
                ("input", self.input),
                ("ref", self.ref),
                ("outdir", self.outdir),
            ):
                if path is not None and ".." in path.parts:
                    yield name, absolute_path(path)
            if (
                (self.detailed or self.verify_md5)
                and self.html is not False
                and self.outdir is None
            ):
                yield "outdir", self.detailed_html_folder()
            if self.verify_md5:
                yield from _yield_ref_companions(self.ref, self.input, dfna_header=True)

    def _validate_format_flags(self, kind: InputKind) -> None:
        shown = self.input.name
        label = _KIND_LABELS[kind]
        if self.detailed and kind not in ("alignment", "dfasta"):
            raise UsageError(
                f"--detailed applies only to BAM/CRAM and dFASTA (.dfna) inspection; "
                f"{shown} is {label}."
            )
        if self.table_format is not None and kind != "alignment":
            raise UsageError(
                f"--format applies only to BAM/CRAM inspection; {shown} is {label}."
            )
        if self.cache is not None and kind != "alignment":
            raise UsageError(
                f"--cache/--no-cache applies only to BAM/CRAM inspection; "
                f"{shown} is {label}."
            )
        if self.verify_md5 and kind != "dfasta":
            raise UsageError(
                f"--verify-md5 applies only to dFASTA (.dfna) inspection; "
                f"{shown} is {label}."
            )
        if self.html is not None and kind != "dfasta":
            raise UsageError(
                f"--html/--no-html applies only to dFASTA (.dfna) inspection; "
                f"{shown} is {label}."
            )

    def __post_init__(self) -> None:
        # Pure suffix-only validation: zero filesystem I/O before path admission!
        super().__post_init__()
        kind = input_kind_by_suffix(self.input)
        if kind in ("alignment", "fastq", "vcf", "dfasta"):
            self._validate_format_flags(kind)

    def preflight(self) -> None:
        super().preflight()
        kind = self.input_format
        validate_inspect_kind(self.input, kind)
        if kind is None:
            return
        self._validate_format_flags(kind)
        shown = self.input.name
        label = _KIND_LABELS[kind]
        if kind == "fastq" and self.explicitly_set("ref"):
            raise UsageError(
                f"--ref does not apply to FASTQ inspection; {shown} is {label}."
            )
        if kind in ("fastq", "vcf") and self.explicitly_set("outdir"):
            raise UsageError(
                f"--outdir does not apply to {kind.upper()} inspection; "
                f"{shown} is {label}."
            )


@dataclass(frozen=True, kw_only=True)
class InspectBuildParams(Params):
    """Identify the reference genome a BAM or CRAM was aligned to: the
    ``reference_md5_signature`` metric is the MD5 of its sequence names and
    lengths. With ``header`` the full header is also printed."""

    COMMAND = "inspect build"

    input: Path = input_param("BAM or CRAM file.")
    ref: Path | None = ref_param()
    header: bool = param(
        False,
        help="Also print the full header (samtools view -H): its @HD, @SQ, @RG, "
        "@PG and @CO lines.",
        action="store_true",
    )
