"""Text, TSV, CSV, and HTML renderers for ``wgsextract consensus compare``."""

from __future__ import annotations

import html
from pathlib import Path

from wgsextract_cli.core.builds import major_build_name

from .cfasta_compare_models import CfastaCompareSummary
from .segment_match import render_segment_painter_html


def _fmt_pct(value: float | None) -> str:
    return "-" if value is None else f"{value:.4f}%"


def write_cfasta_mismatches_tsv(dest: Path, summary: CfastaCompareSummary) -> None:
    """Write recorded discordant sites to a UTF-8 LF TSV."""
    with dest.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write("chrom\tpos\trsid\tkind\tfile1_call\tfile2_call\tcategory\n")
        for item in summary.mismatches:
            handle.write(
                f"{item.chrom}\t{item.pos}\t{item.rsid}\t{item.kind}\t"
                f"{item.file1_call}\t{item.file2_call}\t{item.category}\n"
            )


def render_cfasta_compare_text(
    summary: CfastaCompareSummary, *, show_snps: bool = True
) -> str:
    """Format the comparison summary as monospaced plain text."""
    mode_label = (
        "cFASTA vs cFASTA"
        if summary.mode == "cfasta_vs_cfasta"
        else "cFASTA vs Microarray RAW"
    )
    b1 = major_build_name(summary.file1.build) or summary.file1.build or "Unknown"
    b2 = major_build_name(summary.file2.build) or summary.file2.build or "Unknown"
    t = summary.totals
    lines = [
        f"*** CONSENSUS FASTA COMPARISON ({mode_label}) ***",
        f"File 1:      {summary.file1.filename} [{summary.file1.kind}] ({summary.file1.sample}, {b1})",
        f"File 2:      {summary.file2.filename} [{summary.file2.kind}] ({summary.file2.sample}, {b2})",
    ]
    if summary.region:
        lines.append(f"Region:      {summary.region}")
    lines += [
        f"Comparable:  {t.both_called:,} / {t.sites_evaluated:,} evaluated sites",
        f"Exact match: {t.exact_matches:,} ({_fmt_pct(t.matching_pct)})",
        f"Partial:     {t.partial_matches:,} | Mismatch: {t.mismatches:,} "
        f"(allele concordance: {_fmt_pct(t.allele_concordance_pct)})",
        f"One-sided:   file1 only {t.only_file1_called:,} | file2 only {t.only_file2_called:,} | both unread {t.both_unread:,}",
    ]
    if summary.mode == "cfasta_vs_cfasta":
        lines.append(
            f"Insertions:  {t.insertion_matches:,} matching | {t.insertion_mismatches:,} discordant"
        )
    elif t.non_snv_skipped:
        lines.append(f"Non-SNV:     {t.non_snv_skipped:,} skipped (indels/deletions)")
    if summary.segment_match is not None:
        sm = summary.segment_match
        build_part = f" [{sm.build}]" if sm.build else ""
        lines.append(
            f"Segments:    {sm.segment_count:,} shared segment(s){build_part} (>= {sm.min_cm:g} cM, >= {sm.min_snps:,} SNPs) "
            f"| Total: {sm.total_shared_cm:.2f} cM "
            f"(Full/IBD2: {sm.full_match_cm:.2f} cM, Half/IBD1: {sm.half_match_cm:.2f} cM) "
            f"| Largest: {sm.largest_segment_cm:.2f} cM"
        )
        if sm.segments_file:
            lines.append(f"Segments CSV: {sm.segments_file}")
    if summary.mismatches_file:
        trunc = " (truncated at limit)" if summary.mismatches_truncated else ""
        lines.append(
            f"Mismatches:  {summary.mismatches_file} ({len(summary.mismatches):,} rows{trunc})"
        )
    for w in summary.warnings:
        lines.append(f"Warning:     {w}")

    if not show_snps:
        return "\n".join(lines)

    lines += [
        "",
        f"Contigs ({len(summary.contigs)}):",
        (
            f"{'Contig':>10} {'Evaluated':>12} {'BothCall':>12} {'Exact':>12} "
            f"{'Match%':>10} {'Partial':>9} {'Mismatch':>9}"
        ),
    ]
    for row in (summary.totals, *summary.contigs):
        lines.append(
            f"{row.name[:10]:>10} "
            f"{row.sites_evaluated:>12,d} "
            f"{row.both_called:>12,d} "
            f"{row.exact_matches:>12,d} "
            f"{_fmt_pct(row.matching_pct):>10} "
            f"{row.partial_matches:>9,d} "
            f"{row.mismatches:>9,d}"
        )
    return "\n".join(lines)


def render_cfasta_compare_body_html(
    summary: CfastaCompareSummary, *, show_snps: bool = True
) -> str:
    """Render styled HTML sections for Result Card and standalone HTML report."""
    esc = html.escape
    mode_label = (
        "cFASTA vs cFASTA"
        if summary.mode == "cfasta_vs_cfasta"
        else "cFASTA vs Microarray RAW"
    )
    b1 = major_build_name(summary.file1.build) or summary.file1.build or "Unknown"
    b2 = major_build_name(summary.file2.build) or summary.file2.build or "Unknown"
    t = summary.totals
    meta_rows = [
        ("Mode", mode_label),
        ("File 1", f"{summary.file1.filename} ({summary.file1.kind}, {b1})"),
        ("File 2", f"{summary.file2.filename} ({summary.file2.kind}, {b2})"),
        ("Both called", f"{t.both_called:,} of {t.sites_evaluated:,}"),
        ("Exact concordance", f"{t.exact_matches:,} ({_fmt_pct(t.matching_pct)})"),
        (
            "Partial / Mismatch",
            f"{t.partial_matches:,} partial, {t.mismatches:,} mismatch "
            f"(allele concordance {_fmt_pct(t.allele_concordance_pct)})",
        ),
        (
            "One-sided / Unread",
            f"File 1 only: {t.only_file1_called:,} | File 2 only: {t.only_file2_called:,} | Both unread: {t.both_unread:,}",
        ),
    ]
    if summary.mismatches_file:
        meta_rows.append(
            (
                "Mismatches TSV",
                f"{summary.mismatches_file} ({len(summary.mismatches):,} rows)",
            )
        )

    meta_html = "".join(
        f"<tr><th>{esc(k)}</th><td>{esc(v)}</td></tr>" for k, v in meta_rows
    )
    rows_html = []
    for row in (summary.totals, *summary.contigs):
        cls = ' class="total-row"' if row.name == "all" else ""
        rows_html.append(
            f"<tr{cls}>"
            f"<td>{esc(row.name)}</td>"
            f"<td class='num'>{row.sites_evaluated:,}</td>"
            f"<td class='num'>{row.both_called:,}</td>"
            f"<td class='num'>{row.exact_matches:,}</td>"
            f"<td class='num'>{esc(_fmt_pct(row.matching_pct))}</td>"
            f"<td class='num'>{row.partial_matches:,}</td>"
            f"<td class='num'>{row.mismatches:,}</td>"
            "</tr>"
        )

    warn_html = ""
    if summary.warnings:
        items = "".join(f"<li>{esc(w)}</li>" for w in summary.warnings)
        warn_html = f'<div class="cfa-warn"><ul>{items}</ul></div>'

    segments_html = (
        render_segment_painter_html(summary.segment_match)
        if summary.segment_match is not None
        else ""
    )

    contig_table_html = (
        "<h3>Per-Contig Concordance</h3>"
        '<table class="cfa-table"><thead><tr>'
        "<th>Contig</th><th>Evaluated</th><th>Both Called</th><th>Exact</th>"
        "<th>Match %</th><th>Partial</th><th>Mismatch</th>"
        f"</tr></thead><tbody>{''.join(rows_html)}</tbody></table>"
        if show_snps
        else ""
    )

    return (
        '<section class="cfa-card">'
        f"<h2>Consensus FASTA Comparison — {esc(mode_label)}</h2>"
        f'<table class="cfa-meta"><tbody>{meta_html}</tbody></table>'
        f"{warn_html}"
        f"{segments_html}"
        f"{contig_table_html}"
        "</section>"
    )


def render_cfasta_compare_html(
    summary: CfastaCompareSummary, *, version: str, show_snps: bool = True
) -> str:
    """Wrap the body fragment in a self-contained offline HTML report."""
    esc = html.escape
    body = render_cfasta_compare_body_html(summary, show_snps=show_snps)
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>cFASTA Comparison — {esc(summary.file1.filename)} vs {esc(summary.file2.filename)}</title>
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; margin: 24px; color: #1b222c; background: #fafbfd; }}
  h2, h3 {{ margin: 0 0 12px; }}
  h3 {{ margin-top: 20px; }}
  table {{ border-collapse: collapse; width: 100%; background: #fff; border: 1px solid #d8dee6; }}
  th, td {{ padding: 6px 10px; border-bottom: 1px solid #e6ebf1; text-align: left; font-size: 13px; }}
  .cfa-meta th {{ width: 190px; color: #526071; background: #f4f7fa; }}
  .cfa-table thead th {{ background: #f4f7fa; font-weight: 600; }}
  .cfa-table td.num, .cfa-table th:not(:first-child) {{ text-align: right; font-variant-numeric: tabular-nums; }}
  .total-row td {{ font-weight: 600; background: #f7f9fc; }}
  .cfa-warn {{ margin: 12px 0; padding: 10px 14px; border-left: 4px solid #c2410c; background: #fff7ed; color: #7c2d12; }}
  footer {{ margin-top: 20px; font-size: 12px; color: #64748b; }}
</style>
</head>
<body>
{body}
<footer>Generated by WGS Extract CLI {esc(version)}</footer>
</body>
</html>
"""
