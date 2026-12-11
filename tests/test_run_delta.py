"""Semantic genotype and source-status regressions for report delta."""

from pathlib import Path
from typing import Any

import pytest

from tests.htslib_helpers import needs_htslib
from tests.test_release_recheck_delta import (
    _clinvar_section,
    _delta,
    _edited,
    _variant_finding,
)
from tests.test_release_recheck_delta import (
    runs as runs,
)

pytestmark = needs_htslib


@pytest.mark.parametrize(
    ("before_calls", "after_calls", "phase_sets", "expected"),
    [
        pytest.param(
            ("0/1", "0/1"), ("1/0", "0/1"), (None, None), set(), id="unphased-order"
        ),
        pytest.param(
            ("0|1", "1|0"),
            ("1|0", "0|1"),
            (None, None),
            set(),
            id="implicit-block-relabel",
        ),
        pytest.param(
            ("0|1", "1|0"),
            ("0|1", "0|1"),
            (None, "."),
            {11, 14},
            id="implicit-trans-to-cis",
        ),
        pytest.param(
            ("0|1", "1|2"),
            ("0|1", "2|1"),
            ("7", "8"),
            {11, 14},
            id="multiallelic-phase",
        ),
        pytest.param(
            ("0/1", "0/1"), ("1/1", "0/1"), (None, None), {11}, id="allele-dosage"
        ),
    ],
)
def test_1923_genotype_delta_compares_alleles_and_relative_phase(
    runs: dict[str, Path],
    tmp_path: Path,
    before_calls: tuple[str, str],
    after_calls: tuple[str, str],
    phase_sets: tuple[str | None, str | None],
    expected: set[int],
) -> None:
    def report(name: str, calls: tuple[str, str], phase_set: str | None) -> Path:
        def edit(sections: dict[str, Any]) -> None:
            for pos, gt in zip((11, 14), calls, strict=True):
                _variant_finding(sections, pos)["variant"].update(
                    genotype=gt, phase_set=phase_set
                )

        return _edited(runs["november"], tmp_path / f"{name}.json", edit)

    section = _clinvar_section(
        _delta(
            report("before", before_calls, phase_sets[0]),
            report("after", after_calls, phase_sets[1]),
        )
    )
    assert {f["key"]: f["changes"] for f in section["findings"]} == {
        key: ["genotype_changed"]
        for pos, key in [(11, "1:11:C:A"), (14, "1:14:T:C")]
        if pos in expected
    }


def test_1923_removed_phase_partner_is_not_a_genotype_change(
    runs: dict[str, Path], tmp_path: Path
) -> None:
    def phased(sections: dict[str, Any]) -> None:
        for pos, gt in ((11, "0|1"), (14, "1|0")):
            _variant_finding(sections, pos)["variant"].update(
                genotype=gt, phase_set="7"
            )

    def remove(sections: dict[str, Any]) -> None:
        sections["clinvar"]["findings"].remove(_variant_finding(sections, 14))

    before = _edited(runs["november"], tmp_path / "before.json", phased)
    after = _edited(before, tmp_path / "after.json", remove)
    section = _clinvar_section(_delta(before, after))
    assert {f["key"]: f["changes"] for f in section["findings"]} == {
        "1:14:T:C": ["removed"]
    }


@pytest.mark.parametrize(
    ("after_calls", "changed"),
    [
        pytest.param(
            ("0|0|1|1", "0|1|0|1", "1|0|0|1"), True, id="different-haplotypes"
        ),
        pytest.param(
            ("1|1|0|0", "1|0|1|0", "0|1|1|0"), False, id="relabelled-haplotypes"
        ),
    ],
)
def test_1923_polyploid_phase_delta_detects_whole_block_changes(
    runs: dict[str, Path],
    tmp_path: Path,
    after_calls: tuple[str, str, str],
    changed: bool,
) -> None:
    def report(name: str, calls: tuple[str, str, str]) -> Path:
        def edit(sections: dict[str, Any]) -> None:
            for pos, gt in zip((11, 14, 15), calls, strict=True):
                _variant_finding(sections, pos)["variant"].update(
                    genotype=gt, phase_set="7"
                )

        return _edited(runs["november"], tmp_path / f"{name}.json", edit)

    section = _clinvar_section(
        _delta(
            report("before", ("0|0|1|1", "0|1|0|1", "0|1|1|0")),
            report("after", after_calls),
        )
    )
    expected = {
        key: ["genotype_changed"]
        for key in ("1:11:C:A", "1:14:T:C", "1:15:A:G")
        if changed
    }
    assert {f["key"]: f["changes"] for f in section["findings"]} == expected


def test_1923_empty_shared_section_reports_source_failure(
    runs: dict[str, Path], tmp_path: Path
) -> None:
    def report(status: str) -> Path:
        def edit(sections: dict[str, Any]) -> None:
            section = sections["clinvar"]
            section["findings"] = []
            section["genes"] = []
            section["sources"][0]["status"] = status
            section["sources"].append(
                dict(section["sources"][0], command="health cyp2d6", status="ok")
            )

        return _edited(runs["november"], tmp_path / f"{status}.json", edit)

    delta = _delta(report("ok"), report("failed"))
    assert {
        "area": "status",
        "key": "clinvar annotate clinvar",
        "before": "ok",
        "after": "failed",
    } in delta["changes"]
    section = _clinvar_section(delta)
    assert section["not_compared"] == ["annotate clinvar"]
    assert section["findings"] == []
