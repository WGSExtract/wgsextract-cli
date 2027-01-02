"""Text, TSV, and HTML renderers for microarray RAW file comparison reports."""

from __future__ import annotations

import html
from pathlib import Path

from wgsextract_cli.core.builds import major_build_name
from wgsextract_cli.core.microarray.raw_compare import RawCompareSummary, RawFileStats
from wgsextract_cli.core.raw.segment_match import render_segment_painter_html


def _fmt_pct(
    value: float | None, *, count: int | None = None, total: int | None = None
) -> str:
    if value is None:
        return "-"
    if count is not None and total is not None and 0 < count < total:
        if value >= 99.995:
            return ">99.99%"
        if value < 0.005:
            return "<0.01%"
    return f"{value:.2f}%"


_KNOWN_SEX_LABELS: dict[str, str] = {
    "Female": "Female",
    "Male": "Male",
    "Female (XX)": "Female (XX)",
    "Male (XY)": "Male (XY)",
    "XX": "XX",
    "XY": "XY",
    "Indeterminate": "Indeterminate",
    "Unknown": "Unknown",
}


def _file_descriptor(stats: RawFileStats) -> str:
    build = major_build_name(stats.build) or stats.build or "Unknown"
    parts = [stats.vendor_version, build]
    if stats.inferred_sex:
        parts.append(_KNOWN_SEX_LABELS.get(stats.inferred_sex, "Unknown"))
    return " | ".join(parts)


def _par_note(summary: RawCompareSummary) -> str | None:
    if summary.file1.par_probes == 0 and summary.file2.par_probes == 0:
        return None
    enc = {
        "explicit": "explicit XY/25",
        "lumped_in_x": "lumped in X",
        "mixed": "explicit XY/25 + X",
        "none": "none",
    }
    e1 = enc.get(summary.file1.par_encoding, summary.file1.par_encoding)
    e2 = enc.get(summary.file2.par_encoding, summary.file2.par_encoding)
    return (
        f"XY PAR evaluated separately as diploid XY "
        f"(File 1: {summary.file1.par_probes:,} [{e1}], "
        f"File 2: {summary.file2.par_probes:,} [{e2}])"
    )


def render_raw_compare_text(
    summary: RawCompareSummary, *, show_snps: bool = True
) -> str:
    """Render a monospaced comparison report modeled on the RAW DNA comparison layout."""
    lines = [
        "RAW DNA FILE COMPARISON REPORT",
        "==============================",
        "",
        f"Compared on: {summary.compared_on}",
        f"File 1: {summary.file1.filename} ({_file_descriptor(summary.file1)})",
        f"File 2: {summary.file2.filename} ({_file_descriptor(summary.file2)})",
    ]
    if par := _par_note(summary):
        lines.append(f"PAR handling: {par}")
    if summary.liftover_note:
        lines.append(f"Liftover: {summary.liftover_note}")
    if summary.build_mismatch:
        lines.append(
            "Match mode: Marker ID (rsID) fallback — files use different reference builds"
        )
    if summary.strand_normalized > 0:
        lines.append(
            f"Strand quirks normalized before comparison: {summary.strand_normalized:,}"
        )

    lines += [
        "",
        "SUMMARY",
        "-------",
        f"Result: {summary.verdict}",
        "",
        f"{'Common comparable SNPs:':<28} {summary.comparable_snps:>12,}",
        f"{'Exact genotype matches:':<28} {summary.exact_matches:>12,}",
        f"{'Partial matches:':<28} {summary.partial_matches:>12,}",
    ]
    if summary.mixed_indels > 0:
        lines.append(f"{'Mixed InDel/SNV:':<28} {summary.mixed_indels:>12,}")
    lines += [
        f"{'Mismatches:':<28} {summary.mismatches:>12,}",
        f"{'Matching:':<28} {_fmt_pct(summary.matching_pct, count=summary.exact_matches, total=summary.comparable_snps):>12}",
        "",
        f"{'FILE STATISTICS':<28} {'File 1':>12} {'File 2':>14}",
        "---------------",
        f"{'SNPs:':<28} {summary.file1.total_snps:>12,} {summary.file2.total_snps:>14,}",
        f"{'No-calls:':<28} {summary.file1.nocalls:>12,} {summary.file2.nocalls:>14,}",
        "",
        "OVERLAP",
        "-------",
        f"{'Common SNPs:':<28} {summary.common_snps:>12,}",
        f"{'Only in:':<28} {summary.only_in_file1:>12,} {summary.only_in_file2:>14,}",
        f"{'Coverage of:':<28} {summary.coverage_file1_pct:>11.2f}% {summary.coverage_file2_pct:>13.2f}%",
        "",
        "GENOTYPE MATCHING",
        "-----------------",
        (
            f"{'Exact matches:':<18} {summary.exact_matches:>10,} / "
            f"{summary.comparable_snps:>10,} = "
            f"{_fmt_pct(summary.matching_pct, count=summary.exact_matches, total=summary.comparable_snps):>7}"
        ),
        (
            f"{'Partial matches:':<18} {summary.partial_matches:>10,} / "
            f"{summary.comparable_snps:>10,} = "
            f"{_fmt_pct(summary.partial_pct, count=summary.partial_matches, total=summary.comparable_snps):>7}"
        ),
    ]
    if summary.mixed_indels > 0:
        lines.append(
            f"{'Mixed InDel/SNV:':<18} {summary.mixed_indels:>10,} / "
            f"{summary.comparable_snps:>10,} = "
            f"{_fmt_pct(summary.mixed_indel_pct, count=summary.mixed_indels, total=summary.comparable_snps):>7}"
        )
    lines.append(
        f"{'Mismatches:':<18} {summary.mismatches:>10,} / "
        f"{summary.comparable_snps:>10,} = "
        f"{_fmt_pct(summary.mismatch_pct, count=summary.mismatches, total=summary.comparable_snps):>7}"
    )

    if summary.segment_match is not None:
        sm = summary.segment_match
        build_part = f" [{sm.build}]" if sm.build else ""
        lines += [
            "",
            "SHARED DNA SEGMENTS",
            "-------------------",
            (
                f"Segments:    {sm.segment_count:,} shared segment(s){build_part} (>= {sm.min_cm:g} cM, >= {sm.min_snps:,} SNPs) "
                f"| Total: {sm.total_shared_cm:.2f} cM "
                f"(Full/IBD2: {sm.full_match_cm:.2f} cM, Half/IBD1: {sm.half_match_cm:.2f} cM) "
                f"| Largest: {sm.largest_segment_cm:.2f} cM"
            ),
        ]
        if sm.segments_file:
            lines.append(f"Segments CSV: {sm.segments_file}")

    if not show_snps:
        return "\n".join(lines)

    show_mixed = summary.mixed_indels > 0
    lines += [
        "",
        "CHROMOSOME SUMMARY",
        "------------------",
        (
            f"{'Chr':<6} {'Compared':>10} {'Exact':>10} {'Partial':>9} {'Mixed':>8} "
            f"{'Mismatch':>10} {'Matching':>10}  {'Ploidy'}"
            if show_mixed
            else f"{'Chr':<6} {'Compared':>10} {'Exact':>10} {'Partial':>9} "
            f"{'Mismatch':>10} {'Matching':>10}  {'Ploidy'}"
        ),
    ]
    for row in summary.chromosomes:
        mixed_cell = f" {row.mixed_indel:>8,}" if show_mixed else ""
        lines.append(
            f"{row.chrom:<6} {row.compared:>10,} {row.exact:>10,} "
            f"{row.partial:>9,}{mixed_cell} {row.mismatch:>10,} "
            f"{_fmt_pct(row.matching_pct, count=row.exact, total=row.compared):>10}  {row.ploidy_mode}"
        )

    lines += [
        "",
        "IDENTICAL GENOTYPE DISTRIBUTION",
        "-------------------------------",
    ]
    if not summary.identical_distribution:
        lines.append("(none)")
    else:
        for offset in range(0, len(summary.identical_distribution), 2):
            pair = summary.identical_distribution[offset : offset + 2]
            cells = "    ".join(
                f"{item.genotype + ':':<5} {item.count:>10,}" for item in pair
            )
            lines.append(cells)

    total_records = summary.mismatches_count
    lines += [
        "",
        "MISMATCHED SNPs",
        "---------------",
    ]
    if total_records == 0:
        lines.append("None (0 mismatched SNPs).")
    elif summary.mismatches_truncated:
        lines.append(
            f"{total_records:,} mismatched SNPs; report limited to {len(summary.mismatch_records):,} rows."
        )
        if summary.mismatches_file:
            lines.append(
                f"Limited mismatches table saved to: {summary.mismatches_file}"
            )
    elif total_records < summary.inline_mismatch_limit:
        lines.append(
            f"{'SNP ID':<18} {'Chr':<5} {'Position':<12} {'File 1':<8} {'File 2':<8} Notes"
        )
        for rec in summary.mismatch_records:
            lines.append(
                f"{rec.rsid:<18} {rec.chrom:<5} {rec.pos:<12} "
                f"{rec.file1_gt:<8} {rec.file2_gt:<8} {rec.notes}"
            )
        if summary.mismatches_file:
            lines.append("")
            lines.append(f"Full mismatches table saved to: {summary.mismatches_file}")
    else:
        target = summary.mismatches_file or "mismatches TSV"
        lines.append(
            f"{total_records:,} mismatched SNPs (>= {summary.inline_mismatch_limit}); "
            f"omitted from inline report and written to {target}."
        )
    return "\n".join(lines)


def write_mismatches_tsv(path: Path, summary: RawCompareSummary) -> None:
    """Write all mismatched and mixed-indel SNPs to a tab-separated file."""
    lines = ["rsid\tchrom\tposition\tfile1\tfile2\tcategory\tnotes\n"]
    for rec in summary.mismatch_records:
        lines.append(
            f"{rec.rsid}\t{rec.chrom}\t{rec.pos}\t{rec.file1_gt}\t"
            f"{rec.file2_gt}\t{rec.category}\t{rec.notes}\n"
        )
    path.write_text("".join(lines), encoding="utf-8", newline="\n")


def render_raw_compare_body_html(
    summary: RawCompareSummary, *, show_snps: bool = True
) -> str:
    """Render styled HTML sections shared by the GUI Result Card and standalone report."""
    esc = html.escape
    meta_rows = [
        ("Compared on", summary.compared_on),
        (
            "File 1",
            f"{summary.file1.filename} ({_file_descriptor(summary.file1)}; MD5: {summary.file1.md5})",
        ),
        (
            "File 2",
            f"{summary.file2.filename} ({_file_descriptor(summary.file2)}; MD5: {summary.file2.md5})",
        ),
        ("Result", summary.verdict),
        (
            "Matching",
            f"{_fmt_pct(summary.matching_pct, count=summary.exact_matches, total=summary.comparable_snps)} "
            f"({summary.exact_matches:,} / {summary.comparable_snps:,} comparable SNPs)",
        ),
    ]
    if par := _par_note(summary):
        meta_rows.append(("XY PAR Handling", par))
    if summary.liftover_note:
        meta_rows.append(("Liftover", summary.liftover_note))
    if summary.build_mismatch:
        meta_rows.append(
            ("Match Mode", "Marker ID (rsID) fallback — differing reference builds")
        )
    if summary.strand_normalized > 0:
        meta_rows.append(("Strand Quirks Normalized", f"{summary.strand_normalized:,}"))
    meta_html = "".join(
        f"<tr><th>{esc(label)}</th><td>{esc(value)}</td></tr>"
        for label, value in meta_rows
    )

    stats_html = (
        '<table class="data-table">'
        '<thead><tr><th>Metric</th><th class="num">File 1</th><th class="num">File 2</th></tr></thead>'
        "<tbody>"
        f'<tr><td>Total SNPs</td><td class="num">{summary.file1.total_snps:,}</td><td class="num">{summary.file2.total_snps:,}</td></tr>'
        f'<tr><td>No-calls</td><td class="num">{summary.file1.nocalls:,}</td><td class="num">{summary.file2.nocalls:,}</td></tr>'
        f'<tr><td>Common SNPs</td><td colspan="2" style="text-align:center;font-variant-numeric:tabular-nums">{summary.common_snps:,}</td></tr>'
        f'<tr><td>Only in file</td><td class="num">{summary.only_in_file1:,}</td><td class="num">{summary.only_in_file2:,}</td></tr>'
        f'<tr><td>Overlap coverage</td><td class="num">{summary.coverage_file1_pct:.2f}%</td><td class="num">{summary.coverage_file2_pct:.2f}%</td></tr>'
        "</tbody></table>"
    )

    match_rows = [
        ("Exact matches", summary.exact_matches, summary.matching_pct),
        ("Partial matches", summary.partial_matches, summary.partial_pct),
    ]
    if summary.mixed_indels > 0:
        match_rows.append(
            ("Mixed InDel/SNV", summary.mixed_indels, summary.mixed_indel_pct)
        )
    match_rows.append(("Mismatches", summary.mismatches, summary.mismatch_pct))
    match_html = "".join(
        f"<tr><td>{esc(label)}</td>"
        f'<td class="num">{count:,}</td>'
        f'<td class="num">{summary.comparable_snps:,}</td>'
        f'<td class="num">{esc(_fmt_pct(pct, count=count, total=summary.comparable_snps))}</td></tr>'
        for label, count, pct in match_rows
    )

    show_mixed = summary.mixed_indels > 0
    mixed_th = '<th class="num">Mixed</th>' if show_mixed else ""
    chrom_rows = [
        (
            '<tr class="total-row">'
            "<td>all</td>"
            f'<td class="num">{summary.comparable_snps:,}</td>'
            f'<td class="num">{summary.exact_matches:,}</td>'
            f'<td class="num">{summary.partial_matches:,}</td>'
            + (f'<td class="num">{summary.mixed_indels:,}</td>' if show_mixed else "")
            + f'<td class="num">{summary.mismatches:,}</td>'
            f'<td class="num">{esc(_fmt_pct(summary.matching_pct, count=summary.exact_matches, total=summary.comparable_snps))}</td>'
            "<td>-</td>"
            "</tr>"
        )
    ]
    for row in summary.chromosomes:
        chrom_rows.append(
            "<tr>"
            f"<td>{esc(row.chrom)}</td>"
            f'<td class="num">{row.compared:,}</td>'
            f'<td class="num">{row.exact:,}</td>'
            f'<td class="num">{row.partial:,}</td>'
            + (f'<td class="num">{row.mixed_indel:,}</td>' if show_mixed else "")
            + f'<td class="num">{row.mismatch:,}</td>'
            f'<td class="num">{esc(_fmt_pct(row.matching_pct, count=row.exact, total=row.compared))}</td>'
            f"<td>{esc(row.ploidy_mode)}</td>"
            "</tr>"
        )

    dist_rows: list[str] = []
    for offset in range(0, len(summary.identical_distribution), 2):
        pair = summary.identical_distribution[offset : offset + 2]
        cells: list[str] = []
        for item in pair:
            cells.append(
                f'<td class="allele-code"><code>{esc(item.genotype)}</code></td>'
                f'<td class="num">{item.count:,}</td>'
            )
        for _ in range(2 - len(pair)):
            cells.append("<td></td><td></td>")
        dist_rows.append(f"<tr>{''.join(cells)}</tr>")

    total_records = summary.mismatches_count
    if total_records == 0:
        mismatch_body = '<p class="muted-note">No mismatched SNPs.</p>'
    elif summary.mismatches_truncated:
        mismatch_body = (
            f'<p class="muted-note">{total_records:,} mismatched SNPs; report limited to '
            f"{len(summary.mismatch_records):,} rows.</p>"
        )
        if summary.mismatches_file:
            mismatch_body += f'<p class="muted-note">Limited table written to <code>{esc(summary.mismatches_file)}</code>.</p>'
    elif total_records < summary.inline_mismatch_limit:
        mm_rows = "".join(
            "<tr>"
            f"<td><code>{esc(rec.rsid)}</code></td>"
            f"<td>{esc(rec.chrom)}</td>"
            f'<td class="num">{rec.pos:,}</td>'
            f'<td class="allele-code"><code>{esc(rec.file1_gt)}</code></td>'
            f'<td class="allele-code"><code>{esc(rec.file2_gt)}</code></td>'
            f"<td>{esc(rec.notes)}</td>"
            "</tr>"
            for rec in summary.mismatch_records
        )
        file_note = (
            f'<p class="muted-note">Full table also written to <code>{esc(summary.mismatches_file)}</code>.</p>'
            if summary.mismatches_file
            else ""
        )
        mismatch_body = (
            file_note + '<div class="table-wrap"><table class="data-table">'
            "<thead><tr>"
            '<th>SNP ID</th><th>Chr</th><th class="num">Position</th>'
            "<th>File 1</th><th>File 2</th><th>Notes</th>"
            "</tr></thead>"
            f"<tbody>{mm_rows}</tbody></table></div>"
        )
    else:
        target = summary.mismatches_file or "mismatches TSV"
        mismatch_body = (
            f'<p class="muted-note">{total_records:,} mismatched SNPs '
            f"(&ge; {summary.inline_mismatch_limit}); omitted from inline report and "
            f"written to <code>{esc(target)}</code>.</p>"
        )

    segments_section = (
        f'<section class="raw-info-section">{render_segment_painter_html(summary.segment_match)}</section>'
        if summary.segment_match is not None
        else ""
    )

    dist_tbody = "".join(dist_rows) or '<tr><td colspan="4">None</td></tr>'
    snp_sections = (
        '<section class="raw-info-section">'
        "<h2>Genotype Matching</h2>"
        '<div class="table-wrap"><table class="data-table">'
        '<thead><tr><th>Category</th><th class="num">Count</th><th class="num">Comparable</th><th class="num">Percent</th></tr></thead>'
        f"<tbody>{match_html}</tbody></table></div>"
        "</section>"
        '<section class="raw-info-section">'
        f"<h2>Chromosome Summary ({len(summary.chromosomes)})</h2>"
        '<div class="table-wrap"><table class="data-table">'
        "<thead><tr>"
        '<th>Chr</th><th class="num">Compared</th><th class="num">Exact</th>'
        f'<th class="num">Partial</th>{mixed_th}<th class="num">Mismatch</th>'
        '<th class="num">Matching</th><th>Ploidy</th>'
        "</tr></thead>"
        f"<tbody>{''.join(chrom_rows)}</tbody></table></div>"
        "</section>"
        '<section class="raw-info-section">'
        "<h2>Identical Genotype Distribution</h2>"
        '<div class="table-wrap"><table class="data-table allele-grid">'
        '<thead><tr><th>Genotype</th><th class="num">Count</th><th>Genotype</th><th class="num">Count</th></tr></thead>'
        f"<tbody>{dist_tbody}</tbody></table></div>"
        "</section>"
        '<section class="raw-info-section">'
        f"<h2>Mismatched SNPs ({total_records:,})</h2>"
        f"{mismatch_body}"
        "</section>"
        if show_snps
        else ""
    )

    return (
        '<section class="raw-info-section">'
        "<h2>RAW DNA File Comparison Summary</h2>"
        f'<table class="facts raw-summary-facts">{meta_html}</table>'
        "</section>"
        '<section class="raw-info-section">'
        "<h2>File Statistics &amp; Overlap</h2>"
        f'<div class="table-wrap">{stats_html}</div>'
        "</section>"
        f"{segments_section}"
        f"{snp_sections}"
    )


def write_raw_compare_html(
    path: Path,
    summary: RawCompareSummary,
    *,
    version: str,
    show_snps: bool = True,
) -> None:
    """Write the standalone HTML comparison report to ``path``."""
    path.write_text(
        render_raw_compare_html(summary, version=version, show_snps=show_snps),
        encoding="utf-8",
        newline="\n",
    )


def render_raw_compare_html(
    summary: RawCompareSummary, *, version: str, show_snps: bool = True
) -> str:
    """Render a standalone self-contained HTML comparison report."""
    esc = html.escape
    body = render_raw_compare_body_html(summary, show_snps=show_snps)
    title = f"{summary.file1.filename} vs {summary.file2.filename}"
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'">
<meta name="color-scheme" content="light dark">
<meta name="generator" content="wgsextract {esc(version)}">
<title>{esc(title)} · Microarray RAW Compare · WGS Extract</title>
<style>
:root {{
  --bg: #f4f5f7; --card: #ffffff; --ink: #1d2330; --muted: #5d6677;
  --line: #dde1e8; --accent: #2457a6; --code-bg: #f6f7f9; --row-alt: #f8f9fb;
  --total-bg: #eef3fb;
}}
@media (prefers-color-scheme: dark) {{
  :root {{
    --bg: #14171c; --card: #1d2128; --ink: #e6e9ef; --muted: #9aa3b2;
    --line: #333a45; --accent: #7aa7f0; --code-bg: #171a20; --row-alt: #222730;
    --total-bg: #222d40;
  }}
}}
* {{ box-sizing: border-box; }}
body {{
  margin: 0; padding: 24px 16px; background: var(--bg); color: var(--ink);
  font: 14px/1.5 -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif;
}}
main {{
  max-width: 1040px; margin: 0 auto; background: var(--card);
  border: 1px solid var(--line); border-radius: 10px; overflow: hidden;
}}
header {{
  display: flex; align-items: baseline; justify-content: space-between; gap: 12px;
  padding: 16px 20px; border-bottom: 3px solid var(--accent);
}}
.brand {{ font-weight: 600; color: var(--accent); letter-spacing: .02em; }}
h1 {{ margin: 2px 0 0; font-size: 20px; font-weight: 600; }}
.content {{ padding: 4px 20px 20px; }}
h2 {{ font-size: 13px; text-transform: uppercase; letter-spacing: .06em; color: var(--muted); margin: 20px 0 8px; }}
h3 {{ font-size: 13px; text-transform: uppercase; letter-spacing: .06em; color: var(--muted); margin: 20px 0 8px; }}
.muted-note {{ margin: 0 0 8px; font-size: 12px; color: var(--muted); }}
table {{ border-collapse: collapse; width: 100%; }}
.facts th, .facts td, .cfa-meta th, .cfa-meta td {{ text-align: left; vertical-align: top; padding: 4px 0; border-bottom: 1px solid var(--line); }}
.facts th, .cfa-meta th {{ font-weight: 500; color: var(--muted); width: 20em; padding-right: 12px; }}
.table-wrap {{ overflow-x: auto; }}
.data-table, .cfa-table {{ font-size: 13px; }}
.data-table th, .data-table td, .cfa-table th, .cfa-table td {{
  padding: 5px 8px; border-bottom: 1px solid var(--line); text-align: left; white-space: nowrap;
}}
.data-table th, .cfa-table th {{
  font-weight: 600; color: var(--muted); background: var(--code-bg); position: sticky; top: 0;
}}
.data-table tbody tr:nth-child(even), .cfa-table tbody tr:nth-child(even) {{ background: var(--row-alt); }}
.data-table tbody tr.total-row, .cfa-table tbody tr.total-row {{ background: var(--total-bg); font-weight: 600; }}
.num {{ text-align: right !important; font-variant-numeric: tabular-nums; }}
.allele-code code, td code {{
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-weight: 600; background: var(--code-bg); padding: 1px 5px; border-radius: 4px;
}}
.allele-grid td:nth-child(2n):not(:last-child),
.allele-grid th:nth-child(2n):not(:last-child) {{
  border-right: 1px solid var(--line); padding-right: 14px;
}}
footer {{ padding: 10px 20px; border-top: 1px solid var(--line); color: var(--muted); font-size: 12px; }}
@media print {{
  body {{ background: #fff; padding: 0; }}
  main {{ border: none; }}
}}
</style>
</head>
<body>
<main>
<header>
<div><div class="brand">WGS Extract</div><h1>Microarray RAW Compare · {esc(title)}</h1></div>
</header>
<div class="content">
{body}
</div>
<footer>Generated by WGS Extract {esc(version)}.</footer>
</main>
</body>
</html>
"""
