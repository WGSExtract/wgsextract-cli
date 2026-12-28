"""The dbSNP 157 common subset builder: merges, filtering and the CHM13 lift."""

from collections import Counter
from pathlib import Path

import numpy as np
import pytest

from scripts import build_dbsnp_common as build


def ids(*values: int) -> np.ndarray:
    return np.array(values, dtype=np.int64)


def test_merges_resolve_to_the_current_rsid() -> None:
    source, target = build.read_merges(
        [
            b'{"refsnp_id":"5","merged_snapshot_data":{"merged_into":["9"]}}',
            b'{"refsnp_id":"3","merged_snapshot_data":{"merged_into":["5"]}}',
            b'{"refsnp_id":"7","merged_snapshot_data":{"merged_into":["1","2"]}}',
            b'{"refsnp_id":"20","merged_snapshot_data":{"merged_into":["21"]}}',
            b'{"refsnp_id":"21","merged_snapshot_data":{"merged_into":["20"]}}',
        ]
    )
    found = build.resolve(ids(3, 4, 5, 7, 20), source, target).tolist()
    assert found == [9, 4, 9, build.AMBIGUOUS, build.AMBIGUOUS]


def test_filter_keeps_common_and_build_151_records(tmp_path: Path) -> None:
    build.write_bitmap(ids(9, 17), tmp_path / "keep")
    keep = (tmp_path / "keep").read_bytes()
    rows = [
        b"NC_1\t10\trs8\tA\tG\t.\t.\tRS=8;VC=SNV;FREQ=X:1,0\n",
        b"NC_1\t11\trs9\tA\tG\t.\t.\tRS=9;GENEINFO=G:1;VC=SNV;GNO\n",
        b"NC_1\t12\trs17\tA\tG\t.\t.\tRS=17;VC=SNV;COMMON\n",
        b"NC_1\t13\trs9999\tA\tAT\t.\t.\tRS=9999;VC=INS;COMMON;CLNSIG=.\n",
    ]
    stats: Counter[str] = Counter()
    found = list(build.filter_lines(rows, b"1", keep, {9: [3, 5]}, stats))
    assert found == [
        b"1\t11\trs9\tA\tG\t.\t.\tGENEINFO=G:1;VC=SNV;B151;OLDRS=rs3,rs5\n",
        b"1\t12\trs17\tA\tG\t.\t.\tVC=SNV;COMMON;B151\n",
        b"1\t13\trs9999\tA\tAT\t.\t.\tVC=INS;COMMON\n",
    ]
    assert stats == {"read": 4, "common": 2, "only_151": 1, "common_and_151": 1}


def test_filter_recognizes_common_as_an_exact_info_token() -> None:
    rows = [
        b"NC_1\t10\trs9999\tA\tG\t.\t.\tCOMMON;RS=9999;VC=SNV\n",
        b"NC_1\t11\trs9998\tA\tG\t.\t.\tRS=9998;COMMON_ALT;VC=SNV\n",
    ]
    stats: Counter[str] = Counter()
    assert list(build.filter_lines(rows, b"1", b"", {}, stats)) == [
        b"1\t10\trs9999\tA\tG\t.\t.\tCOMMON;VC=SNV\n",
    ]
    assert stats["common"] == 1


def test_accessions_match_exactly_one_contig() -> None:
    contigs = ["NC_000001.11", "NC_000023.11", "NC_012920.1", "NT_187361.1"]
    assert build.nc_accession("X", contigs) == "NC_000023.11"
    assert build.nc_accession("MT", contigs) == "NC_012920.1"
    with pytest.raises(SystemExit):
        build.nc_accession("2", contigs)


# GRCh38 0-10 maps forward to CHM13 5-15; 20-30 maps to the reverse strand of
# 20-30; 40-50 is covered twice.
CHAIN = """\
chain 1 chr1 60 + 0 10 chr1 40 + 5 15 1
10

chain 1 chr1 60 + 20 30 chr1 40 - 10 20 2
10

chain 1 chr1 60 + 40 50 chr1 40 + 0 10 3
10

chain 1 chr1 60 + 40 50 chr1 40 + 30 40 4
10
"""
TARGET = b"NNNNNACGTACGTACNNNNGTTACGCATGNNNNNNNNNN"[:40].ljust(40, b"N")


@pytest.fixture
def lifter() -> build.Lifter:
    blocks = build.read_chain(CHAIN.splitlines())["1"]
    return build.Lifter(blocks, {"1": TARGET})


def test_forward_lift_checks_the_reference(lifter: build.Lifter) -> None:
    assert lifter.lift(1, b"A", b"G") == build.Lifted("1", 6, b"A", b"G", False)
    assert lifter.lift(1, b"G", b"A,T") == build.Lifted("1", 6, b"A", b"G,T", True)
    assert lifter.lift(1, b"G", b"T") == "reference_mismatch"
    assert lifter.lift(1, b"AC", b"A") == build.Lifted("1", 6, b"AC", b"A", False)
    assert lifter.lift(1, b"GC", b"AC") == "reference_mismatch"


def test_reverse_lift_complements_and_reanchors(lifter: build.Lifter) -> None:
    # Source base 21 is the complement of CHM13 base 30, and 30 of 21.
    plus = TARGET[20:30]
    minus = build.reverse_complement(plus)
    alt = b"A" if minus[2:3] != b"A" else b"C"
    placed = lifter.lift(23, minus[2:3], alt)
    assert placed == build.Lifted(
        "1", 28, plus[7:8], build.reverse_complement(alt), False
    )
    deletion = lifter.lift(23, minus[2:5], minus[2:3])
    assert isinstance(deletion, build.Lifted)
    # Same result either way: the CHM13 sequence without the two deleted bases.
    left = deletion.pos - 1
    assert TARGET[left : left + 3] == deletion.ref
    edited = TARGET[:left] + deletion.alt + TARGET[left + 3 :]
    source_edited = minus[:3] + minus[5:]
    assert edited[20:28] == build.reverse_complement(source_edited)


def test_reverse_lift_complements_equal_length_substitutions(
    lifter: build.Lifter,
) -> None:
    # Source bases 27 and 28 are the complement of CHM13 bases 24 and 23.
    ref = build.reverse_complement(TARGET[22:24])
    assert ref == b"GT"
    for alt in (b"AC", b"GA"):
        assert lifter.lift(27, ref, alt) == build.Lifted(
            "1", 23, TARGET[22:24], build.reverse_complement(alt), False
        )


def test_reverse_lift_checks_the_replaced_anchor() -> None:
    # CHM13 has CGC where the source REF reads CGT, so only its anchor differs.
    block = build.Block(0, 3, "1", 0, 4, True)
    assert (
        build.Lifter([block], {"1": b"GCGC"}).lift(1, b"ACG", b"A")
        == "reference_mismatch"
    )
    assert build.Lifter([block], {"1": b"GCGT"}).lift(1, b"ACG", b"A") == (
        build.Lifted("1", 1, b"GCG", b"G", False)
    )


def test_lifted_indels_are_left_aligned() -> None:
    # Source GACACAT, whose leftmost form deletes the first AC, lands reversed on
    # CHM13 as ATGTGTC: deleting any GT gives the same sequence.
    target = b"CATGTGTCC"
    block = build.Block(0, 7, "1", 1, 9, True)
    lifter = build.Lifter([block], {"1": target})
    placed = lifter.lift(1, b"GAC", b"G")
    assert placed == build.Lifted("1", 2, b"ATG", b"A", False)
    assert lifter.lift(1, b"GAC", b"G,GACAC") == build.Lifted(
        "1", 2, b"ATG", b"A,ATGTG", False
    )


def test_only_unique_full_placements_lift(lifter: build.Lifter) -> None:
    assert lifter.lift(15, b"A", b"G") == "unmapped"
    assert lifter.lift(10, b"AC", b"A") == "partly_mapped"
    assert lifter.lift(45, b"A", b"G") == "several_blocks"
