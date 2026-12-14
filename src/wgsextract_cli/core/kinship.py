"""Kinship thresholds and relationship classification shared across ancestry and library checks."""

from __future__ import annotations

# Relatedness (twice the kinship) halfway between 1, 1/2, 1/4 and 1/8.
SAME_PERSON = 0.75
FIRST_DEGREE = 0.375
SECOND_DEGREE = 0.1875
THIRD_DEGREE = 0.09
# Parents and children share an allele at (nearly) every site; siblings don't.
PARENT_CHILD_MAX_IBS0 = 0.01
# Below this many sites genotyped in both, a pair's relatedness is noise.
MIN_SHARED_SITES = 500
# A sketch with almost no hom-ref calls holds only a VCF's variant sites.
CALLED_ONLY_MAX_HOM_REF = 0.05


def relationship(relatedness: float, ibs0: int, shared: int) -> str:
    """The closest degree of relationship to a relatedness (twice the
    kinship); IBS0 tells a parent and child from full siblings."""
    if shared < MIN_SHARED_SITES:
        return "too few shared sites"
    if relatedness >= SAME_PERSON:
        return "same person"
    if relatedness >= FIRST_DEGREE:
        if ibs0 / shared < PARENT_CHILD_MAX_IBS0:
            return "parent-child"
        return "full siblings"
    if relatedness >= SECOND_DEGREE:
        return "second-degree"
    if relatedness >= THIRD_DEGREE:
        return "third-degree"
    return "unrelated"
