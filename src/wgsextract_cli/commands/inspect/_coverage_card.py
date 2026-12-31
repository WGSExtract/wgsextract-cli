"""Self-contained per-chromosome depth plot for `qc coverage` and `inspect --detailed`
result cards (no scripts or external assets; works offline in Classic and New UI)."""

from __future__ import annotations

import csv
import io
import re
from html import escape
from typing import Any

from wgsextract_cli.core.chromosomes import chromosome_name

_NUCLEAR_RE = re.compile(r"^(?:chr)?([1-9]|1\d|2[0-2]|X|Y)$", re.IGNORECASE)
_MT_RE = re.compile(r"^(?:chr)?MT?$", re.IGNORECASE)


def _parse_depth(raw: str | None) -> float | None:
    if not raw:
        return None
    cleaned = raw.strip().lstrip("~").rstrip("xX×").strip()
    if not cleaned or cleaned in {"-", "—", "N/A"}:
        return None
    try:
        value = float(cleaned)
    except ValueError:
        return None
    return value if value >= 0 else None


def _short_label(seq_name: str) -> str:
    canonical = chromosome_name(seq_name, prefixed=False)
    m = _NUCLEAR_RE.match(canonical)
    if m:
        return m.group(1).upper()
    if _MT_RE.match(canonical):
        return "MT"
    return seq_name


def render_coverage_card_html(data: dict[str, Any]) -> str:
    """Render an inline SVG per-chromosome depth bar chart + summary for the card."""
    csv_text = data.get("chrom_table_csv")
    if not isinstance(csv_text, str) or not csv_text.strip():
        return ""
    raw_depths = data.get("chromosome_depths")
    precise_depths: dict[str, float] = {}
    if isinstance(raw_depths, dict):
        for k, v in raw_depths.items():
            if isinstance(v, (int, float)) and v >= 0:
                precise_depths[str(k)] = float(v)
                precise_depths[chromosome_name(str(k), prefixed=False)] = float(v)
    nuclear: list[tuple[str, float, str]] = []
    mito: list[tuple[str, float, str]] = []
    for row in csv.DictReader(io.StringIO(csv_text)):
        seq = (row.get("Seq Name") or "").strip()
        if not seq:
            continue
        canonical = chromosome_name(seq, prefixed=False)
        depth = precise_depths.get(seq)
        if depth is None:
            depth = precise_depths.get(canonical)
        if depth is None:
            depth = _parse_depth(row.get("Map ARD"))
        if depth is None:
            continue
        breadth = (row.get("Breadth Coverage") or "").strip()
        if _NUCLEAR_RE.match(canonical):
            nuclear.append((_short_label(canonical), depth, breadth))
        elif _MT_RE.match(canonical):
            mito.append((_short_label(canonical), depth, breadth))
    if not nuclear and not mito:
        return ""

    parts: list[str] = ["<section><h2>Per-chromosome read depth</h2>"]
    metrics = data.get("metrics") or {}
    mean_ard = metrics.get("ard_mapped")
    sex = data.get("gender")
    summary_bits: list[str] = []
    if isinstance(mean_ard, (int, float)) and mean_ard >= 0:
        summary_bits.append(f"Mean mapped depth: {mean_ard:.1f}×")
    if isinstance(sex, str) and sex:
        summary_bits.append(f"Inferred sex: {sex}")
    if mito:
        summary_bits.append(f"mtDNA depth: {mito[0][1]:.1f}×")
    if summary_bits:
        parts.append(f'<p class="muted-note">{escape(" · ".join(summary_bits))}</p>')

    if nuclear:
        parts.append(_nuclear_svg(nuclear))
    if mito:
        mt_name, mt_depth, mt_breadth = mito[0]
        breadth_note = f" ({mt_breadth} breadth)" if mt_breadth else ""
        parts.append(
            f'<p class="muted-note"><strong>{escape(mt_name)}:</strong> '
            f"{mt_depth:.1f}×{escape(breadth_note)} (shown separately because "
            "mitochondrial copy number is much higher than nuclear chromosomes).</p>"
        )
    parts.append("</section>")
    return "".join(parts)


def _nuclear_svg(nuclear: list[tuple[str, float, str]]) -> str:
    positive = sorted(d for _, d, _ in nuclear if d > 0)
    max_depth = positive[-1] if positive else 0.0
    upper_q = (
        positive[int((len(positive) - 1) * 0.75)] if len(positive) >= 4 else max_depth
    )
    ceiling = min(max_depth, 2.0 * upper_q) if max_depth > 0 else 1.0
    if ceiling <= 0:
        ceiling = 1.0

    bar_w = 22
    gap = 6
    pad_l = 42
    pad_r = 12
    pad_t = 18
    pad_b = 28
    plot_h = 150
    plot_w = len(nuclear) * (bar_w + gap) - gap
    total_w = pad_l + plot_w + pad_r
    total_h = pad_t + plot_h + pad_b

    ticks = [0.0, ceiling / 2.0, ceiling]
    grid_lines: list[str] = []
    for tick in ticks:
        y = pad_t + plot_h - (tick / ceiling) * plot_h
        grid_lines.append(
            f'<line x1="{pad_l}" y1="{y:.1f}" x2="{pad_l + plot_w}" y2="{y:.1f}" '
            'stroke="currentColor" stroke-opacity="0.16" stroke-width="1"/>'
            f'<text x="{pad_l - 6}" y="{y + 3.5:.1f}" text-anchor="end" '
            f'font-size="10" fill="currentColor" fill-opacity="0.65">'
            f"{tick:.0f}×</text>"
        )

    bars: list[str] = []
    for i, (label, depth, breadth) in enumerate(nuclear):
        x = pad_l + i * (bar_w + gap)
        clipped = depth > ceiling
        frac = min(1.0, depth / ceiling) if ceiling > 0 else 0.0
        h = max(1.0, frac * plot_h) if depth > 0 else 0.0
        y = pad_t + plot_h - h
        fill = "#2563eb" if label not in {"X", "Y"} else "#7c3aed"
        tip = f"chr{label}: {depth:.1f}×" + (f" ({breadth})" if breadth else "")
        bars.append(
            f"<g><title>{escape(tip)}</title>"
            f'<rect x="{x}" y="{y:.1f}" width="{bar_w}" height="{h:.1f}" '
            f'rx="2" fill="{fill}" fill-opacity="0.85"/>'
            + (
                f'<text x="{x + bar_w / 2:.1f}" y="{max(10.0, y - 3):.1f}" '
                'text-anchor="middle" font-size="9" fill="currentColor">▲</text>'
                if clipped
                else ""
            )
            + f'<text x="{x + bar_w / 2:.1f}" y="{pad_t + plot_h + 15}" '
            f'text-anchor="middle" font-size="10" fill="currentColor">'
            f"{escape(label)}</text></g>"
        )

    aria_summary = ", ".join(f"chr{label} {depth:.1f}x" for label, depth, _ in nuclear)
    return (
        f'<div style="overflow-x:auto;margin:8px 0;">'
        f'<svg viewBox="0 0 {total_w} {total_h}" width="{total_w}" height="{total_h}" '
        f'style="max-width:100%;height:auto;display:block;" '
        f'role="img" aria-label="Per-chromosome nuclear read depth: {escape(aria_summary)}">'
        f"{''.join(grid_lines)}{''.join(bars)}</svg></div>"
    )
