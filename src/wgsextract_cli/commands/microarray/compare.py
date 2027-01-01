"""``microarray compare``: compare two consumer microarray RAW genotype files."""

from __future__ import annotations

import tempfile
from pathlib import Path

from wgsextract_cli import __version__
from wgsextract_cli.api._cli import cli_handler
from wgsextract_cli.api._specs.microarray import MicroarrayCompareParams
from wgsextract_cli.core.atomic_output import publish_output_set
from wgsextract_cli.core.microarray.raw_compare import compare_raw_files
from wgsextract_cli.core.microarray.raw_compare_render import (
    render_raw_compare_body_html,
    render_raw_compare_html,
    render_raw_compare_text,
    write_mismatches_tsv,
)
from wgsextract_cli.core.microarray.raw_parse import raw_stem
from wgsextract_cli.core.microarray.templates import (
    _PACKAGED_TEMPLATES,
    _resolve_templates_roots,
)
from wgsextract_cli.core.raw.segment_match import write_segments_csv
from wgsextract_cli.core.ref_library.assets import resolve_reference_library
from wgsextract_cli.core.result_card import set_card_html
from wgsextract_cli.core.results import current_result, human_output
from wgsextract_cli.core.variant_files import verify_paths_exist


def _template_roots(ref: str | None) -> list[str]:
    ref_path = Path(ref).expanduser() if ref else None
    searches = [
        str(ref_path.parent if ref_path.is_file() else ref_path) if ref_path else None,
        resolve_reference_library(),
        str(_PACKAGED_TEMPLATES),
    ]
    roots: list[str] = []
    for base in searches:
        if not base:
            continue
        for root in _resolve_templates_roots(base):
            if root not in roots:
                roots.append(root)
    return roots


def run_microarray_compare(params: MicroarrayCompareParams) -> None:
    result = current_result()
    file1 = str(params.input)
    file2 = str(params.input2)
    verify_paths_exist({"--input": file1, "--input2": file2})
    result.add_input(Path(file2).expanduser().absolute(), "raw_file_2")

    reflib_raw = resolve_reference_library()
    reflib_path = Path(reflib_raw) if reflib_raw else None

    summary = compare_raw_files(
        file1,
        file2,
        template_roots=_template_roots(str(params.ref) if params.ref else None),
        reflib=reflib_path,
    )

    from wgsextract_cli.core.output_location import reports_dir_for

    folder = params.output_folder().expanduser().absolute()
    report_dir = reports_dir_for(folder)
    report_dir.mkdir(parents=True, exist_ok=True)
    stem = f"{raw_stem(Path(file1))}_vs_{raw_stem(Path(file2))}"
    mismatches_path = report_dir / f"{stem}_mismatches.tsv"
    segments_path = report_dir / f"{stem}_segments.csv"
    html_path = report_dir / f"{stem}_compare.html"

    summary = summary.with_mismatches_file(mismatches_path.name)
    if summary.segment_match is not None:
        summary = summary.with_segments_file(segments_path.name)

    with tempfile.TemporaryDirectory(
        dir=report_dir, prefix=".wgse_raw_compare_"
    ) as work:
        work_dir = Path(work)
        staged_map: dict[Path, Path] = {}
        if params.html:
            staged_html = work_dir / html_path.name
            staged_html.write_text(
                render_raw_compare_html(summary, version=__version__),
                encoding="utf-8",
                newline="\n",
            )
            staged_map[staged_html] = html_path
        if summary.segment_match is not None:
            staged_csv = work_dir / segments_path.name
            write_segments_csv(staged_csv, summary.segment_match)
            staged_map[staged_csv] = segments_path
        # List the always-written mismatches TSV last so publish_output_set locks
        # on the same primary file under both --html and --no-html.
        staged_tsv = work_dir / mismatches_path.name
        write_mismatches_tsv(staged_tsv, summary)
        staged_map[staged_tsv] = mismatches_path
        publish_output_set(
            staged_map,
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
    set_card_html(result, render_raw_compare_body_html(summary))
    human_output(render_raw_compare_text(summary))


run = cli_handler(MicroarrayCompareParams, run_microarray_compare)
