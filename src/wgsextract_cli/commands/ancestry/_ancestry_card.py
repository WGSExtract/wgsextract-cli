"""The `ancestry admixture` (Ancestral Roots) result card body: each K's components as a bar chart.

The card frame allows inline styles but no scripts, so the bars are plain
``div`` elements sized by an inline width.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from html import escape

import numpy as np

from wgsextract_cli.core import ancestry
from wgsextract_cli.core.ancestry_reference import Component

# Components whose interval stays below this share are left out, as in the
# printed report.
_SHOWN_FROM = 0.005
_LABELS = {7: "continental", 12: "sub-continental"}


def render_card_html(
    projections: Mapping[int, ancestry.Projection],
    components: Mapping[int, Sequence[Component]],
    *,
    sites: int,
    sites_available: int,
    build: str,
    depth: float | None,
    bootstrap: bool,
) -> str:
    """The card's sections; every value is escaped."""
    depth_text = f", mean depth {depth:.1f}x" if depth is not None else ""
    parts = [
        "<section><h2>About these numbers</h2>"
        '<p class="muted-note">'
        "Ancestral Roots is an admixture calculator. "
        f"{sites:,} of {sites_available:,} reference sites have data "
        f"({escape(build)}{escape(depth_text)}). These are shares of reference "
        "components learned from the HGDP and 1000 Genomes samples, not an "
        "ethnicity. Other calculators, such as GEDmatch's, use other "
        "references and give other numbers.</p></section>"
    ]
    for k, projection in projections.items():
        parts.append(_k_section(k, projection, components[k], bootstrap))
    return "".join(parts)


def _k_section(
    k: int,
    projection: ancestry.Projection,
    components: Sequence[Component],
    bootstrap: bool,
) -> str:
    interval = '<th class="num">95% interval</th>' if bootstrap else ""
    rows = []
    for j in np.argsort(-projection.proportions):
        value = float(projection.proportions[j])
        upper = float(projection.upper[j]) if bootstrap else value
        if upper < _SHOWN_FROM:
            continue
        c = components[j]
        populations = ", ".join(c.top_populations)
        span = (
            f'<td class="num">{float(projection.lower[j]):.1%}–{upper:.1%}</td>'
            if bootstrap
            else ""
        )
        rows.append(
            f'<tr><td>{escape(c.name)}<br><span class="muted">'
            f"{escape(populations)}</span></td>"
            f"<td>{escape(c.region)}</td>"
            f'<td style="width:40%"><div style="background:var(--accent);'
            f'height:10px;border-radius:3px;width:{value * 100:.1f}%"></div></td>'
            f'<td class="num">{value:.1%}</td>{span}</tr>'
        )
    label = _LABELS.get(k, "")
    title = f"K={k} ({label})" if label else f"K={k}"
    return (
        f"<section><h2>{escape(title)}</h2>"
        '<div class="table-wrap"><table class="data-table"><thead><tr>'
        '<th>Component</th><th>Region</th><th></th><th class="num">Share</th>'
        f"{interval}</tr></thead><tbody>{''.join(rows)}</tbody></table></div>"
        "</section>"
    )
