"""``raw compare``: compare two ``.dfna`` files or a ``.dfna`` vs a microarray RAW file."""

from __future__ import annotations

import tempfile
from pathlib import Path

from wgsextract_cli import __version__
from wgsextract_cli.api._cli import cli_handler
from wgsextract_cli.api._specs.raw import RawCompareParams
from wgsextract_cli.commands.microarray_compare import _template_roots
from wgsextract_cli.commands.raw_consensus import _strip_raw_suffixes
from wgsextract_cli.core.atomic_output import publish_output_set
from wgsextract_cli.core.raw.dfasta_compare import compare_dfasta_files
from wgsextract_cli.core.raw.dfasta_compare_render import (
    render_dfasta_compare_body_html,
    render_dfasta_compare_html,
    render_dfasta_compare_text,
    write_dfasta_mismatches_tsv,
)
from wgsextract_cli.core.result_card import set_card_html
from wgsextract_cli.core.results import current_result, human_output
from wgsextract_cli.core.variant_files import verify_paths_exist


def run_raw_compare(params: RawCompareParams) -> None:
    """Compare two ``.dfna`` files, or a ``.dfna`` file and a microarray RAW file."""
    result = current_result()
    file1 = Path(params.input).expanduser().absolute()
    file2 = Path(params.input2).expanduser().absolute()
    verify_paths_exist({"--input": str(file1), "--input2": str(file2)})
    result.add_input(file2, "compare_input_2")

    summary = compare_dfasta_files(
        file1,
        file2,
        region=params.region,
        max_mismatches=params.max_mismatches,
        template_roots=_template_roots(str(params.ref) if params.ref else None),
    )

    folder = (
        Path(params.outdir).expanduser().absolute() if params.outdir else file1.parent
    )
    folder.mkdir(parents=True, exist_ok=True)
    stem = f"{_strip_raw_suffixes(file1)}_vs_{_strip_raw_suffixes(file2)}"
    mismatches_path = folder / f"{stem}_mismatches.tsv"
    html_path = folder / f"{stem}_compare.html"
    summary = summary.with_mismatches_file(mismatches_path.name)

    with tempfile.TemporaryDirectory(
        dir=folder, prefix=".wgse_dfasta_compare_"
    ) as work:
        work_dir = Path(work)
        staged: dict[Path, Path] = {}
        if params.html:
            staged_html = work_dir / html_path.name
            staged_html.write_text(
                render_dfasta_compare_html(summary, version=__version__),
                encoding="utf-8",
                newline="\n",
            )
            staged[staged_html] = html_path
        staged_tsv = work_dir / mismatches_path.name
        write_dfasta_mismatches_tsv(staged_tsv, summary)
        staged[staged_tsv] = mismatches_path
        publish_output_set(staged, retire=() if params.html else (html_path,))

    result.set_manifest_stem(folder / f"{stem}_compare")
    result.add_output(mismatches_path, "dfasta_compare_mismatches", kind="tsv")
    if params.html:
        result.add_output(html_path, "dfasta_compare_html", kind="html")

    for w in summary.warnings:
        result.warn("dfasta_compare_warning", w)

    totals = summary.totals
    result.set_details(summary.to_dict())
    result.add_metrics(
        mode=summary.mode,
        sites_evaluated=totals.sites_evaluated,
        both_called=totals.both_called,
        exact_matches=totals.exact_matches,
        partial_matches=totals.partial_matches,
        mismatches=totals.mismatches,
        matching_pct=round(totals.matching_pct, 4)
        if totals.matching_pct is not None
        else None,
        insertion_matches=totals.insertion_matches,
        insertion_mismatches=totals.insertion_mismatches,
    )
    set_card_html(result, render_dfasta_compare_body_html(summary))
    human_output(render_dfasta_compare_text(summary))


cmd_compare = cli_handler(RawCompareParams, run_raw_compare)
