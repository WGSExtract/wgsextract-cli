"""ClinVar assertion support, separate from the sequencing call's confidence."""

import json
from collections.abc import Mapping, Sequence
from typing import Annotated, Any, TypedDict
from urllib.parse import unquote

from wgsextract_cli.core.chromosomes import strip_chr_prefix
from wgsextract_cli.core.output_schema import Constraints

IDENTITY = "WGSE_CLINVAR_ID"
GERMLINE = "WGSE_CLINVAR_GERMLINE"
STARS = "WGSE_CLINVAR_STARS"
TIER = "WGSE_CLINVAR_REVIEW"
COMPONENTS = "WGSE_MNV_COMPONENTS"
ORIGIN = "WGSE_ORIGINAL"
COMPONENT_CONF = "WGSE_MNV_COMPONENT_CONF"
COMPONENT_REASONS = "WGSE_MNV_COMPONENT_REASONS"


class ClinicalEvidenceDocument(TypedDict, total=False):
    id: str | None
    review_status: str | None
    stars: Annotated[int | None, Constraints(minimum=0, maximum=4)]
    review_tier: str
    conflict: bool
    conflict_evidence: str | None


def review_evidence(info: Mapping[str, object]) -> ClinicalEvidenceDocument:
    status = str(info.get("CLNREVSTAT") or "")
    if "practice_guideline" in status:
        stars, tier = 4, "practice guideline"
    elif "reviewed_by_expert_panel" in status:
        stars, tier = 3, "expert panel"
    elif "multiple_submitters" in status and "no_conflicts" in status:
        stars, tier = 2, "multiple submitters, no conflicts"
    elif "criteria_provided" in status and "no_assertion_criteria" not in status:
        stars, tier = 1, "criteria provided"
    else:
        stars, tier = 0, "no assertion criteria"
    if not status or status == ".":
        tier = "review status unavailable"
    conflict = str(info.get("CLNSIGCONF") or "")
    conflicting = "conflict" in str(info.get("CLNSIG") or "").lower() or (
        bool(conflict) and conflict != "."
    )
    identity = info.get(IDENTITY)
    return ClinicalEvidenceDocument(
        id=str(identity) if identity else None,
        review_status=status or None,
        stars=stars if status and status != "." else None,
        review_tier=tier,
        conflict=conflicting,
        conflict_evidence=conflict or None,
    )


def matched_germline_aggregate(
    info: Mapping[str, str],
    numbers: Mapping[str, str],
    alt_count: int,
    alt_index: int,
    clinical: Mapping[str, str | None],
    significance: str | None,
) -> str | None:
    """Only direct CLNSIG with a bound ClinVar Variation ID, never VEP text."""
    identity = clinical[IDENTITY]
    if not identity or not identity.isascii() or not identity.isdecimal():
        return None
    if not significance:
        return None
    claims = info.get(GERMLINE, "").split(",")
    marked = (
        numbers.get(GERMLINE) == "A"
        and len(claims) == alt_count
        and claims[alt_index - 1] == significance
    )
    for key in (IDENTITY, "CLNSIG", "CLNREVSTAT", "CLNSIGCONF"):
        raw = info.get(key)
        if not raw or raw == ".":
            continue
        number = numbers.get(key)
        if number in {"A", "R"}:
            if len(raw.split(",")) != alt_count + (number == "R"):
                return None
        elif alt_count != 1 or not marked:
            # Scalar fields can survive splitting unchanged. A per-ALT
            # germline assertion from the exact-match annotator binds them.
            return None
    return unquote(significance)


def nonredundant_calls(calls: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Subtract only the component copies established by a composed MNV."""

    def key(call: Mapping[str, Any]) -> tuple[str, str, str, str]:
        return (
            strip_chr_prefix(str(call.get("chrom"))),
            str(call.get("pos")),
            str(call.get("ref")),
            str(call.get("alt")),
        )

    covered: dict[tuple[tuple[str, str, str, str], str, str], set[int]] = {}
    annotated = [dict(call) for call in calls]
    for call in annotated:
        try:
            parts = json.loads(unquote(str(call.get(COMPONENTS) or "[]")))
            if not parts:
                continue
            phase_sets = {
                dict(
                    zip(
                        part["format"].split(":"),
                        part["sample"].split(":"),
                        strict=False,
                    )
                )["PS"]
                for part in parts
            }
            (ps,) = phase_sets
            if (
                not ps.isascii()
                or not ps.isdecimal()
                or str(call.get("phase_set", ps)) != ps
            ):
                continue
            gt = str(call.get("genotype", "")).split("|")
            if len(gt) != 2 or not set(gt) <= {"0", "1"}:
                continue
            haplotypes = {h for h, allele in enumerate(gt) if allele == "1"}
            call["_mnv_phase_set"] = ps
            for component in parts:
                for gene in call.get("_report_gene_symbols", [""]):
                    covered.setdefault((key(component), gene, ps), set()).update(
                        haplotypes
                    )
        except (ValueError, KeyError, TypeError, IndexError, AttributeError):
            continue
    result = []
    for call in annotated:
        genes = call.get("_report_gene_symbols", [""])
        if not genes:
            result.append(call)
            continue
        groups: dict[tuple[str, str], list[str]] = {}
        for gene in genes:
            residual, phase = "", ""
            ps = str(call.get("phase_set", ""))
            matched = covered.get((key(call), gene, ps))
            if matched:
                gt = str(call.get("genotype", "")).split("|")
                if len(gt) == 2 and set(gt) <= {"0", "1"}:
                    remaining = [
                        "1" if allele == "1" and h not in matched else "0"
                        for h, allele in enumerate(gt)
                    ]
                    if "1" not in remaining:
                        continue
                    residual, phase = "|".join(remaining), ps
            groups.setdefault((residual, phase), []).append(gene)
        for (residual, phase), retained_genes in groups.items():
            retained = dict(call)
            if "_report_gene_symbols" in call:
                retained["_report_gene_symbols"] = retained_genes
            if residual:
                retained["_gene_genotype"] = residual
                retained["_mnv_phase_set"] = phase
                retained["_mnv_residual_copies"] = residual.split("|").count("1")
            result.append(retained)
    return result
