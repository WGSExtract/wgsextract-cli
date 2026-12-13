"""HTML and Markdown presentation of the Ancestral Roots section."""

from __future__ import annotations

from collections.abc import Callable, Sequence

from wgsextract_cli.core.report_documents import (
    ReportAncestryDocument,
    ReportAncestryRegionDocument,
)
from wgsextract_cli.policy import load_default_policy

# A share whose whole 95% interval is below this is left out of the tables.
_SHOWN = load_default_policy().limits.quality_thresholds.ancestry_min_shown_fraction

View = tuple[int | None, Sequence[ReportAncestryRegionDocument]]


def _views(section: ReportAncestryDocument) -> list[View]:
    """Each K's components, then the optional regional view (K is None)."""
    views: list[View] = [
        (k, [c for c in section["components"] if c["k"] == k])
        for k in sorted({c["k"] for c in section["components"]})
    ]
    if section.get("regions"):
        views.append((None, section["regions"]))
    return views


def ancestry_html(
    section: ReportAncestryDocument, escape: Callable[[object], str]
) -> list[str]:
    out = [f'<p class="muted">{escape(section["note"])}</p>']
    for k, shares in _views(section):
        if k is None:
            title = "Regions"
        else:
            title = f"{'Continental' if k == 7 else 'Sub-continental'} (K={k})"
        out.append(
            f"<h3>{escape(title)}</h3>"
            "<table><tr><th>Component</th><th>Share</th><th>95% interval</th>"
            "<th></th><th>Most common in</th></tr>"
        )
        for c in shares:
            if c["upper"] < _SHOWN:
                continue
            width = round(100 * c["proportion"])
            out.append(
                f"<tr><td>{escape(c['name'])}</td>"
                f'<td class="n">{c["proportion"]:.1%}</td>'
                f'<td class="n">{c["lower"]:.1%}-{c["upper"]:.1%}</td>'
                f'<td><div style="background:#4a7;height:0.8em;width:{width}px">'
                f"</div></td><td>{escape(c['reference_populations'])}</td></tr>"
            )
        out.append("</table>")
    return out


def ancestry_markdown(
    section: ReportAncestryDocument, escape: Callable[[object], str]
) -> list[str]:
    out = ["", f"_{escape(section['note'])}_"]
    for k, shares in _views(section):
        out += [
            "",
            "Regions:" if k is None else f"K={k}:",
            "",
            "| Component | Share | 95% interval | Most common in |",
            "|---|---|---|---|",
        ]
        out += [
            f"| {escape(c['name'])} | {c['proportion']:.1%} | "
            f"{c['lower']:.1%}-{c['upper']:.1%} | "
            f"{escape(c['reference_populations'])} |"
            for c in shares
            if c["upper"] >= _SHOWN
        ]
    return out
