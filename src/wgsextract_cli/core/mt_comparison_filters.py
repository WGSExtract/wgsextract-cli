"""Published positional exclusions for future callable-site mtDNA comparison.

This is a comparison mask, not a clinical variant classifier. Exclude the
positions from BOTH input masks, irrespective of the allele observed. Apply
in original rCRS coordinates; moving an indel must not restore excluded or
uncalled evidence. Ranking/whole-haplotype mask transport is not implemented.
"""

from collections.abc import Iterable

MARSHALL_2020_SOURCE = "https://doi.org/10.3390/genes11101140"
MARSHALL_2020_TABLE = (
    "https://pmc.ncbi.nlm.nih.gov/articles/PMC7599696/#genes-11-01140-t001"
)
# Table 1: complete union of homoplasmic and heteroplasmic columns, not just
# variants observed in mitoLEAF. The paper specifies 92 unique positions.
# Include both bases of T9205del A9206del and all five inversion positions
# (3902, 3904, 3905, 3906, 3908). Allele-specific duplicates collapse here.
MARSHALL_2020_POSITIONS = frozenset(
    (
        583,
        616,
        1494,
        1555,
        1606,
        1630,
        1644,
        3243,
        3256,
        3258,
        3260,
        3271,
        3280,
        3291,
        3302,
        3303,
        3376,
        3460,
        3635,
        3697,
        3700,
        3733,
        3890,
        3902,
        3904,
        3905,
        3906,
        3908,
        4171,
        4298,
        4300,
        4308,
        4332,
        4450,
        5521,
        5537,
        5650,
        5690,
        5703,
        5728,
        7445,
        7471,
        7497,
        7510,
        7511,
        8306,
        8313,
        8340,
        8344,
        8356,
        8363,
        8528,
        8851,
        8969,
        8993,
        9035,
        9155,
        9176,
        9185,
        9205,
        9206,
        10010,
        10158,
        10191,
        10197,
        10663,
        11777,
        11778,
        12147,
        12258,
        12276,
        12294,
        12315,
        12316,
        12706,
        13042,
        13051,
        13094,
        13513,
        13514,
        14459,
        14482,
        14484,
        14487,
        14495,
        14568,
        14674,
        14709,
        14710,
        14849,
        14864,
        15579,
    )
)


# HaploGrep and EMPOP do not report rCRS's 3107 placeholder. It is not
# comparable on either side, independently of the Marshall Table 1 mask.
MT_COMPARISON_EXCLUDED_POSITIONS = MARSHALL_2020_POSITIONS | {3107}


def comparison_positions(
    sample_callable: Iterable[int],
    published_callable: Iterable[int],
    *,
    excluded: Iterable[int] = MT_COMPARISON_EXCLUDED_POSITIONS,
) -> frozenset[int]:
    """Intersect explicit rCRS callable masks, excluding sites on both sides.

    Absence from a variants-only file must not be supplied as callability.
    Additional verified exclusions can be passed as a union with
    MT_COMPARISON_EXCLUDED_POSITIONS (Marshall plus the 3107 placeholder);
    this function does not infer HaploGrep hotspots or a coverage cutoff.
    """
    return (
        frozenset(sample_callable).intersection(published_callable).difference(excluded)
    )
