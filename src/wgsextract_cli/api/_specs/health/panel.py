"""Parameter declarations for research-panel health commands."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from math import isfinite
from pathlib import Path
from typing import Any

from wgsextract_cli.core.panel import BUILDS
from wgsextract_cli.core.panel_presets import PRESETS
from wgsextract_cli.core.sample_facts import FACTS, SEXES
from wgsextract_cli.core.utils import UsageError

from ..._params import Params, param
from ..._shared import outdir_param, ref_param, sample_fact_choice


class _DefaultPadding(float):
    """Keep the numeric API default distinct from an explicitly supplied 100."""


@dataclass(frozen=True, kw_only=True)
class HealthPanelBedParams(Params):
    """Write padded or exact gene regions to BED."""

    COMMAND = "health panel bed"

    genes: tuple[str, ...] = param(
        (),
        help="Comma-separated gene symbols (repeatable).",
        flags=("--genes",),
        metavar="SYMBOLS",
        action="append",
    )
    gene_file: Path | None = param(
        None,
        help="Gene list file (# starts a comment).",
        flags=("--gene-file",),
        path="file",
        metavar="FILE",
    )
    panel: Path | None = param(
        None,
        help="Research panel (wgsextract.panel/1, TOML or JSON).",
        path="file",
        metavar="FILE",
    )
    presets: tuple[str, ...] = param(
        (),
        help="Gene preset (repeatable): " + ", ".join(PRESETS),
        flags=("--preset",),
        metavar="NAME",
        choices=tuple(PRESETS),
        action="append",
    )
    build: str | None = param(
        None,
        help="Coordinate build (default: --ref, panel, then hg38).",
        flags=("--build",),
        choices=BUILDS,
    )
    pad_kb: float = param(
        _DefaultPadding(100.0),
        help="Padding per side (100 kb by default; 0 with --no-merge).",
        flags=("--pad-kb",),
        metavar="KB",
        minimum=0,
    )
    no_merge: bool = param(
        False, help="Keep exact, separate gene spans.", action="store_true"
    )
    control_pool: int | None = param(
        None,
        help="Add N unmasked autosomal controls (requires --no-merge).",
        metavar="N",
        minimum=1,
    )
    seed: int | None = param(
        None, help="Control selection seed (default: 0).", minimum=0
    )
    ref: Path | None = ref_param()
    outdir: Path | None = outdir_param("the current folder")
    list_presets: bool = param(
        False,
        help="List presets without writing a BED.",
        flags=("--list-presets",),
        action="store_true",
    )

    def __post_init__(self) -> None:
        for name in ("genes", "presets"):
            object.__setattr__(self, name, tuple(getattr(self, name) or ()))
        super().__post_init__()
        if not (
            self.list_presets
            or self.genes
            or self.gene_file
            or self.presets
            or self.panel
        ):
            raise UsageError("Give --genes, --gene-file, --preset or --panel.")
        if self.no_merge:
            if isinstance(self.pad_kb, _DefaultPadding):
                object.__setattr__(self, "pad_kb", 0.0)
            elif self.pad_kb != 0:
                raise UsageError("--no-merge requires --pad-kb 0 or no --pad-kb.")
        if not isfinite(self.pad_kb * 1000):
            raise UsageError("--pad-kb is too large or not finite.")
        if self.control_pool is not None and not self.no_merge:
            raise UsageError("--control-pool requires --no-merge.")
        if self.seed is not None and self.control_pool is None:
            raise UsageError("--seed requires --control-pool.")


@dataclass(frozen=True, kw_only=True)
class HealthPanelCheckParams(Params):
    """Validate a research panel file and resolve its genes."""

    COMMAND = "health panel check"

    panel: Path = param(
        help="Research panel file (wgsextract.panel/1, TOML or JSON)",
        flags=("--panel",),
        path="file",
        metavar="FILE",
    )
    build: str | None = param(
        None,
        help="Gene build (default: panel build or hg38).",
        flags=("--build",),
        choices=BUILDS,
    )


@dataclass(frozen=True, kw_only=True)
class HealthPanelAuditParams(HealthPanelCheckParams):
    """Apply an opt-in research panel to one annotated genome, offline.
    Research use only, not a diagnosis."""

    COMMAND = "health panel audit"

    vcf_input: Path = param(
        help="Local annotated VCF, gVCF or BCF",
        flags=("--vcf-input",),
        path="file",
        metavar="VCF",
    )
    sample: str | None = param(
        None, help="VCF sample name.", sample_role="input_selector"
    )
    research_panel: bool = param(
        False,
        help="Acknowledge research-only use, not diagnosis.",
        flags=("--research-panel",),
        action="store_true",
    )
    gvcf: Path | None = param(
        None,
        help="Same-sample gVCF (default: input or companion).",
        flags=("--gvcf",),
        path="file",
        metavar="GVCF",
    )
    alignment: Path | None = param(
        None,
        path="file",
        help="Indexed BAM/CRAM point evidence; skips companion gVCF discovery.",
    )
    alignment_reference: Path | None = param(
        None,
        path="file",
        help="Exact indexed alignment FASTA (default: local library).",
    )
    sex: str | None = param(
        None,
        help="Override sample sex for chrX calibration (male/female).",
        choices=SEXES,
        cli_type=sample_fact_choice("sex"),
        metavar="SEX",
    )
    exons: Path | None = param(
        None,
        help="Local exon model (`health callability --exons`).",
        flags=("--exons",),
        path="file",
        metavar="FILE",
    )
    target_cnv: Path | None = param(
        None,
        help="Local target-cnv TSV (panel and controls).",
        flags=("--target-cnv",),
        path="file",
        metavar="TSV",
    )
    target_cnv_manifest: Path | None = param(
        None,
        help="Result manifest for --target-cnv.",
        flags=("--target-cnv-manifest",),
        path="file",
        metavar="JSON",
    )
    null_sets: int | None = param(
        None,
        help="Calibration draws (100–100,000).",
        flags=("--null-sets",),
        minimum=100,
    )
    seed: int | None = param(
        None,
        help="Calibration random seed.",
        flags=("--seed",),
        minimum=0,
    )
    no_calibration: bool = param(
        False,
        help="Skip calibration requested by the panel.",
        flags=("--no-calibration",),
        action="store_true",
    )
    gnomad_expected: bool = param(
        False,
        help="Also match on gnomAD v4.1 expected synonymous counts.",
        flags=("--gnomad-expected",),
        action="store_true",
    )
    download: bool = param(
        False,
        help="Fetch missing pinned calibration data from WGSExtract GitHub; sends no sample data.",
        flags=("--download",),
        action="store_true",
    )
    ref: Path | None = ref_param(local_only=True)
    table_format: str = param(
        "tsv",
        help="Audit table format (default: tsv)",
        flags=("--format",),
        choices=("tsv", "parquet"),
    )
    outdir: Path | None = outdir_param()

    def _calibration_override(self) -> bool:
        return (
            self.null_sets is not None
            or self.seed is not None
            or self.download
            or self.gnomad_expected
        )

    def requests_calibration(self, spec: Mapping[str, Any]) -> bool:
        return not self.no_calibration and (
            "calibration" in spec or self._calibration_override()
        )

    def requests_expected_counts(self, settings: object) -> bool:
        match_on = settings.get("match_on") if isinstance(settings, Mapping) else None
        return self.gnomad_expected or (
            isinstance(match_on, list) and "gnomad_expected_syn" in match_on
        )

    def _reference_paths(self) -> Iterator[Path]:
        if self.no_calibration:
            return
        from wgsextract_cli.core.panel_reference import (
            EXPECTED_NAME,
            MANE_NAME,
            panel_asset_path,
        )
        from wgsextract_cli.core.panel_spec import read_panel
        from wgsextract_cli.core.paths import is_cloud_offline_path

        # The server checks the panel path before inspecting its calibration opt-in.
        panel = self.panel.expanduser()
        offline = is_cloud_offline_path(panel)
        try:
            spec = (
                read_panel(panel).document if panel.is_file() and not offline else None
            )
        except UsageError:
            spec = None  # The worker reports the panel read error.
        if self.requests_calibration(spec or {}):
            if self.exons is None:
                yield panel_asset_path(self.ref, MANE_NAME)
            if offline or self.requests_expected_counts(
                (spec or {}).get("calibration")
            ):
                yield panel_asset_path(self.ref, EXPECTED_NAME)

    def implied_paths(self) -> Iterator[tuple[str, Path]]:
        yield from super().implied_paths()
        from wgsextract_cli.core.panel_reference import panel_staging_paths

        from ..._alignment_paths import alignment_implied_paths

        yield from alignment_implied_paths(self.alignment, self.alignment_reference)

        for path in self._reference_paths():
            yield "ref", path.parent
            yield "ref", path
            if self.download:
                for staging_path in panel_staging_paths(path):
                    yield "ref", staging_path

    def write_folders(self) -> Iterator[Path]:
        yield from super().write_folders()
        if self.download:
            yield from dict.fromkeys(path.parent for path in self._reference_paths())

    def __post_init__(self) -> None:
        if self.sex is not None:
            try:
                object.__setattr__(self, "sex", FACTS["sex"].normalize(self.sex))
            except ValueError as e:
                raise UsageError(f"--sex: {e}.") from None
        super().__post_init__()
        if self.alignment is not None and self.gvcf is not None:
            raise UsageError("Choose --alignment or --gvcf, not both.")
        if self.alignment_reference is not None and self.alignment is None:
            raise UsageError("--alignment-reference requires --alignment.")
        if not self.research_panel:
            raise UsageError("Give --research-panel to acknowledge research-only use.")
        if (self.target_cnv is None) != (self.target_cnv_manifest is None):
            raise UsageError("Give --target-cnv and --target-cnv-manifest together.")
        if self.null_sets is not None and self.null_sets > 100000:
            raise UsageError("--null-sets must be at most 100,000.")
        if self.seed is not None and self.seed > 2**53:
            raise UsageError("--seed must be at most 2**53.")
        if self.no_calibration and self._calibration_override():
            raise UsageError(
                "--no-calibration cannot be used with --null-sets, --seed, --gnomad-expected or --download."
            )
