"""Interpret the gene calls recorded in PharmCAT phenotype JSON."""

import json
from dataclasses import dataclass
from typing import Any


@dataclass
class GeneCall:
    gene: str
    status: str
    # Each alternative's diplotype, phenotype and the CPIC lookup keys
    # PharmCAT matched it by ("1.0", "Normal Metabolizer", "*57:01 positive").
    alternatives: list[dict[str, Any]]
    phenotype_consistent: bool
    # MATCHER (called from the VCF), OUTSIDE (an --outside-call) or NONE.
    call_source: str | None = None
    activity_score: str | int | float | None = None
    activity_score_consistent: bool = False

    @property
    def diplotype(self) -> str:
        values = " OR ".join(a["diplotype"] for a in self.alternatives)
        return (
            f"Ambiguous: {values}"
            if self.status == "ambiguous"
            else values or "No call"
        )

    @property
    def phenotype(self) -> str:
        if self.status == "no_call":
            return "No call; no definitive guidance."
        if self.phenotype_consistent:
            return str(self.alternatives[0]["phenotype"])
        return (
            "Conflicting or unknown phenotypes; no definitive guidance. "
            + "; ".join(
                f"{a['diplotype']}: {a['phenotype']}" for a in self.alternatives
            )
        )


def summarize(phenotype_json: str) -> list[GeneCall]:
    """One gene result, preserving alternative diplotypes and explicit no-calls."""
    with open(phenotype_json, encoding="utf-8") as f:
        reports = json.load(f).get("geneReports", {})
    rows: list[GeneCall] = []
    for gene, report in sorted(reports.items()):
        alternatives: list[dict[str, Any]] = []
        unknown = False
        for diplotype in report.get("recommendationDiplotypes") or []:
            alleles = [(diplotype.get("allele1") or {}).get("name") or "?"]
            if (second := diplotype.get("allele2")) is not None:
                alleles.append(second.get("name") or "?")
            unknown |= any(
                a.lower() in {"unknown", "?", "no call", "no-call"} for a in alleles
            )
            phenotype = ", ".join(diplotype.get("phenotypes") or []) or "-"
            alternative = {
                "diplotype": "/".join(alleles),
                "phenotype": phenotype,
                "lookup_keys": [str(k) for k in diplotype.get("lookupKey") or []],
                "activity_score": diplotype.get("activityScore"),
            }
            if alternative not in alternatives:
                alternatives.append(alternative)
        status = (
            "ambiguous"
            if len(alternatives) > 1
            else "no_call"
            if unknown or not alternatives
            else "resolved"
        )
        consistent = (
            bool(alternatives)
            and not unknown
            and (
                len({a["phenotype"] for a in alternatives}) == 1
                and alternatives[0]["phenotype"].lower()
                not in {"-", "unknown", "no call", "n/a"}
            )
        )
        score = alternatives[0]["activity_score"] if alternatives else None
        score_consistent = (
            score is not None
            and str(score).strip().lower()
            not in {"", "-", "n/a", "no result", "unknown"}
            and all(a["activity_score"] == score for a in alternatives)
        )
        rows.append(
            GeneCall(
                gene,
                status,
                alternatives,
                consistent,
                report.get("callSource"),
                activity_score=score if score_consistent else None,
                activity_score_consistent=score_consistent,
            )
        )
    return rows
