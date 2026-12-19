"""Discovery filtering and step-result recording for ``analyze``, decoupled from CLI dispatch."""

from __future__ import annotations

import json
import logging
import re
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from contextvars import ContextVar
from pathlib import Path
from typing import TypeVar, cast

from wgsextract_cli.commands.workflow._sample import filter_structural_discoveries
from wgsextract_cli.core import variant_confidence
from wgsextract_cli.core.artifacts import artifact_from_dict, finished_step
from wgsextract_cli.core.result_card import CARD_ROLE
from wgsextract_cli.core.results import Scalar, current_result, human_output
from wgsextract_cli.core.steps import StepRun
from wgsextract_cli.core.utils import WGSExtractError, run_command
from wgsextract_cli.core.variant_files import ensure_vcf_indexed

# The step running now: its subcommands' result documents add the files they
# read (annotation data, the reference) to its inputs.
_RUNNING: ContextVar[StepRun | None] = ContextVar("analyze_step", default=None)

# bcftools `~` uses POSIX basic regex: "|" and "()" are literals, so match each
# SpliceAI delta score >= 0.8 (fields are "|0.85|" or "|1.00|") separately.
# INFO annotations copied into the discovery confidence table, when present.
DISCOVERY_COLUMNS = (
    "CLNSIG", "CLNDN", "GNOMAD_AF", "REVEL", "SpliceAI", "am_pathogenicity",
)  # fmt: skip
CLINVAR_PATHOGENIC_EXPR = (
    'INFO/CLNSIG ~ "Pathogenic" || INFO/CLNSIG ~ "Likely_pathogenic"'
)
SPLICEAI_HIGH_EXPR = 'INFO/SpliceAI ~ "[|]0[.][89]" || INFO/SpliceAI ~ "[|]1[.]0"'


_T = TypeVar("_T")


def _workflows_attr(name: str, default: _T) -> _T:
    """Honor monkeypatches applied to ``commands._analyze_workflows`` when loaded."""
    workflows = sys.modules.get(f"{__package__}._analyze_workflows")
    if workflows is not None and hasattr(workflows, name):
        return cast(_T, getattr(workflows, name))
    return default


def _safe_console_text(value: object) -> str:
    text = str(value)
    encoding = getattr(sys.stdout, "encoding", None) or "utf-8"  # None: pythonw
    try:
        text.encode(encoding)
    except UnicodeEncodeError:
        return text.encode(encoding, errors="replace").decode(encoding)
    return text


def _print(value: object = "") -> None:
    output_fn = _workflows_attr("human_output", human_output)
    output_fn(_safe_console_text(value))


def _scalars(values: object) -> dict[str, Scalar]:
    if not isinstance(values, dict):
        return {}
    return {
        str(key): value
        for key, value in values.items()
        if value is None or isinstance(value, str | int | float | bool)
    }


def run_discovery_filter(
    ann_vcf: str,
    v_type: str,
    out_vcf: str,
    thresholds: variant_confidence.Thresholds | None = None,
    samples: Sequence[str | None] = (),
    called: str | None = None,
    clinvar: str | None = None,
    reference: str | None = None,
    sample: str | None = None,
) -> int:
    """Dynamically builds filter based on type and headers."""
    run_cmd = _workflows_attr("run_command", run_command)
    ensure_indexed = _workflows_attr("ensure_vcf_indexed", ensure_vcf_indexed)
    filter_structural = _workflows_attr(
        "filter_structural_discoveries", filter_structural_discoveries
    )
    vc = _workflows_attr("variant_confidence", variant_confidence)
    get_result = _workflows_attr("current_result", current_result)
    clinvar_expr = _workflows_attr("CLINVAR_PATHOGENIC_EXPR", CLINVAR_PATHOGENIC_EXPR)
    spliceai_expr = _workflows_attr("SPLICEAI_HIGH_EXPR", SPLICEAI_HIGH_EXPR)
    discovery_columns = _workflows_attr("DISCOVERY_COLUMNS", DISCOVERY_COLUMNS)

    try:
        res_h = run_cmd(
            ["bcftools", "view", "-h", ann_vcf],
            capture_output=True,
        )
        header = res_h.stdout
    except (OSError, subprocess.SubprocessError, WGSExtractError) as e:
        logging.warning(
            f"Annotation header inspection failed; using baseline filter: {e}"
        )
        header = ""

    # Build Logic: Rare OR Pathogenic OR High Impact
    filters = []

    def has_info(tag: str) -> bool:
        # INFO only: a FORMAT tag of the same name (FORMAT/AF) isn't filterable.
        return f"##INFO=<ID={tag}," in header

    # Rare, by gnomAD's population frequency. (A caller's own INFO/AF is the
    # frequency within its call set, 0.5 or 1 for one person, so it isn't used.)
    if has_info("GNOMAD_AF"):
        filters.append('INFO/GNOMAD_AF < 0.01 || INFO/GNOMAD_AF == "."')

    # Pathogenic
    if has_info("CLNSIG"):
        filters.append(clinvar_expr)

    if v_type == "snp-indel":
        if has_info("REVEL"):
            filters.append("INFO/REVEL > 0.7")
        if has_info("SpliceAI"):
            filters.append(spliceai_expr)
        if has_info("am_pathogenicity"):
            filters.append("INFO/am_pathogenicity > 0.7")

    # Combine with OR
    if filters:
        filter_expr = " || ".join(filters)
    else:
        filter_expr = "QUAL > 30"

    _print(f"Applying Discovery Filter: {filter_expr}")

    if v_type != "snp-indel":
        # Structural and copy-number calls carry no per-allele read evidence
        # the confidence rules understand, so they are filtered unlabelled.
        try:
            filter_structural(ann_vcf, out_vcf, header, filter_expr, sample)
            ensure_indexed(out_vcf)
            res = run_cmd(["bcftools", "view", "-H", out_vcf], capture_output=True)
        except (OSError, subprocess.SubprocessError, WGSExtractError) as e:
            raise WGSExtractError(f"Discovery filter failed for {v_type}: {e}") from e
        count = len(res.stdout.strip().split("\n")) if res.stdout.strip() else 0
        _print(f"Found {count} significant variants.")
        get_result().add_output(
            out_vcf, "significant_variants", metrics={"variants": count}
        )
        return count

    columns = tuple(tag for tag in discovery_columns if has_info(tag))
    try:
        summary = vc.label_vcf(
            ann_vcf,
            out_vcf,
            thresholds or vc.thresholds_from(),
            include=filter_expr,
            summary_columns=columns,
            samples=samples,
            sample=sample,
        )
        if called is not None:
            # The reference evidence of the caller's VCF: at the significant
            # calls, and at the ClinVar pathogenic sites the filter looked for.
            from wgsextract_cli.commands.annotate.clinvar_revel import pathogenic_sites

            with tempfile.TemporaryDirectory(
                prefix=".wgse_evidence_", dir=Path(out_vcf).parent
            ) as work:
                sites = (
                    pathogenic_sites(clinvar, clinvar_expr, reference, work)
                    if clinvar and reference and has_info("CLNSIG")
                    else None
                )
                vc.add_reference_evidence(
                    summary, called, work, clinvar_sites=sites, reference=reference
                )
    except (OSError, subprocess.SubprocessError, WGSExtractError) as e:
        raise WGSExtractError(f"Discovery filter failed for {v_type}: {e}") from e
    count = int(summary.records)
    _print(f"Found {count} significant variants.")
    counts = ", ".join(f"{summary.counts[label]} {label}" for label in vc.LABELS)
    _print(f"Confidence of the {summary.carried} carried calls: {counts}.")
    table = re.sub(r"\.vcf\.gz$", ".confidence.tsv", out_vcf)
    vc.write_table(table, summary, columns, f"Significant {v_type} variants")
    vc.record(
        summary,
        output=out_vcf,
        role="significant_variants",
        what=f"significant {v_type} calls",
        table=table,
        clinical=vc.clinical_count(summary),
    )
    return count


def record_step_result(
    document: Path, *, transient_input: str | None = None
) -> dict[str, Scalar]:
    """Carry a step's result document into this run's: its manifest, its
    outputs with their metrics and its warnings with their details. Return
    the step's top-level metrics separately."""
    get_result = _workflows_attr("current_result", current_result)
    try:
        step = json.loads(document.read_text(encoding="utf-8"))
        command = str(step["command"])
        outputs = list(step.get("outputs") or [])
        warnings = list(step.get("warnings") or [])
        inputs = list(step.get("inputs") or [])
        # Callers record their resolved FASTA as provenance, not as an input.
        reference = (step.get("provenance") or {}).get("reference") or {}
        if isinstance(reference, dict) and reference.get("path"):
            inputs.append({"role": "reference", "path": reference["path"]})
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {}
    if running := _RUNNING.get():
        temporary = Path(transient_input).resolve().parent if transient_input else None
        declared = {
            str(Path(p).absolute()) for p in running.decision.step.inputs.values() if p
        }
        for item in inputs:
            path = item.get("path") if isinstance(item, dict) else None
            if (
                path
                and str(Path(path).absolute()) not in declared
                and (
                    temporary is None
                    or not Path(path).resolve().is_relative_to(temporary)
                )
            ):
                running.add_input(f"{item.get('role') or 'input'}:{path}", path)
    result = get_result()
    child = step.get("run")
    child = child if isinstance(child, dict) else {}
    if running:
        status = step.get("status") or "ok"
        finished_step(running.metrics, child.get("id"), command, status)
    if step.get("manifest"):
        result.add_output(step["manifest"], "step_manifest", kind="json")
    for output in outputs:
        # A step's card describes that step; the analyze run gets its own.
        if (
            isinstance(output, dict)
            and output.get("path")
            and output.get("role")
            and output.get("role") != CARD_ROLE
        ):
            result.add_output(
                output["path"],
                output["role"],
                kind=output.get("kind"),
                metrics=_scalars(output.get("metrics")),
                artifact=artifact_from_dict(output.get("artifact")),
            )
    for item in warnings:
        if isinstance(item, dict) and item.get("code"):
            # The step already logged it; record it without logging it twice.
            details = {**_scalars(item.get("details")), "step": command}
            result.warn(str(item["code"]), str(item.get("message", "")), **details)
    return _scalars(step.get("metrics"))
