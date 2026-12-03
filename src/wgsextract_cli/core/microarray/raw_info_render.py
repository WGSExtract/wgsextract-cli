"""Text and HTML renderers for detailed microarray RAW file summaries."""

from __future__ import annotations

import html

from wgsextract_cli.core.builds import display_build
from wgsextract_cli.core.microarray.raw_info import RawInfoSummary

_AUTOSOMES = frozenset(str(i) for i in range(1, 23))


def _seq_display_text(chrom: str) -> str:
    if chrom == "all":
        return "   all"
    if chrom == "MT":
        return "    MT"
    if chrom.isdigit() and len(chrom) <= 2:
        return f"chr {int(chrom):2d}"
    if len(chrom) == 1:
        return f"chr  {chrom}"
    return chrom[:6].rjust(6)


def _seq_display_html(chrom: str) -> str:
    if chrom == "all":
        return "all"
    if chrom == "MT":
        return "MT"
    if chrom in _AUTOSOMES or chrom in {"X", "Y"}:
        return f"chr{chrom}"
    return chrom


def _fmt_pct(value: float | None, *, blank_zero: bool = False) -> str:
    if value is None or (blank_zero and value == 0.0):
        return "-"
    return f"{value:.3f}%"


def _fmt_ploidy(value: float | None) -> str:
    if value is None:
        return "-"
    if abs(value - round(value)) < 1e-6:
        return str(int(round(value)))
    return f"{value:.2f}"


def render_raw_info_text(summary: RawInfoSummary) -> str:
    """Format the detailed microarray summary as monospaced plain text."""
    build_label = display_build(summary.build) or summary.build or "Unknown"
    lines = [
        "*** MICROARRAY RAW RESULT FILE SUMMARY: ***",
        f"File: {summary.filename} (digest: {summary.md5})",
        f"Vendor Name / Version: {summary.vendor_version}",
        f"Reference Build: {build_label} ({summary.build_source})",
    ]
    if summary.inferred_sex:
        lines.append(f"Inferred Biological Sex: {summary.inferred_sex}")
    if summary.ref_source:
        lines.append(f"Reference Bases: {summary.ref_source}")
    lines += [
        f"Skipped, badly formatted lines: {summary.skipped_lines:,}",
        f"Duplicated coordinates (adjacent): {summary.duplicated_coords_adjacent:,}",
        f"Duplicated labels (adjacent): {summary.duplicated_labels_adjacent:,}",
        f"Coordinates out of order (descended, transitions): {summary.out_of_order_transitions:,}",
        f"Coordinates out of order (descended, total): {summary.out_of_order_total:,}",
        "",
        f"Sequences ({len(summary.sequences)}):",
        (
            f"{'Sequen':>6} {'Num Seq':>7} {'Num Probes':>13} {'nocalls':>13} "
            f"{'heterozygous':>13} {'homozygous':>13} {'reference':>13} "
            f"{'half_variant':>13} {'variant':>13} {'Ploidy':>7}"
        ),
    ]
    for row in (summary.totals, *summary.sequences):
        lines.append(
            f"{_seq_display_text(row.name):>6} "
            f"{row.num_seq:>7d} "
            f"{row.num_probes:>13,d} "
            f"{row.nocalls:>13,d} "
            f"{_fmt_pct(row.het_pct, blank_zero=True):>13} "
            f"{_fmt_pct(row.hom_pct, blank_zero=True):>13} "
            f"{_fmt_pct(row.ref_full_pct):>13} "
            f"{_fmt_pct(row.ref_half_pct):>13} "
            f"{_fmt_pct(row.ref_var_pct):>13} "
            f"{_fmt_ploidy(row.ploidy):>7}"
        )

    lines += [
        "",
        f"Alleles ({len(summary.alleles)}; probes: {summary.totals.num_probes:,}):",
        "  " + "   ".join(f"{'Allele':>6} {'Count / %':>11}" for _ in range(4)),
    ]
    for offset in range(0, len(summary.alleles), 4):
        chunk = summary.alleles[offset : offset + 4]
        cells = "   ".join(
            f"{item.allele:>6} {item.display_value():>11}" for item in chunk
        )
        lines.append(f"  {cells}")
    return "\n".join(lines)


def render_raw_info_body_html(summary: RawInfoSummary) -> str:
    """Render the styled HTML sections shared by the Result Card and standalone report."""
    esc = html.escape
    build_label = display_build(summary.build) or summary.build or "Unknown"

    summary_rows = [
        ("File", f"{summary.filename} (MD5: {summary.md5})"),
        ("Vendor / Version", summary.vendor_version),
        ("Reference Build", f"{build_label} ({summary.build_source})"),
    ]
    if summary.inferred_sex:
        summary_rows.append(("Inferred Sex", summary.inferred_sex))
    if summary.ref_source:
        summary_rows.append(("Reference Bases", summary.ref_source))
    summary_rows += [
        ("Skipped, badly formatted lines", f"{summary.skipped_lines:,}"),
        (
            "Duplicated coordinates (adjacent)",
            f"{summary.duplicated_coords_adjacent:,}",
        ),
        ("Duplicated labels (adjacent)", f"{summary.duplicated_labels_adjacent:,}"),
        (
            "Coordinates out of order (transitions / total)",
            f"{summary.out_of_order_transitions:,} / {summary.out_of_order_total:,}",
        ),
    ]
    meta_html = "".join(
        f"<tr><th>{esc(label)}</th><td>{esc(value)}</td></tr>"
        for label, value in summary_rows
    )

    seq_rows_html: list[str] = []
    for index, row in enumerate((summary.totals, *summary.sequences)):
        tr_class = ' class="total-row"' if index == 0 else ""
        seq_rows_html.append(
            f"<tr{tr_class}>"
            f"<td>{esc(_seq_display_html(row.name))}</td>"
            f'<td class="num">{row.num_seq}</td>'
            f'<td class="num">{row.num_probes:,}</td>'
            f'<td class="num">{row.nocalls:,}</td>'
            f'<td class="num">{esc(_fmt_pct(row.het_pct, blank_zero=True))}</td>'
            f'<td class="num">{esc(_fmt_pct(row.hom_pct, blank_zero=True))}</td>'
            f'<td class="num">{esc(_fmt_pct(row.ref_full_pct))}</td>'
            f'<td class="num">{esc(_fmt_pct(row.ref_half_pct))}</td>'
            f'<td class="num">{esc(_fmt_pct(row.ref_var_pct))}</td>'
            f'<td class="num">{esc(_fmt_ploidy(row.ploidy))}</td>'
            "</tr>"
        )

    allele_rows_html: list[str] = []
    for offset in range(0, len(summary.alleles), 4):
        chunk = summary.alleles[offset : offset + 4]
        cells: list[str] = []
        for item in chunk:
            cells.append(
                f'<td class="allele-code"><code>{esc(item.allele)}</code></td>'
                f'<td class="num">{esc(item.display_value())}</td>'
            )
        for _ in range(4 - len(chunk)):
            cells.append("<td></td><td></td>")
        allele_rows_html.append(f"<tr>{''.join(cells)}</tr>")

    return (
        '<section class="raw-info-section">'
        "<h2>Microarray RAW File Summary</h2>"
        f'<table class="facts raw-summary-facts">{meta_html}</table>'
        "</section>"
        '<section class="raw-info-section">'
        f"<h2>Sequences ({len(summary.sequences)})</h2>"
        '<div class="table-wrap">'
        '<table class="data-table">'
        "<thead><tr>"
        "<th>Sequence</th>"
        '<th class="num">Seqs</th>'
        '<th class="num">Probes</th>'
        '<th class="num">No-Calls</th>'
        '<th class="num">Heterozygous</th>'
        '<th class="num">Homozygous</th>'
        '<th class="num" title="Fully reference (both alleles match reference)">Reference</th>'
        '<th class="num" title="Half reference, half variant">Half-Variant</th>'
        '<th class="num" title="Fully variant from reference">Variant</th>'
        '<th class="num">Ploidy</th>'
        "</tr></thead>"
        f"<tbody>{''.join(seq_rows_html)}</tbody>"
        "</table>"
        "</div>"
        "</section>"
        '<section class="raw-info-section">'
        f"<h2>Alleles ({len(summary.alleles)}; probes: {summary.totals.num_probes:,})</h2>"
        '<p class="muted-note">Values &ge; 1% shown as percentages; values &lt; 1% shown as exact probe counts.</p>'
        '<div class="table-wrap">'
        '<table class="data-table allele-grid">'
        "<thead><tr>"
        + "".join('<th>Allele</th><th class="num">Count / %</th>' for _ in range(4))
        + "</tr></thead>"
        f"<tbody>{''.join(allele_rows_html)}</tbody>"
        "</table>"
        "</div>"
        "</section>"
    )


def render_raw_info_html(summary: RawInfoSummary, *, version: str) -> str:
    """Render a standalone self-contained HTML report for a microarray RAW file."""
    esc = html.escape
    body = render_raw_info_body_html(summary)
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'">
<meta name="color-scheme" content="light dark">
<meta name="generator" content="wgsextract {esc(version)}">
<title>{esc(summary.filename)} · Microarray RAW Info · WGS Extract</title>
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
.muted-note {{ margin: 0 0 8px; font-size: 12px; color: var(--muted); }}
table {{ border-collapse: collapse; width: 100%; }}
.facts th, .facts td {{ text-align: left; vertical-align: top; padding: 4px 0; border-bottom: 1px solid var(--line); }}
.facts th {{ font-weight: 500; color: var(--muted); width: 22em; padding-right: 12px; }}
.table-wrap {{ overflow-x: auto; }}
.data-table {{ font-size: 13px; }}
.data-table th, .data-table td {{
  padding: 5px 8px; border-bottom: 1px solid var(--line); text-align: left; white-space: nowrap;
}}
.data-table th {{
  font-weight: 600; color: var(--muted); background: var(--code-bg); position: sticky; top: 0;
}}
.data-table tbody tr:nth-child(even) {{ background: var(--row-alt); }}
.data-table tbody tr.total-row {{ background: var(--total-bg); font-weight: 600; }}
.num {{ text-align: right !important; font-variant-numeric: tabular-nums; }}
.allele-code code {{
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
<div><div class="brand">WGS Extract</div><h1>Microarray RAW Detailed Info · {esc(summary.filename)}</h1></div>
</header>
<div class="content">
{body}
</div>
<footer>Generated by WGS Extract {esc(version)}.</footer>
</main>
</body>
</html>
"""
