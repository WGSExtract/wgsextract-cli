"""Where the coverage commands' reports live, and their breadth."""

import argparse
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from wgsextract_cli.api._cli import cli_handler
from wgsextract_cli.api._specs.qc import QcCoverageParams
from wgsextract_cli.commands.inspect import runner
from wgsextract_cli.commands.inspect.render import (
    existing_full_coverage,
    is_fresh_output,
    region_file_tag,
    run_full_coverage,
    run_sampled_coverage,
)
from wgsextract_cli.core.results import current_result, human_output


def coverage_map(
    coverage_mode: str | None,
    input_p: str,
    resolved_ref: str | None,
    idx_stats: list[Any],
    outdir: str,
    region: str | None,
    n_lengths: Mapping[str, int],
) -> dict[str, str]:
    lengths = {s["name"]: s["length"] for s in idx_stats if s["name"] != "*"}
    if coverage_mode is None:
        # A whole-file `qc coverage` result newer than the input adds
        # its breadth to `inspect --detailed`; nothing is computed for it.
        if region:
            return {}
        path = coverage_path("exact", input_p, outdir, None)
        return existing_full_coverage(input_p, path, n_lengths, lengths)
    if coverage_mode not in ("exact", "quick"):
        return {}
    if region and coverage_mode == "exact":
        from wgsextract_cli.core.region_selection import normalized_region
        from wgsextract_cli.core.utils import UsageError

        try:
            # A previous release may have cached chr:pos as pos through contig end.
            region = normalized_region(region, lengths or None, brace_contigs=True)
        except ValueError as exc:
            raise UsageError(f"--region: {exc}") from exc
    path = coverage_path(coverage_mode, input_p, outdir, region)
    stem = str(Path(outdir, Path(input_p).name))
    if coverage_mode == "exact":
        return run_full_coverage(
            input_p,
            resolved_ref,
            path,
            region=region,
            # Whole-file results from older releases (samtools depth | awk).
            legacy_p=None if region else f"{stem}_bincvg.csv",
            n_lengths=n_lengths,
            contig_lengths=lengths,
        )
    return run_sampled_coverage(
        input_p, resolved_ref, idx_stats, path, region, n_lengths=n_lengths
    )


def coverage_path(
    coverage_mode: str | None, input_p: str, outdir: str, region: str | None
) -> str:
    stem = str(Path(outdir, Path(input_p).name)) + region_file_tag(region)
    if coverage_mode == "exact":
        return f"{stem}_coverage.tsv"
    return f"{stem}_samplecvg.json"


def coverage_status(params: QcCoverageParams) -> None:
    """Whether the whole-file reports ``--with-bins`` writes exist and are newer
    than the input, so a run would show them again instead of rescanning."""
    reports: dict[str, Path] = {}
    if params.input:
        from wgsextract_cli.core.config import output_directory as configured_outdir

        source = Path(params.input).expanduser()
        default_outdir = None if params.outdir else configured_outdir([str(source)])
        folder = (
            Path(params.outdir).expanduser()
            if params.outdir
            else (Path(default_outdir) if default_outdir else source.parent)
        )
        reports = {
            role: folder / f"{source.name}{suffix}"
            for role, suffix in (
                ("coverage", "_coverage.tsv"),
                ("coverage_bins", "_coverage_bins.tsv"),
            )
        }
    from wgsextract_cli.commands.qc.bins import bins_report_current

    current = (
        bool(reports)
        and is_fresh_output(str(reports["coverage"]), str(source))
        and bins_report_current(reports["coverage_bins"], str(source))
    )
    current_result().set_details(
        {"current": current, **{role: str(path) for role, path in reports.items()}}
    )
    human_output(
        "Coverage reports: "
        + ("current" if current else "not current")
        + "".join(f"\n  {path}" for path in reports.values())
    )


def run_coverage(params: QcCoverageParams, *, as_csv: bool = False) -> None:
    """Run coverage QC through the shared alignment reporting workflow."""
    runner.run_info(params, as_csv=as_csv)


def cmd_coverage(args: argparse.Namespace) -> None:
    """CLI handler of ``qc coverage``."""
    cli_handler(QcCoverageParams, run_coverage, as_csv="csv")(args)
