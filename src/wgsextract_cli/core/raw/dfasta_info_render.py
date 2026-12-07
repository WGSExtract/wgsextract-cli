"""Text and HTML renderers for diploid consensus FASTA (``.dfna``) summaries."""

from __future__ import annotations

import html

from wgsextract_cli.core.builds import display_build

from .dfasta_info import DfastaInfoSummary


def _fmt_bytes(size: int) -> str:
    if size >= 1 << 30:
        return f"{size / (1 << 30):.2f} GiB"
    if size >= 1 << 20:
        return f"{size / (1 << 20):.2f} MiB"
    if size >= 1 << 10:
        return f"{size / (1 << 10):.1f} KiB"
    return f"{size:,} B"


def _fmt_pct(value: float | None) -> str:
    if value is None:
        return "-"
    return f"{value:.3f}%"


def _fmt_ploidy(value: float | None) -> str:
    if value is None:
        return "-"
    if abs(value - round(value)) < 1e-6:
        return str(int(round(value)))
    return f"{value:.2f}"


def _compression_label(summary: DfastaInfoSummary) -> str:
    if not summary.compressed:
        return "plain text"
    return "BGZF" if summary.is_bgzf_file else "gzip (non-BGZF)"


def _provenance_items(summary: DfastaInfoSummary) -> list[str]:
    parts: list[str] = []
    if summary.caller:
        parts.append(f"caller={summary.caller}")
    if summary.uncalled:
        parts.append(f"uncalled={summary.uncalled}")
    if summary.min_dp is not None:
        parts.append(f"min_dp={summary.min_dp}")
    if summary.min_gq is not None:
        parts.append(f"min_gq={summary.min_gq}")
    if summary.include_filtered:
        parts.append("include_filtered=true")
    if summary.region:
        parts.append(f"region={summary.region}")
    return parts


def render_dfasta_info_text(summary: DfastaInfoSummary) -> str:
    """Format a fast or detailed dFASTA summary as monospaced plain text."""
    build_label = display_build(summary.build) or summary.build or "Unknown"
    ref_text = (
        f"{build_label} ({summary.reference_code})"
        if summary.reference_code
        else build_label
    )
    lines = [
        "*** DIPLOID CONSENSUS FASTA (.dfna) SUMMARY ***",
        f"File:        {summary.filename} ({_fmt_bytes(summary.size_bytes)}, {_compression_label(summary)})",
        f"Index:       {summary.index_state}",
        f"Sample:      {summary.sample}",
        f"Reference:   {ref_text}",
    ]
    if summary.format_version:
        date_suffix = f" ({summary.assembly_date})" if summary.assembly_date else ""
        lines.append(f"Format:      {summary.format_version}{date_suffix}")
    prov = _provenance_items(summary)
    if prov:
        lines.append(f"Provenance:  {', '.join(prov)}")
    lines.append(
        f"Contigs:     {summary.contig_count:,} reference ({summary.total_bases:,} bp), "
        f"{summary.insertion_contig_count:,} insertion"
    )
    if summary.inferred_sex:
        lines.append(f"Sex:         {summary.inferred_sex}")

    if not summary.detailed or summary.totals is None:
        lines.append(
            "Run with --detailed for per-contig callability, heterozygosity, "
            "indel stats, sex inference, and HTML report."
        )
        return "\n".join(lines)

    if summary.integrity_issues:
        lines.append(f"Integrity:   {len(summary.integrity_issues)} issue(s) found")
        for issue in summary.integrity_issues[:10]:
            lines.append(f"  - {issue}")
    else:
        verified = " (M5 verified)" if summary.md5_verified else ""
        lines.append(f"Integrity:   OK{verified}")

    lines += [
        "",
        f"Contigs ({len(summary.contigs)}):",
        (
            f"{'Contig':>10} {'Length':>12} {'Called':>12} {'Called%':>9} "
            f"{'Het SNV':>10} {'Het%':>8} {'HetDel':>8} {'HomDel':>8} "
            f"{'Ins':>8} {'Ploidy':>6}"
        ),
    ]
    for row in (summary.totals, *summary.contigs):
        lines.append(
            f"{row.name[:10]:>10} "
            f"{row.length:>12,d} "
            f"{row.called:>12,d} "
            f"{_fmt_pct(row.called_pct):>9} "
            f"{row.het_snv:>10,d} "
            f"{_fmt_pct(row.het_pct):>8} "
            f"{row.het_del:>8,d} "
            f"{row.hom_del:>8,d} "
            f"{row.insertions:>8,d} "
            f"{_fmt_ploidy(row.ploidy):>6}"
        )

    non_zero = [(k, v) for k, v in summary.code_counts.items() if v > 0]
    if non_zero:
        lines += ["", "IUPAC code counts (base positions, case-folded):"]
        for offset in range(0, len(non_zero), 4):
            chunk = non_zero[offset : offset + 4]
            cells = "   ".join(f"{code:>2}: {count:>12,d}" for code, count in chunk)
            lines.append(f"  {cells}")

    return "\n".join(lines)


def render_dfasta_info_body_html(summary: DfastaInfoSummary) -> str:
    """Render styled HTML sections shared by Result Card and standalone report."""
    esc = html.escape
    build_label = display_build(summary.build) or summary.build or "Unknown"
    ref_text = (
        f"{build_label} ({summary.reference_code})"
        if summary.reference_code
        else build_label
    )
    meta_rows = [
        (
            "File",
            f"{summary.filename} ({_fmt_bytes(summary.size_bytes)}, {_compression_label(summary)})",
        ),
        ("Index", summary.index_state),
        ("Sample", summary.sample),
        ("Reference", ref_text),
    ]
    if summary.format_version:
        date_suffix = f" ({summary.assembly_date})" if summary.assembly_date else ""
        meta_rows.append(("Format", f"{summary.format_version}{date_suffix}"))
    prov = _provenance_items(summary)
    if prov:
        meta_rows.append(("Provenance", ", ".join(prov)))
    meta_rows.append(
        (
            "Contigs",
            f"{summary.contig_count:,} reference ({summary.total_bases:,} bp), "
            f"{summary.insertion_contig_count:,} insertion",
        )
    )
    if summary.inferred_sex:
        meta_rows.append(("Inferred Sex", summary.inferred_sex))
    if summary.detailed:
        if summary.integrity_issues:
            meta_rows.append(
                ("Integrity", f"{len(summary.integrity_issues)} issue(s) found")
            )
        else:
            meta_rows.append(
                ("Integrity", "OK (M5 verified)" if summary.md5_verified else "OK")
            )

    meta_html = "\n".join(
        f"<tr><th>{esc(label)}</th><td>{esc(value)}</td></tr>"
        for label, value in meta_rows
    )

    sections = [
        '<section class="dfna-card">',
        "<h2>Diploid Consensus FASTA (.dfna) Summary</h2>",
        f'<table class="dfna-meta"><tbody>{meta_html}</tbody></table>',
    ]

    if summary.integrity_issues:
        items = "".join(f"<li>{esc(msg)}</li>" for msg in summary.integrity_issues[:20])
        sections.append(f'<div class="dfna-warn"><ul>{items}</ul></div>')

    if summary.detailed and summary.totals is not None:
        rows_html = []
        for row in (summary.totals, *summary.contigs):
            cls = ' class="total-row"' if row.name == "all" else ""
            rows_html.append(
                f"<tr{cls}>"
                f"<td>{esc(row.name)}</td>"
                f"<td class='num'>{row.length:,}</td>"
                f"<td class='num'>{row.called:,}</td>"
                f"<td class='num'>{esc(_fmt_pct(row.called_pct))}</td>"
                f"<td class='num'>{row.het_snv:,}</td>"
                f"<td class='num'>{esc(_fmt_pct(row.het_pct))}</td>"
                f"<td class='num'>{row.het_del:,}</td>"
                f"<td class='num'>{row.hom_del:,}</td>"
                f"<td class='num'>{row.insertions:,}</td>"
                f"<td class='num'>{esc(_fmt_ploidy(row.ploidy))}</td>"
                "</tr>"
            )
        sections.append(
            "<h3>Contigs</h3>"
            '<table class="dfna-table"><thead><tr>'
            "<th>Contig</th><th>Length</th><th>Called</th><th>Called %</th>"
            "<th>Het SNV</th><th>Het %</th><th>Het Del</th><th>Hom Del</th>"
            "<th>Insertions</th><th>Ploidy</th>"
            f"</tr></thead><tbody>{''.join(rows_html)}</tbody></table>"
        )

    sections.append("</section>")
    return "\n".join(sections)


def render_dfasta_info_html(summary: DfastaInfoSummary, *, version: str) -> str:
    """Wrap the body fragment in a self-contained offline HTML report."""
    esc = html.escape
    body = render_dfasta_info_body_html(summary)
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>dFASTA Summary — {esc(summary.filename)}</title>
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; margin: 24px; color: #1b222c; background: #fafbfd; }}
  h2, h3 {{ margin: 0 0 12px; }}
  h3 {{ margin-top: 20px; }}
  table {{ border-collapse: collapse; width: 100%; background: #fff; border: 1px solid #d8dee6; }}
  th, td {{ padding: 6px 10px; border-bottom: 1px solid #e6ebf1; text-align: left; font-size: 13px; }}
  .dfna-meta th {{ width: 160px; color: #526071; background: #f4f7fa; }}
  .dfna-table thead th {{ background: #f4f7fa; font-weight: 600; }}
  .dfna-table td.num, .dfna-table th:not(:first-child) {{ text-align: right; font-variant-numeric: tabular-nums; }}
  .total-row td {{ font-weight: 600; background: #f7f9fc; }}
  .dfna-warn {{ margin: 12px 0; padding: 10px 14px; border-left: 4px solid #c2410c; background: #fff7ed; color: #7c2d12; }}
  footer {{ margin-top: 20px; font-size: 12px; color: #64748b; }}
</style>
</head>
<body>
{body}
<footer>Generated by WGS Extract CLI {esc(version)}</footer>
</body>
</html>
"""
