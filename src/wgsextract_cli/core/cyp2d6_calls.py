"""Translate CYP2D6 calls between evidence formats."""

import re

# PharmCAT (after CPIC) bins 3 or more copies of these alleles as x≥3; others,
# such as *41x3, keep their count.
_BINNED_AT_3 = ("*1", "*2", "*4")


def pharmcat_copy_numbers(genotype: str) -> str:
    """Cyrius's *1/*2x3 as PharmCAT names it: *1/*2x≥3."""

    def name(match: re.Match[str]) -> str:
        allele, copies = match.group(1), int(match.group(2))
        return f"{allele}x≥3" if allele in _BINNED_AT_3 and copies >= 3 else match[0]

    return re.sub(r"(\*\d+)x(\d+)", name, genotype)
