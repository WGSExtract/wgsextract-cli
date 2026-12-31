"""cFASTA inspection for ``inspect``: consensus FASTA (``.cfa`` / ``.cfa.gz``)."""

from __future__ import annotations

import tempfile
from pathlib import Path

from wgsextract_cli import __version__
from wgsextract_cli.api._specs.inspect import InspectParams
from wgsextract_cli.commands.consensus.cfasta import _strip_raw_suffixes
from wgsextract_cli.core.atomic_output import publish_output_set
from wgsextract_cli.core.raw.cfasta_info import analyze_cfasta_file
from wgsextract_cli.core.raw.cfasta_info_render import (
    render_cfasta_info_body_html,
    render_cfasta_info_html,
    render_cfasta_info_text,
)
from wgsextract_cli.core.result_card import set_card_html
from wgsextract_cli.core.results import current_result, human_output
from wgsextract_cli.core.variant_files import verify_paths_exist


def run_raw_info(params: InspectParams) -> None:
    """Inspect a consensus FASTA in fast or detailed mode."""
    result = current_result()
    input_path = Path(params.input).expanduser().absolute()
    verify_paths_exist({"--input": str(input_path)})

    summary = analyze_cfasta_file(
        input_path,
        detailed=params.detailed,
        ref=params.ref,
        verify_md5=params.verify_md5,
    )

    if summary.detailed and params.html is not False:
        from wgsextract_cli.core.output_location import reports_dir_for

        folder = params.detailed_html_folder()
        report_dir = reports_dir_for(folder)
        report_dir.mkdir(parents=True, exist_ok=True)
        stem = _strip_raw_suffixes(input_path)
        tag = "hfasta_info" if summary.is_haploid else "cfasta_info"
        html_path = report_dir / f"{stem}_{tag}.html"
        with tempfile.TemporaryDirectory(
            dir=report_dir, prefix=f".wgse_{tag}_"
        ) as work:
            staged_html = Path(work, html_path.name)
            staged_html.write_text(
                render_cfasta_info_html(summary, version=__version__),
                encoding="utf-8",
                newline="\n",
            )
            publish_output_set({staged_html: html_path})
        result.set_manifest_stem(folder / f"{stem}_{tag}")
        result.add_output(html_path, f"{tag}_html", kind="html")

    warn_code = (
        "hfasta_integrity_issue" if summary.is_haploid else "cfasta_integrity_issue"
    )
    for issue in summary.integrity_issues:
        result.warn(warn_code, issue)

    result.set_details(summary.to_dict())
    metrics: dict[str, str | int | float | bool | None] = {
        "contig_count": summary.contig_count,
        "total_bases": summary.total_bases,
        "insertion_contig_count": summary.insertion_contig_count,
        "index_state": summary.index_state,
        "detailed": summary.detailed,
        "build": summary.build,
        "assembly_type": summary.assembly_type,
        "haploid": summary.is_haploid,
        "inferred_sex": summary.inferred_sex,
        "integrity_issues": len(summary.integrity_issues),
    }
    if summary.target:
        metrics["target"] = summary.target
    if summary.haplotype:
        metrics["haplotype"] = summary.haplotype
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
    set_card_html(result, render_cfasta_info_body_html(summary))
    human_output(render_cfasta_info_text(summary))
