"""Text, TSV, and HTML renderers for ``wgsextract consensus phase``."""

from __future__ import annotations

import html

from .dfasta_phase import ContigPhaseStats, PhaseResult

_TSV_COLUMNS = (
    "contig",
    "length",
    "mode",
    "called",
    "unread",
    "homozygous",
    "het_total",
    "het_phased",
    "het_unphased",
    "phase_rate_pct",
    "mendelian_violations",
    "ins_phased",
    "ins_unphased",
)


def _fmt_pct(rate: float | None) -> str:
    return f"{rate * 100:.2f}%" if rate is not None else "n/a"


def render_phase_text(result: PhaseResult) -> str:
    t = result.totals
    parents = []
    if result.mother_sample:
        parents.append(f"mother={result.mother_sample}")
    if result.father_sample:
        parents.append(f"father={result.father_sample}")
    lines = [
        f"Trio Phasing Summary ({result.proband_sample})",
        f"  Parents        : {', '.join(parents)}",
        f"  Build          : {result.build or 'unknown'}",
        f"  Proband sex    : {'Male (XY)' if result.proband_male else 'Female / Unknown'}",
        f"  Unphased sites : {result.unphased_mode}",
        f"  Contigs phased : {len(result.contigs):,} ({t.length:,} bp)",
        f"  Heterozygous   : {t.het_total:,} total | {t.het_phased:,} phased ({_fmt_pct(t.phase_rate)}) | {t.het_unphased:,} unphased",
        f"  Insertions     : {t.ins_phased:,} phased | {t.ins_unphased:,} unphased",
        f"  Mendelian err  : {t.mendelian_violations:,}",
        f"  Maternal FASTA : {result.maternal_path}",
        f"  Paternal FASTA : {result.paternal_path}",
    ]
    return "\n".join(lines)


def _tsv_row(c: ContigPhaseStats) -> str:
    rate = f"{c.phase_rate * 100:.4f}" if c.phase_rate is not None else ""
    vals = (
        c.contig,
        str(c.length),
        c.mode,
        str(c.called),
        str(c.unread),
        str(c.homozygous),
        str(c.het_total),
        str(c.het_phased),
        str(c.het_unphased),
        rate,
        str(c.mendelian_violations),
        str(c.ins_phased),
        str(c.ins_unphased),
    )
    return "\t".join(vals)


def render_phase_tsv(result: PhaseResult) -> str:
    rows = ["\t".join(_TSV_COLUMNS)]
    rows.extend(_tsv_row(c) for c in result.contigs)
    rows.append(_tsv_row(result.totals))
    return "\n".join(rows) + "\n"


def render_phase_html(result: PhaseResult) -> str:
    esc = html.escape
    t = result.totals
    rows_html = []
    for c in (*result.contigs, t):
        cls = ' class="total"' if c is t else ""
        rows_html.append(
            f"<tr{cls}><td>{esc(c.contig)}</td><td>{esc(c.mode)}</td>"
            f"<td>{c.length:,}</td><td>{c.called:,}</td><td>{c.het_total:,}</td>"
            f"<td>{c.het_phased:,}</td><td>{c.het_unphased:,}</td>"
            f"<td>{esc(_fmt_pct(c.phase_rate))}</td>"
            f"<td>{c.mendelian_violations:,}</td>"
            f"<td>{c.ins_phased:,}</td><td>{c.ins_unphased:,}</td></tr>"
        )
    return (
        "<!doctype html>\n<html lang='en'><head><meta charset='utf-8'>"
        f"<title>dFASTA Trio Phasing — {esc(result.proband_sample)}</title>"
        "<style>"
        "body{font-family:system-ui,-apple-system,sans-serif;margin:2rem;color:#1b1f23;}"
        "table{border-collapse:collapse;width:100%;margin-top:1rem;font-size:.9rem;}"
        "th,td{border:1px solid #d0d7de;padding:.45rem .65rem;text-align:right;}"
        "th:first-child,td:first-child,th:nth-child(2),td:nth-child(2){text-align:left;}"
        "th{background:#f6f8fa;} tr.total{font-weight:600;background:#f0f6fc;}"
        "</style></head><body>"
        f"<h1>dFASTA Trio Phasing: {esc(result.proband_sample)}</h1>"
        f"<p><strong>Mother:</strong> {esc(result.mother_sample or 'not provided')} | "
        f"<strong>Father:</strong> {esc(result.father_sample or 'not provided')} | "
        f"<strong>Build:</strong> {esc(result.build or 'unknown')} | "
        f"<strong>Phase rate:</strong> {esc(_fmt_pct(t.phase_rate))} "
        f"({t.het_phased:,} / {t.het_total:,} het sites) | "
        f"<strong>Mendelian violations:</strong> {t.mendelian_violations:,}</p>"
        "<table><thead><tr>"
        "<th>Contig</th><th>Mode</th><th>Length</th><th>Called</th>"
        "<th>Het Total</th><th>Phased</th><th>Unphased</th>"
        "<th>Phase Rate</th><th>Mendelian Err</th>"
        "<th>Ins Phased</th><th>Ins Unphased</th>"
        "</tr></thead><tbody>"
        + "\n".join(rows_html)
        + "</tbody></table></body></html>\n"
    )
