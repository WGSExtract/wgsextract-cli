"""What `health acmg` (issue 629) writes, for the commands that read it back.

`health acmg` adds fastVEP's automated ACMG/AMP class of each ALT allele to a
VCF as three Number=A INFO fields. `vcf export` turns them into columns and
`report` lists the P/LP calls; both repeat the disclaimer, because the classes
are a research aid, never a diagnosis.
"""

from __future__ import annotations

from wgsextract_cli.core.utils import UsageError
from wgsextract_cli.policy import default_clinical_disclaimer, disclaimer_rule

_ACMG_RULE = disclaimer_rule("acmg")
DISCLAIMER = default_clinical_disclaimer("acmg")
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
    if _ACMG_RULE.requires_opt_in and not research_acmg:
        raise UsageError(
            f"health acmg runs only with {_ACMG_RULE.opt_in_cli_flag} "
            f"({_ACMG_RULE.opt_in_api_field} in the API), "
            f"which confirms that you read this: {DISCLAIMER}"
        )
