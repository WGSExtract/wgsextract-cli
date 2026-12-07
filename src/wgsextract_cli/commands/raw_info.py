"""``raw info``: inspect a diploid consensus FASTA (``.dfna`` / ``.dfna.gz``) file."""

from __future__ import annotations

import tempfile
from pathlib import Path

from wgsextract_cli import __version__
from wgsextract_cli.api._cli import cli_handler
from wgsextract_cli.api._specs.raw import RawInfoParams
from wgsextract_cli.commands.raw_consensus import _strip_raw_suffixes
from wgsextract_cli.core.atomic_output import publish_output_set
from wgsextract_cli.core.raw.dfasta_info import analyze_dfasta_file
from wgsextract_cli.core.raw.dfasta_info_render import (
    render_dfasta_info_body_html,
    render_dfasta_info_html,
    render_dfasta_info_text,
)
from wgsextract_cli.core.result_card import set_card_html
from wgsextract_cli.core.results import current_result, human_output
from wgsextract_cli.core.variant_files import verify_paths_exist


def run_raw_info(params: RawInfoParams) -> None:
    """Inspect a diploid consensus FASTA in fast or detailed mode."""
    result = current_result()
    input_path = Path(params.input).expanduser().absolute()
    verify_paths_exist({"--input": str(input_path)})

    summary = analyze_dfasta_file(
        input_path,
        detailed=params.detailed,
        ref=params.ref,
        verify_md5=params.verify_md5,
    )

    if summary.detailed and params.html:
        folder = (
            Path(params.outdir).expanduser().absolute()
            if params.outdir
            else input_path.parent
        )
        folder.mkdir(parents=True, exist_ok=True)
        stem = _strip_raw_suffixes(input_path)
        html_path = folder / f"{stem}_dfasta_info.html"
        with tempfile.TemporaryDirectory(
            dir=folder, prefix=".wgse_dfasta_info_"
        ) as work:
            staged_html = Path(work, html_path.name)
            staged_html.write_text(
                render_dfasta_info_html(summary, version=__version__),
                encoding="utf-8",
                newline="\n",
            )
            publish_output_set({staged_html: html_path})
        result.set_manifest_stem(folder / f"{stem}_dfasta_info")
        result.add_output(html_path, "dfasta_info_html", kind="html")

    for issue in summary.integrity_issues:
        result.warn("dfasta_integrity_issue", issue)

    result.set_details(summary.to_dict())
    metrics: dict[str, str | int | float | bool | None] = {
        "contig_count": summary.contig_count,
        "total_bases": summary.total_bases,
        "insertion_contig_count": summary.insertion_contig_count,
        "index_state": summary.index_state,
        "detailed": summary.detailed,
        "build": summary.build,
        "inferred_sex": summary.inferred_sex,
        "integrity_issues": len(summary.integrity_issues),
    }
    if summary.totals is not None:
        metrics.update(
            called_bases=summary.totals.called,
            unread_bases=summary.totals.unread,
            het_snvs=summary.totals.het_snv,
            het_dels=summary.totals.het_del,
            hom_dels=summary.totals.hom_del,
            insertions=summary.totals.insertions,
        )
    result.add_metrics(**metrics)
    set_card_html(result, render_dfasta_info_body_html(summary))
    human_output(render_dfasta_info_text(summary))


cmd_info = cli_handler(RawInfoParams, run_raw_info)
