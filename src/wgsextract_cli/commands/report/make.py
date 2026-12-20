"""``report``: a sample's results as a local HTML, Markdown and JSON report."""

import json
from pathlib import Path

from wgsextract_cli.api._specs.report import ReportMakeParams
from wgsextract_cli.core import cpic_data, pgx_context, resource_releases
from wgsextract_cli.core import personal_report as pr
from wgsextract_cli.core.atomic_output import safe_output
from wgsextract_cli.core.results import current_result, human_output
from wgsextract_cli.core.table_writer import (
    check_format,
    provenance,
    table_path,
    write_table,
)
from wgsextract_cli.core.utils import UsageError


def _write_text(path: Path, text: str) -> None:
    with (
        safe_output(path) as staged,
        open(staged, "w", encoding="utf-8", newline="\n") as stream,
    ):
        stream.write(text)


def run_report(params: ReportMakeParams) -> None:
    folder = params.folder
    if not folder.is_dir():
        raise UsageError(f"Sample folder not found: {folder}")
    check_format(params.table_format)
    outdir = (params.outdir or folder).expanduser().absolute()
    outdir.mkdir(parents=True, exist_ok=True)
    extra = list(params.results)
    if outdir != folder:
        extra.append(outdir)
    context = cpic = None
    if params.pgx_context is not None:
        context = pgx_context.load(params.pgx_context)
        cpic = cpic_data.load()
    sources = pr.sample_sources(folder, params.input, extra)
    report = pr.build_report(
        folder,
        input_file=params.input,
        sources=sources,
        gene_list=params.gene_list,
        sample=params.sample,
        pgx_context=context,
        cpic=cpic,
    )

    result = current_result()
    for source in sources:
        result.add_input(source.manifest, "manifest")
    for record in resource_releases.cited_resources(folder, report, sources):
        result.add_resource(record)
    if (review := report["sections"].get("medication_review")) is not None:
        # The guidance depends on both: a changed medication list or CPIC
        # release gives a different review.
        result.add_input(params.pgx_context, "pgx_context")
        result.add_input(cpic_data.ensure(), "cpic_data")
        result.add_metrics(
            cpic_release=review["cpic"]["release"],
            cpic_sha256=review["cpic"]["sha256"],
            pgx_rules_version=review["rules"]["version"],
            pgx_rules_sha256=review["rules"]["sha256"],
            pgx_context_sha256=review["context"]["sha256"],
        )
    from wgsextract_cli.core.output_location import reports_dir_for

    report_dir = reports_dir_for(outdir)
    report_dir.mkdir(parents=True, exist_ok=True)
    stem = report_dir / f"{report['sample']['name']}_personal_report"
    base = pr.link_base(folder, report_dir)
    html_path = Path(f"{stem}.html")
    md_path = Path(f"{stem}.md")
    json_path = Path(f"{stem}.json")
    table = Path(table_path(report_dir / f"{report['sample']['name']}_personal_report_findings",
                            params.table_format))  # fmt: skip
    _write_text(html_path, pr.render_html(report, base))
    _write_text(md_path, pr.render_markdown(report, base))
    _write_text(json_path, json.dumps(report, indent=2, ensure_ascii=False) + "\n")
    rows = write_table(
        table,
        pr.FINDING_COLUMNS,
        pr.table_rows(report),
        params.table_format,
        metadata=provenance([s.manifest for s in sources]),
    )
    result.set_manifest_stem(stem)
    result.add_output(html_path, "report_html")
    result.add_output(md_path, "report_markdown")
    result.add_output(json_path, "report_json")
    result.add_output(table, "findings_table", metrics={"rows": rows})

    sections = pr.section_items(report["sections"])
    labels = [f["confidence"] for f in pr.findings(report)]
    result.add_metrics(
        findings=len(labels),
        **{f"findings_{label}": labels.count(label) for label in pr.CONFIDENCE},
        **{f"section_{name}": s["status"] for name, s in sections},
    )
    for name, section in sections:
        if section["status"] == "failed":
            result.warn(
                "section_failed",
                f"{section['title']}: {section.get('error', 'the run failed')}",
                section=name,
            )
        for warning in section["warnings"]:
            if warning["code"] == pr.NEWER_ATTEMPT_FAILED:
                result.warn(
                    pr.NEWER_ATTEMPT_FAILED,
                    f"{section['title']}: {warning['message']}",
                    section=name,
                )
    result.set_details(report)

    human_output(f"Report of {report['sample']['name']} ({folder})")
    for _, section in sections:
        line = section["summary"] or section["status"].replace("_", " ")
        human_output(f"  {section['title']}: {line}")
        for warning in section["warnings"]:
            if warning["code"] == pr.NEWER_ATTEMPT_FAILED:
                human_output(f"    newer attempt failed: {warning['message']}")
        for missing in section["missing"]:
            human_output(f"    not run: {missing['what']}: {missing['command']}")
    human_output(f"\n{pr.NOT_DIAGNOSIS} Open {html_path}")
    human_output(f"Also: {md_path.name}, {json_path.name}, {table.name}")


__all__ = ["run_report"]
