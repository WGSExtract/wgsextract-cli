"""What `health acmg` (issue 629) writes, for the commands that read it back.

`health acmg` adds fastVEP's automated ACMG/AMP class of each ALT allele to a
VCF as three Number=A INFO fields. `vcf export` turns them into columns and
`report` lists the P/LP calls; both repeat the disclaimer, because the classes
are a research aid, never a diagnosis.
"""

from __future__ import annotations

from wgsextract_cli.core.utils import UsageError

DISCLAIMER = (
    "Research use only; not a diagnosis. These ACMG/AMP classes are computed "
    "automatically by fastVEP from public databases, without the clinical, "
    "family and functional evidence (PS3/BS3, PS4, PP1, PP4) a classification "
    "needs, and a VUS can mean that nothing was checked. Don't act on them "
    "without a clinical genetics professional."
)
CLASS, CRITERIA, TRANSCRIPT = "ACMG_CLASS", "ACMG_CRITERIA", "ACMG_TRANSCRIPT"
TAGS = (CLASS, CRITERIA, TRANSCRIPT)
# fastVEP's classes, most to least pathogenic.
CLASSES = {
    "P": "Pathogenic",
    "LP": "Likely pathogenic",
    "VUS": "Uncertain significance",
    "LB": "Likely benign",
    "B": "Benign",
}
PATHOGENIC = ("P", "LP")


def require_opt_in(research_acmg: bool) -> None:
    if not research_acmg:
        raise UsageError(
            "health acmg runs only with --research-acmg (research_acmg in the API), "
            f"which confirms that you read this: {DISCLAIMER}"
        )
