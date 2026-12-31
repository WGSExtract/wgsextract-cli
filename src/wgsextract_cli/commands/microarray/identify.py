"""`microarray identify`: identify the vendor, chip and revision of a microarray raw-data file."""

import html
import tempfile
from pathlib import Path
from typing import Any

from wgsextract_cli import __version__
from wgsextract_cli.api._cli import cli_handler
from wgsextract_cli.api._specs.microarray import MicroarrayIdentifyParams
from wgsextract_cli.core.atomic_output import atomic_write, publish_output_set
from wgsextract_cli.core.builds import display_build
from wgsextract_cli.core.microarray.raw_info import analyze_raw_file
from wgsextract_cli.core.microarray.raw_info_render import (
    render_raw_info_body_html,
    render_raw_info_html,
    render_raw_info_text,
)
from wgsextract_cli.core.microarray.revisions import (
    Detection,
    Revision,
    detect,
    load_catalogue,
    read_raw_export,
)
from wgsextract_cli.core.microarray.templates import (
    _PACKAGED_TEMPLATES,
    _resolve_templates_roots,
)
from wgsextract_cli.core.ref_library.assets import resolve_reference_library
from wgsextract_cli.core.result_card import set_card_html
from wgsextract_cli.core.results import current_result, human_output
from wgsextract_cli.core.variant_files import verify_paths_exist

_RELATION = {
    "exact": "identical markers and coordinates",
    "same-markers": "identical markers, different coordinates",
    "closest": "closest template",
}


def _template_roots(ref: str | None) -> list[str]:
    searches = [
        str(Path(ref).parent if Path(ref).is_file() else ref) if ref else None,
        resolve_reference_library(),
        str(_PACKAGED_TEMPLATES),
    ]
    return _resolve_templates_roots([s for s in searches if s])


def _template_text(revision: Revision) -> str:
    if not revision.template:
        return "none packaged or in the reference library"
    text = (
        f"{revision.template} (--formats {revision.formats}), "
        f"{_RELATION[revision.template_relation or 'closest']}"
    )
    if revision.template_relation == "closest":
        text += (
            f": revision has {revision.template_added:,} markers the template lacks"
            f" and lacks {revision.template_removed:,} of its markers"
        )
    return text


def _label(revision: Revision) -> str:
    variant = f" (variant {revision.variant})" if revision.variant else ""
    return f"{revision.vendor} {revision.chip}{variant}, {revision.revision}"


def _revision_json(revision: Revision) -> dict[str, Any]:
    return {
        "id": revision.id,
        "vendor": revision.vendor,
        "chip": revision.chip,
        "variant": revision.variant,
        "revision": revision.revision,
        "build": revision.build,
        "markers": revision.markers,
        "kind": revision.kind,
        "exports": revision.exports,
        "period": revision.period,
        "template": (
            {
                "name": revision.template,
                "formats": revision.formats,
                "relation": revision.template_relation,
                "added": revision.template_added,
                "removed": revision.template_removed,
            }
            if revision.template
            else None
        ),
        "source": revision.source,
    }


def _detection_json(detection: Detection) -> dict[str, Any]:
    export = detection.export
    return {
        "file": {
            "vendor": export.vendor,
            "declared_chip": export.declared_chip,
            "declared_build": export.declared_build,
            "export_month": export.export_month,
            "layout": export.layout,
            "markers": export.fingerprint.markers,
            "ids_sha256": export.fingerprint.ids_sha256,
            "sites_sha256": export.fingerprint.sites_sha256,
        },
        "confidence": detection.confidence,
        "ambiguous": detection.ambiguous,
        "candidates": [
            {
                "score": round(candidate.score, 6),
                "match": candidate.match,
                "estimated": not candidate.exact_score,
                "revision": _revision_json(candidate.revision),
            }
            for candidate in detection.candidates
        ],
    }


def _render(detection: Detection) -> str:
    export = detection.export
    fp = export.fingerprint
    declared = ", ".join(
        f"{name} {value}"
        for name, value in (
            ("vendor", export.vendor),
            ("chip", export.declared_chip),
            ("build", display_build(export.declared_build) or export.declared_build),
            ("exported", export.export_month),
        )
        if value
    )
    lines = [
        f"Markers:     {fp.markers:,} ({export.layout})",
        f"Header:      {declared or 'no vendor, chip or build declared'}",
    ]
    best = detection.best
    if best is None:
        return "\n".join([*lines, "Detected:    no catalogued revision"])
    revision = best.revision
    match = {
        "exact": "identical marker set and coordinates",
        "markers": "identical marker set; coordinates differ (another build?)",
        "closest": "closest catalogued revision"
        + (" (estimated)" if not best.exact_score else ""),
    }[best.match]
    lines += [
        f"Detected:    {_label(revision)} [{revision.id}]",
        f"Match:       {match}",
        f"Confidence:  {detection.confidence:.3f}"
        + (" (ambiguous: next candidate is as close)" if detection.ambiguous else ""),
        f"Build:       {display_build(revision.build) or revision.build} (revision); "
        f"{(display_build(export.declared_build) or export.declared_build) if export.declared_build else 'not declared'} (file)",
        f"Template:    {_template_text(revision)}",
    ]
    if best.match != "exact" and revision.markers != fp.markers:
        lines.append(
            f"Revision has {revision.markers:,} markers; this file has {fp.markers:,}."
        )
    others = detection.candidates[1:]
    if others:
        lines.append("Next candidates:")
        lines += [
            f"  {c.score:.3f}{'~' if not c.exact_score else ' '} "
            f"{_label(c.revision)} [{c.revision.id}]"
            for c in others
        ]
    return "\n".join(lines)


def _render_catalogue(revisions: tuple[Revision, ...]) -> str:
    lines = []
    for revision in revisions:
        observed = (
            f"; {revision.exports} public exports {revision.period or ''}".rstrip()
            if revision.exports
            else ""
        )
        lines.append(
            f"{revision.id}: {_label(revision)}; {revision.markers:,} markers, "
            f"{revision.build}{observed}"
        )
        lines.append(f"    template: {_template_text(revision)}")
        if not revision.detectable:
            lines.append(
                "    composite marker list, not a chip; not used for detection"
            )
    return "\n".join(lines)


def _html_catalogue(revisions: tuple[Revision, ...]) -> str:
    def cell(value: object) -> str:
        return f"<td>{html.escape('' if value is None else str(value))}</td>"

    rows = "\n".join(
        "<tr"
        + ("" if r.detectable else ' class="composite"')
        + ">"
        + "".join(
            cell(value)
            for value in (
                r.id,
                r.vendor,
                r.chip,
                r.variant,
                r.revision,
                display_build(r.build) or r.build,
                f"{r.markers:,}",
                f"{r.exports} {r.period or ''}".strip() if r.exports else "",
                _template_text(r),
            )
        )
        + "</tr>"
        for r in revisions
    )
    headers = "".join(
        f"<th>{name}</th>"
        for name in (
            "ID",
            "Vendor",
            "Chip",
            "Variant",
            "Revision",
            "Build",
            "Markers",
            "Public exports",
            "Template",
        )
    )
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Known microarray chips</title>
<style>
:root {{ color-scheme: light dark; font-family: system-ui, sans-serif; }}
body {{ margin: 2rem; }}
table {{ border-collapse: collapse; width: 100%; font-size: 0.9rem; }}
th, td {{ border-bottom: 1px solid #8884; padding: 0.35rem 0.6rem; text-align: left;
  vertical-align: top; }}
th {{ position: sticky; top: 0; background: Canvas; }}
td:nth-child(7) {{ text-align: right; font-variant-numeric: tabular-nums; }}
tr.composite {{ opacity: 0.6; }}
</style>
</head>
<body>
<h1>Known microarray chips</h1>
<p>{len(revisions)} catalogued revisions. Dimmed rows are composite marker lists,
not chips, and are not used for detection.</p>
<table>
<thead><tr>{headers}</tr></thead>
<tbody>
{rows}
</tbody>
</table>
</body>
</html>
"""


def _raw_stem(path: Path) -> str:
    """File stem stripping common archive/text extensions so outputs read cleanly."""
    name = path.name
    for suffix in (".gz", ".zip", ".txt", ".csv", ".tsv"):
        if name.lower().endswith(suffix):
            name = name[: -len(suffix)]
    return name or path.stem


def _run_detailed(params: MicroarrayIdentifyParams) -> None:
    result = current_result()
    input_file = str(params.input)
    verify_paths_exist({"--input": input_file})
    summary = analyze_raw_file(
        input_file,
        template_roots=_template_roots(str(params.ref) if params.ref else None),
        ref_hint=params.ref,
    )
    detection = summary.detection
    best = detection.best
    totals = summary.totals
    result.set_details(
        {
            **summary.to_dict(),
            "detection": _detection_json(detection),
        }
    )
    result.add_metrics(
        probes=totals.num_probes,
        nocalls=totals.nocalls,
        sequences=len(summary.sequences),
        alleles=len(summary.alleles),
        heterozygous_pct=round(totals.het_pct, 3)
        if totals.het_pct is not None
        else None,
        homozygous_pct=round(totals.hom_pct, 3) if totals.hom_pct is not None else None,
        reference_pct=round(totals.ref_full_pct, 3)
        if totals.ref_full_pct is not None
        else None,
        half_variant_pct=round(totals.ref_half_pct, 3)
        if totals.ref_half_pct is not None
        else None,
        variant_pct=round(totals.ref_var_pct, 3)
        if totals.ref_var_pct is not None
        else None,
        revision=best.revision.id if best else None,
        build=summary.build,
        inferred_sex=summary.inferred_sex,
    )
    if detection.ambiguous:
        result.warn(
            "chip_ambiguous",
            "The next candidate revision matches this file as closely as the best one.",
        )
    set_card_html(result, render_raw_info_body_html(summary))

    stem_name = f"{_raw_stem(Path(input_file))}_raw_info"
    if (folder := params.detailed_page_folder()) is not None:
        from wgsextract_cli.core.output_location import reports_dir_for

        base_folder = folder.expanduser().absolute()
        report_dir = reports_dir_for(base_folder)
        page = report_dir / f"{stem_name}.html"
        page.parent.mkdir(parents=True, exist_ok=True)
        html_doc = render_raw_info_html(summary, version=__version__)
        with tempfile.TemporaryDirectory(
            dir=page.parent, prefix=".wgse_raw_info_"
        ) as work:
            staged_page = Path(work) / page.name
            staged_page.write_text(html_doc, encoding="utf-8", newline="\n")
            publish_output_set({staged_page: page})
        result.set_manifest_stem(base_folder / stem_name)
        result.add_output(page, "raw_info_html", kind="html")
    human_output(render_raw_info_text(summary))


def _run_list(params: MicroarrayIdentifyParams, *, combined: bool = False) -> None:
    result = current_result()
    revisions = load_catalogue()
    revisions_json = [_revision_json(r) for r in revisions]
    if combined:
        result.set_details({**(result.details or {}), "revisions": revisions_json})
    else:
        result.set_details({"revisions": revisions_json})
    result.add_metrics(revisions=len(revisions))
    if (folder := params.list_page_folder()) is not None:
        from wgsextract_cli.core.output_location import reports_dir_for

        base_folder = folder.expanduser().absolute()
        report_dir = reports_dir_for(base_folder)
        page = report_dir / "known_chips.html"
        page.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(page, _html_catalogue(revisions).encode("utf-8"), new_mode=0o666)
        if not combined:
            result.set_manifest_stem(base_folder / "known_chips")
        result.add_output(page, "chip_list_html")
    catalogue_text = _render_catalogue(revisions)
    if combined:
        human_output(f"\nKnown microarray chips ({len(revisions)}):\n{catalogue_text}")
    else:
        human_output(catalogue_text)


def run_chip(params: MicroarrayIdentifyParams) -> None:
    result = current_result()
    if params.detailed:
        _run_detailed(params)
        if params.list_revisions:
            _run_list(params, combined=True)
        return
    if params.list_revisions:
        _run_list(params)
        return
    input_file = str(params.input)
    verify_paths_exist({"--input": input_file})
    export = read_raw_export(input_file)
    detection = detect(
        export, template_roots=_template_roots(str(params.ref) if params.ref else None)
    )
    result.set_details(_detection_json(detection))
    best = detection.best
    result.add_metrics(
        markers=export.fingerprint.markers,
        revision=best.revision.id if best else None,
        match=best.match if best else None,
        confidence=round(detection.confidence, 6),
        ambiguous=detection.ambiguous,
    )
    if detection.ambiguous:
        result.warn(
            "chip_ambiguous",
            "The next candidate revision matches this file as closely as the best one.",
        )
    human_output(_render(detection))


run = cli_handler(MicroarrayIdentifyParams, run_chip)
