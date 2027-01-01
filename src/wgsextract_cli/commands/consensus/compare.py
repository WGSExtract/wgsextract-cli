"""``consensus compare``: compare two cFASTA files, a cFASTA vs RAW, or two RAW files."""

from __future__ import annotations

import tempfile
from pathlib import Path

from wgsextract_cli import __version__
from wgsextract_cli.api._cli import cli_handler
from wgsextract_cli.api._specs.consensus import ConsensusCompareParams
from wgsextract_cli.commands.consensus.cfasta import _strip_raw_suffixes
from wgsextract_cli.commands.microarray.compare import _template_roots
from wgsextract_cli.core.atomic_output import publish_output_set
from wgsextract_cli.core.microarray.raw_compare import RawCompareSummary
from wgsextract_cli.core.microarray.raw_compare_render import (
    render_raw_compare_body_html,
    render_raw_compare_html,
    render_raw_compare_text,
    write_mismatches_tsv,
)
from wgsextract_cli.core.raw.cfasta_compare import compare_cfasta_files
from wgsextract_cli.core.raw.cfasta_compare_render import (
    render_cfasta_compare_body_html,
    render_cfasta_compare_html,
    render_cfasta_compare_text,
    write_cfasta_mismatches_tsv,
)
from wgsextract_cli.core.raw.segment_match import write_segments_csv
from wgsextract_cli.core.ref_library.assets import resolve_reference_library
from wgsextract_cli.core.result_card import set_card_html
from wgsextract_cli.core.results import current_result, human_output
from wgsextract_cli.core.variant_files import verify_paths_exist


def run_raw_compare(params: ConsensusCompareParams) -> None:
    """Compare two files: cFASTA vs cFASTA, cFASTA vs RAW, or RAW vs RAW."""
    result = current_result()
    file1 = Path(params.input).expanduser().absolute()
    file2 = Path(params.input2).expanduser().absolute()
    verify_paths_exist({"--input": str(file1), "--input2": str(file2)})
    result.add_input(file2, "compare_input_2")

    reflib_raw = resolve_reference_library()
    reflib_path = Path(reflib_raw) if reflib_raw else None

    summary = compare_cfasta_files(
        file1,
        file2,
        region=params.region,
        max_mismatches=params.max_mismatches,
        min_cm=params.min_cm,
        min_snps=params.min_snps,
        prevent_hard_breaks=params.prevent_hard_breaks,
        include_segments=params.show_segments,
        reflib=reflib_path,
        template_roots=_template_roots(str(params.ref) if params.ref else None),
    )

    from wgsextract_cli.core.output_location import reports_dir_for

    folder = params.output_folder()
    report_dir = reports_dir_for(folder)
    report_dir.mkdir(parents=True, exist_ok=True)
    stem = f"{_strip_raw_suffixes(file1)}_vs_{_strip_raw_suffixes(file2)}"
    mismatches_path = report_dir / f"{stem}_mismatches.tsv"
    html_path = report_dir / f"{stem}_compare.html"

    if isinstance(summary, RawCompareSummary):
        segments_path = report_dir / f"{stem}_segments.csv"
        summary = summary.with_mismatches_file(mismatches_path.name)
        if summary.segment_match is not None:
            summary = summary.with_segments_file(segments_path.name)
        with tempfile.TemporaryDirectory(
            dir=report_dir, prefix=".wgse_compare_"
        ) as work:
            work_dir = Path(work)
            staged: dict[Path, Path] = {}
            if params.html:
                staged_html = work_dir / html_path.name
                staged_html.write_text(
                    render_raw_compare_html(
                        summary, version=__version__, show_snps=params.show_snps
                    ),
                    encoding="utf-8",
                    newline="\n",
                )
                staged[staged_html] = html_path
            if summary.segment_match is not None:
                staged_csv = work_dir / segments_path.name
                write_segments_csv(staged_csv, summary.segment_match)
                staged[staged_csv] = segments_path
            staged_tsv = work_dir / mismatches_path.name
            write_mismatches_tsv(staged_tsv, summary)
            staged[staged_tsv] = mismatches_path
            publish_output_set(
                staged,
                retire=(
                    *([] if params.html else [html_path]),
                    *([] if summary.segment_match is not None else [segments_path]),
                ),
            )

        result.set_manifest_stem(folder / f"{stem}_compare")
        result.add_output(mismatches_path, "raw_compare_mismatches", kind="tsv")
        if summary.segment_match is not None:
            result.add_output(segments_path, "raw_compare_segments", kind="csv")
        if params.html:
            result.add_output(html_path, "raw_compare_html", kind="html")

        if summary.liftover_note:
            result.warn("raw_compare_liftover", summary.liftover_note)
        if summary.build_mismatch:
            result.warn(
                "raw_compare_build_mismatch",
                f"Files use different reference builds ({summary.file1.build} vs "
                f"{summary.file2.build}); overlapping markers were matched by marker ID (rsID).",
            )
        if summary.sex_mismatch:
            result.warn(
                "raw_compare_sex_mismatch",
                f"Inferred biological sex differs between files ({summary.file1.inferred_sex} "
                f"vs {summary.file2.inferred_sex}).",
            )

        result.set_details(summary.to_dict())
        raw_metrics: dict[str, str | int | float | bool | None] = {
            "mode": "microarray_vs_microarray",
            "file1_snps": summary.file1.total_snps,
            "file2_snps": summary.file2.total_snps,
            "common_snps": summary.common_snps,
            "comparable_snps": summary.comparable_snps,
            "exact_matches": summary.exact_matches,
            "partial_matches": summary.partial_matches,
            "mixed_indels": summary.mixed_indels,
            "mismatches": summary.mismatches,
            "matching_pct": round(summary.matching_pct, 3)
            if summary.matching_pct is not None
            else None,
            "match_mode": summary.match_mode,
            "par_reconciled": summary.par_reconciled,
        }
        if summary.segment_match is not None:
            sm = summary.segment_match
            raw_metrics.update(
                {
                    "segment_count": sm.segment_count,
                    "shared_cm_total": round(sm.total_shared_cm, 2),
                    "shared_cm_full": round(sm.full_match_cm, 2),
                    "shared_cm_half": round(sm.half_match_cm, 2),
                    "largest_segment_cm": round(sm.largest_segment_cm, 2),
                }
            )
        result.add_metrics(**raw_metrics)
        set_card_html(
            result,
            render_raw_compare_body_html(summary, show_snps=params.show_snps),
        )
        human_output(render_raw_compare_text(summary, show_snps=params.show_snps))
        return

    segments_path = report_dir / f"{stem}_segments.csv"
    summary = summary.with_mismatches_file(mismatches_path.name)
    if summary.segment_match is not None:
        summary = summary.with_segments_file(segments_path.name)

    with tempfile.TemporaryDirectory(
        dir=report_dir, prefix=".wgse_cfasta_compare_"
    ) as work:
        work_dir = Path(work)
        staged = {}
        if params.html:
            staged_html = work_dir / html_path.name
            staged_html.write_text(
                render_cfasta_compare_html(
                    summary, version=__version__, show_snps=params.show_snps
                ),
                encoding="utf-8",
                newline="\n",
            )
            staged[staged_html] = html_path
        if summary.segment_match is not None:
            staged_csv = work_dir / segments_path.name
            write_segments_csv(staged_csv, summary.segment_match)
            staged[staged_csv] = segments_path
        staged_tsv = work_dir / mismatches_path.name
        write_cfasta_mismatches_tsv(staged_tsv, summary)
        staged[staged_tsv] = mismatches_path
        publish_output_set(
            staged,
            retire=(
                *([] if params.html else [html_path]),
                *([] if summary.segment_match is not None else [segments_path]),
            ),
        )

    result.set_manifest_stem(folder / f"{stem}_compare")
    result.add_output(mismatches_path, "cfasta_compare_mismatches", kind="tsv")
    if summary.segment_match is not None:
        result.add_output(segments_path, "cfasta_compare_segments", kind="csv")
    if params.html:
        result.add_output(html_path, "cfasta_compare_html", kind="html")

    for w in summary.warnings:
        result.warn("cfasta_compare_warning", w)

    totals = summary.totals
    result.set_details(summary.to_dict())
    metrics_kw: dict[str, str | int | float | bool | None] = {
        "mode": summary.mode,
        "sites_evaluated": totals.sites_evaluated,
        "both_called": totals.both_called,
        "exact_matches": totals.exact_matches,
        "partial_matches": totals.partial_matches,
        "mismatches": totals.mismatches,
        "matching_pct": round(totals.matching_pct, 4)
        if totals.matching_pct is not None
        else None,
        "insertion_matches": totals.insertion_matches,
        "insertion_mismatches": totals.insertion_mismatches,
    }
    if summary.segment_match is not None:
        sm = summary.segment_match
        metrics_kw.update(
            {
                "segment_count": sm.segment_count,
                "shared_cm_total": round(sm.total_shared_cm, 2),
                "shared_cm_full": round(sm.full_match_cm, 2),
                "shared_cm_half": round(sm.half_match_cm, 2),
                "largest_segment_cm": round(sm.largest_segment_cm, 2),
            }
        )
    result.add_metrics(**metrics_kw)
    set_card_html(
        result,
        render_cfasta_compare_body_html(summary, show_snps=params.show_snps),
    )
    human_output(render_cfasta_compare_text(summary, show_snps=params.show_snps))


cmd_compare = cli_handler(ConsensusCompareParams, run_raw_compare)
