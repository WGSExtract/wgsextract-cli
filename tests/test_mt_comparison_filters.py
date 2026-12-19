"""Marshall 2020 Table 1 positional mask, not mitoLEAF's observed subset."""

import re

from wgsextract_cli.core.mt_comparison_filters import (
    MARSHALL_2020_POSITIONS,
    MT_COMPARISON_EXCLUDED_POSITIONS,
    comparison_positions,
)

# Independent transcription of BOTH columns of primary-paper Table 1:
# https://pmc.ncbi.nlm.nih.gov/articles/PMC7599696/#genes-11-01140-t001
# Also checked against supplement Table S1, including inversion/deletion rows.
_TABLE_1_HOMOPLASMIC = """
T616C C1494T A1555G C3303T G3376A G3460A G3635A G3697A G3700A
G3733A C4171A A4300G A7445G C7471CC G7497A T7511C T8528C T8851C
T8993G T9035C T9176C T9176G T9185C T9205del A9206del T10158C
G10197A T10663C G11778A G13051A T13094C G14459A C14482A C14482G
T14484C C14568T T14674C T14709C
"""
_TABLE_1_HETEROPLASMIC = """
G583A T616C G1606A A1630G G1644A A3243G A3243T C3256T T3258C
A3260G T3271del T3271C A3280G T3291C A3302G C3303T G3376A G3460A
G3697A G3733A G3890A A3902G C3904A T3905A T3906G C3908T C4171A
G4298A A4300G G4308A G4332A G4450A G5521A A5537AT G5650A A5690G
G5703A T5728C A7445G C7471CC G7497A T7510C T7511C T8306C G8313A
G8340A A8344G T8356C G8363A T8528C T8851C G8969A T8993C T8993G
T9035C A9155G T9176C T9176G T9185C T10010C T10158C T10191C G10197A
C11777A G11778A G12147A C12258A G12276A G12294A G12315A G12316A
T12706C G13042A T13094C G13513A A13514G G14459A C14482A C14482G
T14484C T14487C A14495G T14709C G14710A T14849C T14864C A15579G
"""


def test_marshall_2020_loads_exactly_table_1_positions() -> None:
    expected = frozenset(
        int(p)
        for p in re.findall(
            r"[ACGT]([0-9]+)", _TABLE_1_HOMOPLASMIC + _TABLE_1_HETEROPLASMIC
        )
    )
    assert len(expected) == 92
    assert MARSHALL_2020_POSITIONS == expected


def test_comparison_positions_excludes_both_sides_without_assuming_reference() -> None:
    sample = [309, 310, 3107, 5752, 11778, 14674, 9205, 9206, 3902, 3908]
    published = [309, 315, 3107, 5752, 11778, 14674, 9205, 9206, 3902, 3908]
    assert comparison_positions(sample, published) == frozenset({309, 5752})
    assert comparison_positions(published, sample) == frozenset({309, 5752})
    assert comparison_positions([], published) == frozenset()


def test_comparison_positions_additional_verified_exclusions() -> None:
    excluded = MT_COMPARISON_EXCLUDED_POSITIONS | {309}
    assert comparison_positions(
        [309, 310, 3107, 11778], [309, 310, 3107, 11778], excluded=excluded
    ) == frozenset({310})


def test_comparison_exclusion_union_adds_only_placeholder_to_marshall() -> None:
    assert MT_COMPARISON_EXCLUDED_POSITIONS == MARSHALL_2020_POSITIONS | {3107}
