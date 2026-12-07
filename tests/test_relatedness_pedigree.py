"""Job-scoped PED generation for relatedness comparisons (#1993)."""

import csv
import sys
from pathlib import Path

import pytest

from tests.htslib_helpers import needs_htslib, needs_tools
from tests.test_somalier_relate import family as family
from wgsextract_cli import api
from wgsextract_cli.core.pedigree import parse_records, pedigree_rows, somalier_pedigree
from wgsextract_cli.core.utils import UsageError


def test_1993_expected_pedigree_uses_unknowns_for_unmapped_inputs(
    tmp_path: Path,
) -> None:
    records = parse_records(["1,2,3,0", "2,0,0,1", "3,0,0,0", "4,0,0,0"], 4)
    rows, pairs = pedigree_rows(records, {1: "child", 2: "father", 4: "unknown"})
    assert pairs == {frozenset(("child", "father"))}
    with somalier_pedigree(rows, tmp_path, private=True) as ped:
        assert ped is not None and ped.parent != tmp_path
        assert ped.read_text(encoding="utf-8").splitlines() == [
            "library\tchild\tfather\t0\t0\t0",
            "library\tfather\t0\t0\t1\t0",
            "library\tunknown\t0\t0\t0\t0",
        ]
    assert not ped.exists()
    with pytest.raises(UsageError, match="cycle"):
        parse_records(["1,2,0,0", "2,1,0,0"], 2)


@needs_htslib
@needs_tools("somalier")
@pytest.mark.skipif(sys.platform == "win32", reason="somalier is Unix-only")
def test_1993_generated_pedigree_does_not_assert_unknown_pairs(
    family: Path, tmp_path: Path
) -> None:
    result = api.ancestry.relate(
        api.AncestryRelateParams(
            inputs=tuple(
                family / f"{name}.bam" for name in ("dad", "mom", "kid", "stranger")
            ),
            sites=family / "sites.vcf.gz",
            ref=family / "ref.fa",
            outdir=tmp_path,
            ancestry=False,
            pedigree_records=("1,0,0,0", "2,0,0,0", "3,1,2,0", "4,0,0,0"),
        )
    )
    [table] = [
        output.path for output in result.outputs if output.role == "relate_pairs"
    ]
    with Path(table).open(encoding="utf-8") as file:
        pairs = {
            frozenset((row["sample_a"], row["sample_b"])): row
            for row in csv.DictReader(file, delimiter="\t")
        }
    assert float(pairs[frozenset(("dad", "kid"))]["expected_relatedness"]) == 0.5
    assert not pairs[frozenset(("kid", "stranger"))]["expected_relatedness"]
    assert not (family / "expected.ped").exists()
