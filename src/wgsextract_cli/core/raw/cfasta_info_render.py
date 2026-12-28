"""Text and HTML renderers for consensus FASTA (``.cfa``) summaries."""

from __future__ import annotations

import html
from dataclasses import dataclass
from typing import Any

from wgsextract_cli.core.builds import display_build


@dataclass(frozen=True)
class ContigStats:
    """Per-contig (or genome-wide total) base and integrity statistics."""

    name: str
    length: int
    called: int
    unread: int
    hom_base: int
    het_snv: int
    het_del: int
    hom_del: int
    insertions: int
    insertion_contigs: int
    invalid_chars: int
    ln_declared: int | None
    ln_ok: bool | None
    md5_declared: str | None
    md5_ok: bool | None
    ploidy: float | None
    ref_n_bases: int = 0

    @property
    def callable_length(self) -> int:
        return max(self.length - self.ref_n_bases, 0)

    @property
    def called_pct(self) -> float | None:
        # Adjust for reference N gaps when known; may exceed 100% when reads
        # overlap into N boundaries and are included in the cFASTA.
        denom = self.callable_length if self.ref_n_bases > 0 else self.length
        return (100.0 * self.called / denom) if denom > 0 else None

    @property
    def unread_pct(self) -> float | None:
        return (100.0 * self.unread / self.length) if self.length > 0 else None

    @property
    def het_pct(self) -> float | None:
        return (100.0 * self.het_snv / self.called) if self.called > 0 else None

    @property
    def hom_pct(self) -> float | None:
        return (100.0 * self.hom_base / self.called) if self.called > 0 else None

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "length": self.length,
            "called": self.called,
            "called_pct": round(self.called_pct, 4)
            if self.called_pct is not None
            else None,
            "unread": self.unread,
            "unread_pct": round(self.unread_pct, 4)
            if self.unread_pct is not None
            else None,
            "hom_base": self.hom_base,
            "het_snv": self.het_snv,
            "het_pct": round(self.het_pct, 4) if self.het_pct is not None else None,
            "het_del": self.het_del,
            "hom_del": self.hom_del,
            "insertions": self.insertions,
            "insertion_contigs": self.insertion_contigs,
            "invalid_chars": self.invalid_chars,
            "ln_declared": self.ln_declared,
            "ln_ok": self.ln_ok,
            "md5_declared": self.md5_declared,
            "md5_ok": self.md5_ok,
            "ploidy": self.ploidy,
            "ref_n_bases": self.ref_n_bases,
        }


@dataclass(frozen=True)
class CfastaInfoSummary:
    """Summary returned by ``analyze_cfasta_file`` (fast or detailed)."""

    filename: str
    path: str
    size_bytes: int
    compressed: bool
    is_bgzf_file: bool
    index_state: str
    sample: str
    format_version: str | None
    assembly_type: str | None
    assembly_date: str | None
    reference_code: str | None
    build: str | None
    caller: str | None
    uncalled: str | None
    min_dp: int | None
    min_gq: int | None
    include_filtered: bool | None
    region: str | None
    detailed: bool
    contig_count: int
    total_bases: int
    insertion_contig_count: int
    inferred_sex: str | None
    md5_verified: bool
    integrity_issues: tuple[str, ...]
    totals: ContigStats | None
    contigs: tuple[ContigStats, ...]
    code_counts: dict[str, int]
    is_haploid: bool = False
    target: str | None = None
    haplotype: str | None = None
    contig_names: tuple[str, ...] = ()
    source_file: str | None = None
    source_ard: str | None = None
    source_gbases: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "file": self.filename,
            "size_bytes": self.size_bytes,
            "compressed": self.compressed,
            "bgzf": self.is_bgzf_file,
            "index_state": self.index_state,
            "sample": self.sample,
            "format": self.format_version,
            "assembly_type": self.assembly_type,
            "haploid": self.is_haploid,
            "target": self.target,
            "haplotype": self.haplotype,
            "assembly_date": self.assembly_date,
            "reference_code": self.reference_code,
            "build": self.build,
            "caller": self.caller,
            "source_file": self.source_file,
            "source_ard": self.source_ard,
            "source_gbases": self.source_gbases,
            "uncalled": self.uncalled,
            "min_dp": self.min_dp,
            "min_gq": self.min_gq,
            "include_filtered": self.include_filtered,
            "region": self.region,
            "detailed": self.detailed,
            "contig_count": self.contig_count,
            "contig_names": list(self.contig_names),
            "total_bases": self.total_bases,
            "insertion_contig_count": self.insertion_contig_count,
            "inferred_sex": self.inferred_sex,
            "md5_verified": self.md5_verified,
            "integrity_issues": list(self.integrity_issues),
            "totals": self.totals.to_dict() if self.totals is not None else None,
            "contigs": [contig.to_dict() for contig in self.contigs],
            "code_counts": dict(self.code_counts),
        }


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


def _compression_label(summary: CfastaInfoSummary) -> str:
    if not summary.compressed:
        return "plain text"
    return "BGZF" if summary.is_bgzf_file else "gzip (non-BGZF)"


def _provenance_items(summary: CfastaInfoSummary) -> list[str]:
    parts: list[str] = []
    if summary.source_file:
        parts.append(f"source={summary.source_file}")
    if summary.source_ard:
        parts.append(f"ard={summary.source_ard}")
    if summary.source_gbases:
        parts.append(f"gbases={summary.source_gbases}")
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


def _contigs_summary_text(summary: CfastaInfoSummary) -> str:
    names_hint = (
        f"{', '.join(summary.contig_names)}; "
        if 0 < len(summary.contig_names) <= 4 and summary.is_haploid
        else ""
    )
    return (
        f"{summary.contig_count:,} reference ({names_hint}{summary.total_bases:,} bp), "
        f"{summary.insertion_contig_count:,} insertion"
    )


def render_cfasta_info_text(summary: CfastaInfoSummary) -> str:
    """Format a fast or detailed cFASTA/hFASTA summary as monospaced plain text."""
    build_label = display_build(summary.build) or summary.build or "Unknown"
    ref_text = (
        f"{build_label} ({summary.reference_code})"
        if summary.reference_code
        else build_label
    )
    banner = (
        "*** HAPLOID CONSENSUS FASTA (.hfna) SUMMARY ***"
        if summary.is_haploid
        else "*** CONSENSUS FASTA (.cfa) SUMMARY ***"
    )
    lines = [
        banner,
        f"File:        {summary.filename} ({_fmt_bytes(summary.size_bytes)}, {_compression_label(summary)})",
        f"Index:       {summary.index_state}",
        f"Sample:      {summary.sample}",
        f"Reference:   {ref_text}",
    ]
    if summary.target:
        lines.append(f"Target:      {summary.target}")
    if summary.haplotype:
        lines.append(f"Haplotype:   {summary.haplotype}")
    if summary.format_version:
        date_suffix = f" ({summary.assembly_date})" if summary.assembly_date else ""
        lines.append(f"Format:      {summary.format_version}{date_suffix}")
    prov = _provenance_items(summary)
    if prov:
        lines.append(f"Provenance:  {', '.join(prov)}")
    lines.append(f"Contigs:     {_contigs_summary_text(summary)}")
    if summary.inferred_sex:
        lines.append(f"Sex:         {summary.inferred_sex}")

    if not summary.detailed or summary.totals is None:
        if summary.is_haploid:
            lines.append(
                "Run with --detailed for per-contig callability, N-count, "
                "indel stats, integrity checks, and HTML report."
            )
        else:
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

    all_rows = (summary.totals, *summary.contigs)
    name_w = min(24, max(10, *(len(row.name) for row in all_rows)))
    strict_haploid = (
        summary.is_haploid
        and summary.totals.het_snv == 0
        and summary.totals.het_del == 0
    )
    if strict_haploid:
        lines += [
            "",
            f"Contigs ({len(summary.contigs)}):",
            (
                f"{'Contig':>{name_w}} {'Length':>12} {'Called':>12} {'Called%':>9} "
                f"{'Unread(N)':>12} {'Unread%':>9} {'Del':>8} {'Ins':>8} {'Ploidy':>6}"
            ),
        ]
        for row in all_rows:
            lines.append(
                f"{row.name[:name_w]:>{name_w}} "
                f"{row.length:>12,d} "
                f"{row.called:>12,d} "
                f"{_fmt_pct(row.called_pct):>9} "
                f"{row.unread:>12,d} "
                f"{_fmt_pct(row.unread_pct):>9} "
                f"{row.hom_del:>8,d} "
                f"{row.insertions:>8,d} "
                f"{_fmt_ploidy(row.ploidy):>6}"
            )
    else:
        lines += [
            "",
            f"Contigs ({len(summary.contigs)}):",
            (
                f"{'Contig':>{name_w}} {'Length':>12} {'Called':>12} {'Called%':>9} "
                f"{'Het SNV':>10} {'Het%':>8} {'HetDel':>8} {'HomDel':>8} "
                f"{'Ins':>8} {'Ploidy':>6}"
            ),
        ]
        for row in all_rows:
            lines.append(
                f"{row.name[:name_w]:>{name_w}} "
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
        label = (
            "Base code counts (base positions, case-folded):"
            if strict_haploid
            else "IUPAC code counts (base positions, case-folded):"
        )
        lines += ["", label]
        for offset in range(0, len(non_zero), 4):
            chunk = non_zero[offset : offset + 4]
            cells = "   ".join(f"{code:>2}: {count:>12,d}" for code, count in chunk)
            lines.append(f"  {cells}")

    return "\n".join(lines)


def render_cfasta_info_body_html(summary: CfastaInfoSummary) -> str:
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
    if summary.target:
        meta_rows.append(("Target", summary.target))
    if summary.haplotype:
        meta_rows.append(("Haplotype", summary.haplotype))
    if summary.format_version:
        date_suffix = f" ({summary.assembly_date})" if summary.assembly_date else ""
        meta_rows.append(("Format", f"{summary.format_version}{date_suffix}"))
    prov = _provenance_items(summary)
    if prov:
        meta_rows.append(("Provenance", ", ".join(prov)))
    meta_rows.append(("Contigs", _contigs_summary_text(summary)))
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

    heading = (
        "Haploid Consensus FASTA (.hfna) Summary"
        if summary.is_haploid
        else "Consensus FASTA (.cfa) Summary"
    )
    sections = [
        '<section class="cfa-card">',
        f"<h2>{heading}</h2>",
        f'<table class="cfa-meta"><tbody>{meta_html}</tbody></table>',
    ]

    if summary.integrity_issues:
        items = "".join(f"<li>{esc(msg)}</li>" for msg in summary.integrity_issues[:20])
        sections.append(f'<div class="cfa-warn"><ul>{items}</ul></div>')

    if summary.detailed and summary.totals is not None:
        strict_haploid = (
            summary.is_haploid
            and summary.totals.het_snv == 0
            and summary.totals.het_del == 0
        )
        rows_html = []
        if strict_haploid:
            for idx, row in enumerate((summary.totals, *summary.contigs)):
                cls = ' class="total-row"' if idx == 0 else ""
                rows_html.append(
                    f"<tr{cls}>"
                    f"<td>{esc(row.name)}</td>"
                    f"<td class='num'>{row.length:,}</td>"
                    f"<td class='num'>{row.called:,}</td>"
                    f"<td class='num'>{esc(_fmt_pct(row.called_pct))}</td>"
                    f"<td class='num'>{row.unread:,}</td>"
                    f"<td class='num'>{esc(_fmt_pct(row.unread_pct))}</td>"
                    f"<td class='num'>{row.hom_del:,}</td>"
                    f"<td class='num'>{row.insertions:,}</td>"
                    f"<td class='num'>{esc(_fmt_ploidy(row.ploidy))}</td>"
                    "</tr>"
                )
            sections.append(
                "<h3>Contigs</h3>"
                '<table class="cfa-table"><thead><tr>'
                "<th>Contig</th><th>Length</th><th>Called</th><th>Called %</th>"
                "<th>Unread (N)</th><th>Unread %</th><th>Deletions</th>"
                "<th>Insertions</th><th>Ploidy</th>"
                f"</tr></thead><tbody>{''.join(rows_html)}</tbody></table>"
            )
        else:
            for idx, row in enumerate((summary.totals, *summary.contigs)):
                cls = ' class="total-row"' if idx == 0 else ""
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
                '<table class="cfa-table"><thead><tr>'
                "<th>Contig</th><th>Length</th><th>Called</th><th>Called %</th>"
                "<th>Het SNV</th><th>Het %</th><th>Het Del</th><th>Hom Del</th>"
                "<th>Insertions</th><th>Ploidy</th>"
                f"</tr></thead><tbody>{''.join(rows_html)}</tbody></table>"
            )

    sections.append("</section>")
    return "\n".join(sections)


def render_cfasta_info_html(summary: CfastaInfoSummary, *, version: str) -> str:
    """Wrap the body fragment in a self-contained offline HTML report."""
    esc = html.escape
    body = render_cfasta_info_body_html(summary)
    prefix = "hFASTA" if summary.is_haploid else "cFASTA"
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>{prefix} Summary — {esc(summary.filename)}</title>
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; margin: 24px; color: #1b222c; background: #fafbfd; }}
  h2, h3 {{ margin: 0 0 12px; }}
  h3 {{ margin-top: 20px; }}
  table {{ border-collapse: collapse; width: 100%; background: #fff; border: 1px solid #d8dee6; }}
  th, td {{ padding: 6px 10px; border-bottom: 1px solid #e6ebf1; text-align: left; font-size: 13px; }}
  .cfa-meta th {{ width: 160px; color: #526071; background: #f4f7fa; }}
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
