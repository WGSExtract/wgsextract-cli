"""Text, TSV, and HTML renderers for multi-file microarray RAW merge reports."""

from __future__ import annotations

import html
from collections.abc import Sequence
from pathlib import Path

from wgsextract_cli.core.microarray.raw_merge import MergedRow, RawMergeSummary

_POLICY_LABELS = {
    "nocall": "No-call (--) on conflict",
    "priority": "First-file priority",
    "majority": "Majority vote (>50%, else --)",
}
VENDOR_STYLES: dict[str, tuple[str, str]] = {
    "23andme": ("23andMe", ".txt"),
    "ancestry": ("AncestryDNA", ".txt"),
    "ftdna": ("FTDNA", ".csv"),
    "myheritage": ("MyHeritage", ".csv"),
}
VENDOR_STYLE_ALIASES: dict[str, str] = {
    "23andme": "23andme",
    "ancestry": "ancestry",
    "ancestrydna": "ancestry",
    "ftdna": "ftdna",
    "familytreedna": "ftdna",
    "myheritage": "myheritage",
}


def _fmt_pct(count: int, total: int) -> str:
    if total <= 0:
        return "-"
    value = 100.0 * count / total
    if 0 < count < total:
        if value >= 99.995:
            return ">99.99%"
        if value < 0.005:
            return "<0.01%"
    return f"{value:.2f}%"


def _par_note(summary: RawMergeSummary) -> str | None:
    if not any(item.par_probes > 0 for item in summary.inputs):
        return None
    enc = {
        "explicit": "explicit XY/25",
        "lumped_in_x": "lumped in X",
        "mixed": "explicit XY/25 + X",
        "none": "none",
    }
    parts = [
        f"F{item.index}: {item.par_probes:,} [{enc.get(item.par_encoding, item.par_encoding)}]"
        for item in summary.inputs
        if item.par_probes > 0
    ]
    return (
        "XY PAR merged separately as diploid XY and written on chr X "
        f"({', '.join(parts)})"
    )


def render_raw_merge_text(summary: RawMergeSummary) -> str:
    """Render a monospaced merge summary report for terminal output."""
    policy_label = _POLICY_LABELS.get(summary.conflict_policy, summary.conflict_policy)
    lines = [
        "MICROARRAY RAW MERGE REPORT",
        "===========================",
        "",
        f"Merged on:        {summary.merged_on}",
        f"Reference build:  {summary.build}",
        f"Conflict policy:  {policy_label}",
    ]
    if summary.karyotype:
        lines.append(f"Inferred sex:     {summary.karyotype}")
    elif summary.karyotype_mismatch:
        lines.append("Inferred sex:     Mixed (files disagree — see warning)")
    if summary.output_file:
        lines.append(f"Superkit output:  {summary.output_file}")
    if par := _par_note(summary):
        lines.append(f"XY PAR handling:  {par}")
    if summary.strand_normalized > 0:
        lines.append(f"Strand quirks normalized: {summary.strand_normalized:,}")

    lines += [
        "",
        "MERGE SUMMARY",
        "-------------",
        f"{'Merged SNPs (union):':<28} {summary.total_snps:>12,}",
        f"{'Called SNPs:':<28} {summary.called_snps:>12,} ({_fmt_pct(summary.called_snps, summary.total_snps)})",
        f"{'No-calls (--):':<28} {summary.nocall_snps:>12,} ({_fmt_pct(summary.nocall_snps, summary.total_snps)})",
        f"{'Single-file calls:':<28} {summary.single_file_called:>12,}",
        f"{'Multi-file agreed calls:':<28} {summary.multi_file_agreed:>12,}",
        f"{'Conflicting sites:':<28} {summary.conflicts:>12,}",
    ]
    if summary.conflicts_resolved_called > 0:
        lines.append(
            f"{'Conflicts resolved to call:':<28} {summary.conflicts_resolved_called:>12,}"
        )

    lines += [
        "",
        f"INPUT FILES ({len(summary.inputs)})",
        "---------------",
        f"{'#':<4} {'File':<32} {'SNPs':>10} {'No-calls':>10} {'Unique':>10} {'Conflicts':>10}  Vendor / Revision",
    ]
    for item in summary.inputs:
        lines.append(
            f"F{item.index:<3} {item.filename:<32} {item.total_snps:>10,} "
            f"{item.nocalls:>10,} {item.unique_calls:>10,} "
            f"{item.conflicts_involved:>10,}  {item.vendor_version}"
        )

    lines += [
        "",
        "CHROMOSOME SUMMARY",
        "------------------",
        f"{'Chr':<6} {'Total':>10} {'Called':>10} {'Single':>10} {'Agreed':>10} {'Conflicts':>10}  {'Ploidy'}",
    ]
    for row in summary.chromosomes:
        lines.append(
            f"{row.chrom:<6} {row.total:>10,} {row.called:>10,} "
            f"{row.single_file:>10,} {row.agreed:>10,} "
            f"{row.conflicts:>10,}  {row.ploidy_mode}"
        )

    if summary.vendor_exports:
        lines += [
            "",
            "VENDOR TEMPLATE EXPORTS",
            "-----------------------",
            f"{'Format':<20} {'Output':<38} {'Autosomal Called':>18}",
        ]
        for exp in summary.vendor_exports:
            lines.append(
                f"{exp.format_name:<20} {exp.filename:<38} "
                f"{exp.autosomal_called:>8,} / {exp.autosomal_sites:<8,}"
            )

    total_conflicts = len(summary.conflict_records)
    lines += [
        "",
        "CONFLICTING SNPs",
        "----------------",
    ]
    if total_conflicts == 0:
        lines.append("None (0 conflicting SNPs).")
    elif total_conflicts < summary.inline_conflict_limit:
        lines.append(
            f"{'SNP ID':<18} {'Chr':<5} {'Position':<12} {'Calls':<26} {'Resolved':<10} Notes"
        )
        for rec in summary.conflict_records:
            lines.append(
                f"{rec.rsid:<18} {rec.chrom:<5} {rec.pos:<12} "
                f"{rec.calls_text():<26} {rec.resolved_gt:<10} {rec.notes}"
            )
        if summary.conflicts_file:
            lines.append("")
            lines.append(f"Full conflicts table saved to: {summary.conflicts_file}")
    else:
        target = summary.conflicts_file or "conflicts TSV"
        lines.append(
            f"{total_conflicts:,} conflicting SNPs (>= {summary.inline_conflict_limit}); "
            f"omitted from inline report and written to {target}."
        )
    return "\n".join(lines)


def write_merged_superkit(
    path: Path,
    summary: RawMergeSummary,
    rows: Sequence[MergedRow],
    *,
    version: str,
    include_indels: bool = True,
) -> None:
    """Write the merged 23andMe-style 4-column TSV superkit.

    When ``include_indels`` is False (used for vendor template staging), InDel
    rows are omitted so coordinate-keyed SNV lookups cannot be filled by a
    colliding InDel; template exports pass InDels separately by probe ID.
    """
    header_lines = [
        f"# Merged microarray RAW superkit generated by WGS Extract {version}",
        f"# Merged on: {summary.merged_on}",
        f"# Reference human assembly: {summary.build}",
        f"# Conflict policy: {summary.conflict_policy} | Inputs: {len(summary.inputs)} files",
    ]
    for item in summary.inputs:
        header_lines.append(
            f"# Input {item.index}: {item.filename} ({item.vendor_version}; MD5: {item.md5})"
        )
    header_lines.append("# rsid\tchromosome\tposition\tgenotype")

    with path.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write("\n".join(header_lines) + "\n")
        for row in rows:
            if not include_indels and row.is_indel:
                continue
            handle.write(f"{row.rsid}\t{row.chrom}\t{row.pos}\t{row.genotype}\n")


def _row_is_haploid(row: MergedRow, *, x_haploid: bool) -> bool:
    return row.chrom in ("Y", "MT") or (
        row.chrom == "X" and not row.is_par and x_haploid
    )


def write_vendor_style_superkit(
    path: Path,
    style: str,
    summary: RawMergeSummary,
    rows: Sequence[MergedRow],
    *,
    version: str,
) -> tuple[int, int]:
    """Write all merged union rows in a vendor's common RAW file style.

    Supported styles: ``23andme`` (4-col TSV, single-letter male haploid),
    ``ancestry`` (5-col split-allele TSV with chr 23/24/25/26 and 0/0),
    ``ftdna`` (quoted CSV with XY PAR), and ``myheritage`` (quoted CSV with PAR on X).
    Returns ``(autosomal_sites, autosomal_called)``.
    """
    meta = [
        f"# Merged microarray RAW superkit generated by WGS Extract {version}",
        f"# Merged on: {summary.merged_on}",
        f"# Reference human assembly: {summary.build}",
        f"# Conflict policy: {summary.conflict_policy} | Inputs: {len(summary.inputs)} files",
        *(
            f"# Input {item.index}: {item.filename} ({item.vendor_version}; MD5: {item.md5})"
            for item in summary.inputs
        ),
    ]
    autosomal_sites = 0
    autosomal_called = 0
    x_hap = summary.x_haploid_merge

    with path.open("w", encoding="utf-8", newline="\n") as handle:
        if style == "ancestry":
            handle.write("#AncestryDNA raw data download (merged superkit)\n")
            handle.write("\n".join(meta) + "\n")
            handle.write("rsid\tchromosome\tposition\tallele1\tallele2\n")
            for row in rows:
                is_hap = _row_is_haploid(row, x_haploid=x_hap)
                if row.is_par:
                    chrom = "25"
                elif row.chrom == "X":
                    chrom = "23"
                elif row.chrom == "Y":
                    chrom = "24"
                elif row.chrom == "MT":
                    chrom = "26"
                else:
                    chrom = row.chrom
                if row.genotype == "--":
                    a1, a2 = "0", "0"
                elif len(row.genotype) == 2:
                    a1, a2 = row.genotype[0], row.genotype[1]
                elif is_hap and row.genotype != "-":
                    a1, a2 = row.genotype[0], row.genotype[0]
                else:
                    # Do not fabricate a homozygous diploid call from a singleton.
                    a1, a2 = "0", "0"
                if row.chrom.isdigit() and 1 <= int(row.chrom) <= 22:
                    autosomal_sites += 1
                    if a1 != "0" and a2 != "0":
                        autosomal_called += 1
                handle.write(f"{row.rsid}\t{chrom}\t{row.pos}\t{a1}\t{a2}\n")
        elif style in ("ftdna", "myheritage"):
            if style == "myheritage":
                handle.write("# MyHeritage DNA raw data (merged superkit)\n")
            else:
                handle.write("# FamilyTreeDNA raw data (merged superkit)\n")
            handle.write("\n".join(meta) + "\n")
            handle.write("RSID,CHROMOSOME,POSITION,RESULT\n")
            for row in rows:
                is_hap = _row_is_haploid(row, x_haploid=x_hap)
                chrom = "XY" if (style == "ftdna" and row.is_par) else row.chrom
                if len(row.genotype) == 1 and row.genotype != "-":
                    gt = row.genotype * 2 if is_hap else "--"
                else:
                    gt = row.genotype
                if row.chrom.isdigit() and 1 <= int(row.chrom) <= 22:
                    autosomal_sites += 1
                    if gt != "--":
                        autosomal_called += 1
                handle.write(f'"{row.rsid}","{chrom}","{row.pos}","{gt}"\n')
        else:
            # 23andMe common 4-col TSV style (single-letter haploid on male non-PAR X, Y, MT)
            handle.write("\n".join(meta) + "\n")
            handle.write("# rsid\tchromosome\tposition\tgenotype\n")
            for row in rows:
                if row.chrom.isdigit() and 1 <= int(row.chrom) <= 22:
                    autosomal_sites += 1
                    if row.genotype != "--":
                        autosomal_called += 1
                gt = row.genotype
                if (
                    gt != "--"
                    and len(gt) == 2
                    and gt[0] == gt[1]
                    and _row_is_haploid(row, x_haploid=x_hap)
                ):
                    gt = gt[0]
                handle.write(f"{row.rsid}\t{row.chrom}\t{row.pos}\t{gt}\n")
    return autosomal_sites, autosomal_called


def write_conflicts_tsv(path: Path, summary: RawMergeSummary) -> None:
    """Write all conflicting SNPs to a tab-separated file."""
    lines = ["rsid\tchrom\tposition\tcalls\tresolved\tnotes\n"]
    for rec in summary.conflict_records:
        lines.append(
            f"{rec.rsid}\t{rec.chrom}\t{rec.pos}\t{rec.calls_text()}\t"
            f"{rec.resolved_gt}\t{rec.notes}\n"
        )
    path.write_text("".join(lines), encoding="utf-8", newline="\n")


def render_raw_merge_body_html(summary: RawMergeSummary) -> str:
    """Render styled HTML sections shared by the GUI Result Card and standalone report."""
    esc = html.escape
    policy_label = _POLICY_LABELS.get(summary.conflict_policy, summary.conflict_policy)
    karyotype_label = summary.karyotype or (
        "Mixed (files disagree — see warning)"
        if summary.karyotype_mismatch
        else "Unknown"
    )
    meta_rows = [
        ("Merged on", summary.merged_on),
        ("Reference Build", summary.build),
        ("Conflict Policy", policy_label),
        ("Inferred Sex", karyotype_label),
        (
            "Merged SNPs",
            f"{summary.total_snps:,} total ({summary.called_snps:,} called / "
            f"{_fmt_pct(summary.called_snps, summary.total_snps)}, "
            f"{summary.nocall_snps:,} no-calls)",
        ),
        (
            "Agreement & Conflicts",
            f"{summary.multi_file_agreed:,} multi-file agreed, "
            f"{summary.single_file_called:,} single-file filled, "
            f"{summary.conflicts:,} conflicts",
        ),
    ]
    if summary.output_file:
        meta_rows.insert(1, ("Superkit Output", summary.output_file))
    if par := _par_note(summary):
        meta_rows.append(("XY PAR Handling", par))
    if summary.strand_normalized > 0:
        meta_rows.append(("Strand Quirks Normalized", f"{summary.strand_normalized:,}"))
    meta_html = "".join(
        f"<tr><th>{esc(label)}</th><td>{esc(value)}</td></tr>"
        for label, value in meta_rows
    )

    input_rows = "".join(
        "<tr>"
        f"<td><code>F{item.index}</code></td>"
        f"<td><code>{esc(item.filename)}</code></td>"
        f"<td>{esc(item.vendor_version)}</td>"
        f"<td>{esc(item.karyotype or 'Unknown')}</td>"
        f'<td class="num">{item.total_snps:,}</td>'
        f'<td class="num">{item.nocalls:,}</td>'
        f'<td class="num">{item.unique_calls:,}</td>'
        f'<td class="num">{item.conflicts_involved:,}</td>'
        "</tr>"
        for item in summary.inputs
    )

    chrom_rows = [
        (
            '<tr class="total-row">'
            "<td>all</td>"
            f'<td class="num">{summary.total_snps:,}</td>'
            f'<td class="num">{summary.called_snps:,}</td>'
            f'<td class="num">{summary.single_file_called:,}</td>'
            f'<td class="num">{summary.multi_file_agreed:,}</td>'
            f'<td class="num">{summary.conflicts:,}</td>'
            "<td>-</td>"
            "</tr>"
        )
    ]
    for row in summary.chromosomes:
        chrom_rows.append(
            "<tr>"
            f"<td>{esc(row.chrom)}</td>"
            f'<td class="num">{row.total:,}</td>'
            f'<td class="num">{row.called:,}</td>'
            f'<td class="num">{row.single_file:,}</td>'
            f'<td class="num">{row.agreed:,}</td>'
            f'<td class="num">{row.conflicts:,}</td>'
            f"<td>{esc(row.ploidy_mode)}</td>"
            "</tr>"
        )

    vendor_section = ""
    if summary.vendor_exports:
        v_rows = "".join(
            "<tr>"
            f"<td><code>{esc(exp.format_name)}</code></td>"
            f"<td><code>{esc(exp.filename)}</code></td>"
            f'<td class="num">{exp.autosomal_called:,} / {exp.autosomal_sites:,} '
            f"({esc(_fmt_pct(exp.autosomal_called, exp.autosomal_sites))})</td>"
            "</tr>"
            for exp in summary.vendor_exports
        )
        vendor_section = (
            '<section class="raw-info-section">'
            f"<h2>Vendor Template Exports ({len(summary.vendor_exports)})</h2>"
            '<div class="table-wrap"><table class="data-table">'
            '<thead><tr><th>Format</th><th>Output File</th><th class="num">Autosomal Called</th></tr></thead>'
            f"<tbody>{v_rows}</tbody></table></div>"
            "</section>"
        )

    total_conflicts = len(summary.conflict_records)
    if total_conflicts == 0:
        conflict_body = (
            '<p class="muted-note">No conflicting SNPs across input files.</p>'
        )
    elif total_conflicts < summary.inline_conflict_limit:
        c_rows = "".join(
            "<tr>"
            f"<td><code>{esc(rec.rsid)}</code></td>"
            f"<td>{esc(rec.chrom)}</td>"
            f'<td class="num">{rec.pos:,}</td>'
            f"<td><code>{esc(rec.calls_text())}</code></td>"
            f'<td class="allele-code"><code>{esc(rec.resolved_gt)}</code></td>'
            f"<td>{esc(rec.notes)}</td>"
            "</tr>"
            for rec in summary.conflict_records
        )
        file_note = (
            f'<p class="muted-note">Full table also written to <code>{esc(summary.conflicts_file)}</code>.</p>'
            if summary.conflicts_file
            else ""
        )
        conflict_body = (
            file_note + '<div class="table-wrap"><table class="data-table">'
            "<thead><tr>"
            '<th>SNP ID</th><th>Chr</th><th class="num">Position</th>'
            "<th>Input Calls</th><th>Resolved</th><th>Notes</th>"
            "</tr></thead>"
            f"<tbody>{c_rows}</tbody></table></div>"
        )
    else:
        target = summary.conflicts_file or "conflicts TSV"
        conflict_body = (
            f'<p class="muted-note">{total_conflicts:,} conflicting SNPs '
            f"(&ge; {summary.inline_conflict_limit}); omitted from inline report and "
            f"written to <code>{esc(target)}</code>.</p>"
        )

    return (
        '<section class="raw-info-section">'
        "<h2>Microarray RAW Merge Summary</h2>"
        f'<table class="facts raw-summary-facts">{meta_html}</table>'
        "</section>"
        '<section class="raw-info-section">'
        f"<h2>Input Files ({len(summary.inputs)})</h2>"
        '<div class="table-wrap"><table class="data-table">'
        "<thead><tr>"
        "<th>#</th><th>File</th><th>Vendor / Revision</th><th>Sex</th>"
        '<th class="num">SNPs</th><th class="num">No-calls</th>'
        '<th class="num">Unique</th><th class="num">Conflicts</th>'
        "</tr></thead>"
        f"<tbody>{input_rows}</tbody></table></div>"
        "</section>"
        '<section class="raw-info-section">'
        f"<h2>Chromosome Summary ({len(summary.chromosomes)})</h2>"
        '<div class="table-wrap"><table class="data-table">'
        "<thead><tr>"
        '<th>Chr</th><th class="num">Total</th><th class="num">Called</th>'
        '<th class="num">Single-File</th><th class="num">Agreed</th>'
        '<th class="num">Conflicts</th><th>Ploidy</th>'
        "</tr></thead>"
        f"<tbody>{''.join(chrom_rows)}</tbody></table></div>"
        "</section>"
        f"{vendor_section}"
        '<section class="raw-info-section">'
        f"<h2>Conflicting SNPs ({total_conflicts:,})</h2>"
        f"{conflict_body}"
        "</section>"
    )


def render_raw_merge_html(summary: RawMergeSummary, *, version: str) -> str:
    """Render a standalone self-contained HTML merge report."""
    esc = html.escape
    body = render_raw_merge_body_html(summary)
    title = summary.output_file or f"{len(summary.inputs)} RAW files merged"
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'">
<meta name="color-scheme" content="light dark">
<meta name="generator" content="wgsextract {esc(version)}">
<title>{esc(title)} · Microarray RAW Merge · WGS Extract</title>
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
  max-width: 1080px; margin: 0 auto; background: var(--card);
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
.facts th {{ font-weight: 500; color: var(--muted); width: 20em; padding-right: 12px; }}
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
.allele-code code, td code {{
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-weight: 600; background: var(--code-bg); padding: 1px 5px; border-radius: 4px;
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
<div><div class="brand">WGS Extract</div><h1>Microarray RAW Merge · {esc(title)}</h1></div>
</header>
<div class="content">
{body}
</div>
<footer>Generated by WGS Extract {esc(version)}.</footer>
</main>
</body>
</html>
"""
