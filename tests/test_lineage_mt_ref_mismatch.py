"""Regressions for #2757 (CLI-10): refuse mtDNA VCFs matching neither rCRS nor CHM13."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from tests import test_lineage_haplogroups as haplogroup_tests
from tests.cli_helpers import run_wgsextract
from tests.haplogrep_helpers import mini_tree as mini_tree
from tests.htslib_helpers import needs_htslib, needs_tools
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from wgsextract_cli.commands.lineage import _mito_check
from wgsextract_cli.core.mt_variant_normalization import (
    MtPlaceholderVariantError,
    MtVariant,
    normalize_notation,
    normalize_variant,
)
from wgsextract_cli.core.ref_library.mitochondrial import (
    CHM13_CHRM,
    CHM13_CHRM_MD5,
    RCRS_MD5,
    pinned_sequences,
    ref_agreement,
)
from wgsextract_cli.core.utils import WGSExtractError

_USE_LINEAGE_FIXTURES = pytest.mark.usefixtures("mini_tree", "reuse_tool_versions")
_RCRS_PREFIX_20 = pinned_sequences()[0][:20]
_RCRS_BASE_21 = pinned_sequences()[0][20]


def _plain_vcf(path: Path, body: str, meta: str = "") -> str:
    text = (
        "##fileformat=VCFv4.2\n"
        + meta
        + '##FORMAT=<ID=GT,Number=1,Type=String,Description="g">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tkit\n" + body
    )
    path.write_text(text, encoding="utf-8", newline="\n")
    return str(path)


@needs_htslib
@_USE_LINEAGE_FIXTURES
@pytest.mark.parametrize(
    ("case", "md5", "records", "expected_tokens"),
    [
        (
            "no-md5-single-mismatch",
            "",
            [(73, "G", "A", "1")],
            ("73", "REF G", "rCRS has A", f"{CHM13_CHRM} has A"),
        ),
        (
            "stale-rcrs-md5-rsrs",
            RCRS_MD5,
            [(73, "G", "A", "1"), (146, "C", "T", "1")],
            ("73", "REF G", "rCRS has A", f"{CHM13_CHRM} has A"),
        ),
        (
            "stale-chm13-md5-all-sites",
            CHM13_CHRM_MD5,
            [(73, "G", ".", "0")],
            ("73", "REF G", "rCRS has A", f"{CHM13_CHRM} has A"),
        ),
        (
            "divergent-expected-bases",
            "",
            [(2706, "C", "T", "1")],
            ("2706", "REF C", "rCRS has A", f"{CHM13_CHRM} has G"),
        ),
        (
            "split-mismatch-across-sites",
            "",
            [(2706, "A", "G", "1"), (7028, "T", "C", "1")],
            ("7028", "REF T", "rCRS has C", "2706", "REF A", f"{CHM13_CHRM} has G"),
        ),
        (
            "lowercase-ref-mismatch",
            RCRS_MD5,
            [(73, "g", "a", "1")],
            ("73", "REF G", "rCRS has A"),
        ),
        (
            "multi-base-deletion-mismatch",
            "",
            [(290, "TTTTT", "T", "1")],
            ("290", "REF TTTTT", "rCRS has ", f"{CHM13_CHRM} has "),
        ),
        (
            "long-ref-allele-truncated",
            "",
            [(10, "T" * 25, "T", "1")],
            ("10", f"REF {'T' * 20}... (25 bp)", "rCRS has ", f"{CHM13_CHRM} has "),
        ),
        (
            "long-ref-allele-shared-prefix-diff-at-21",
            "",
            [(1, _RCRS_PREFIX_20 + "R", "G", "1")],
            (
                "position 1 has REF",
                "position 21",
                f"REF R vs rCRS {_RCRS_BASE_21}",
                f"{CHM13_CHRM} has ",
            ),
        ),
        (
            "deletion-extending-past-end",
            "",
            [(16569, "GA", "G", "1")],
            (
                "16569",
                "REF GA",
                "rCRS ends at 16569 bp with",
                f"{CHM13_CHRM} ends at 16569 bp with",
            ),
        ),
        (
            "non-3107-N-ref",
            "",
            [(73, "N", "G", "1")],
            ("73", "REF N", "rCRS has A", f"{CHM13_CHRM} has A"),
        ),
        (
            "iupac-ref-base",
            "",
            [(73, "R", "G", "1")],
            ("73", "REF R", "rCRS has A", f"{CHM13_CHRM} has A"),
        ),
    ],
)
def test_2757_lineage_mt_refuses_vcf_matching_neither_rcrs_nor_chm13(
    tmp_path: Path,
    case: str,
    md5: str,
    records: list[tuple[int, str, str, str]],
    expected_tokens: tuple[str, ...],
) -> None:
    """#2757: a VCF whose mtDNA REF alleles match neither rCRS nor CHM13 must
    be refused naming the disagreeing position(s), never silently classified."""
    del case
    meta = f"##contig=<ID=chrM,length=16569,md5={md5}>\n" if md5 else ""
    contigs = {} if meta else {"chrM": 16_569}
    body = "".join(
        f"chrM\t{pos}\t.\t{ref}\t{alt}\t50\tPASS\t.\tGT\t{gt}\n"
        for pos, ref, alt, gt in records
    )
    # bcftools/htslib accepts plain VCF with IUPAC REF bases; bgzipped indexing
    # is used for standard ACGTN cases.
    if any(set(ref.upper()) - set("ACGTN") for _pos, ref, _alt, _gt in records):
        vcf = _plain_vcf(
            tmp_path / "mismatch.vcf",
            body,
            meta or "##contig=<ID=chrM,length=16569>\n",
        )
    else:
        vcf = haplogroup_tests._vcf(tmp_path / "mismatch.vcf.gz", contigs, body, meta)

    with pytest.raises(WGSExtractError) as exc_info:
        run_wgsextract(
            "lineage",
            "mt",
            "--input",
            vcf,
            "--outdir",
            str(tmp_path / "out"),
            "--haplogrep-path",
            haplogroup_tests._haplogrep(tmp_path, in_process=False),
        )
    message = str(exc_info.value)
    assert "match neither the rCRS nor CHM13v2.0's chrM" in message
    for token in expected_tokens:
        assert token in message, f"Expected {token!r} in error: {message!r}"
    assert not (tmp_path / "calls.jsonl").exists()


@needs_htslib
@_USE_LINEAGE_FIXTURES
def test_2757_lineage_mt_refuses_out_of_bounds_position_without_contig_length(
    tmp_path: Path,
) -> None:
    """#2757: a 16571 bp Yoruba VCF lacking a contig length header still fails
    REF agreement at positions > 16569 instead of falling through."""
    vcf = _plain_vcf(
        tmp_path / "yoruba_no_len.vcf",
        "chrM\t16570\t.\tA\tG\t50\tPASS\t.\tGT\t1\n",
        meta="##contig=<ID=chrM>\n",
    )
    with pytest.raises(WGSExtractError) as exc_info:
        run_wgsextract(
            "lineage",
            "mt",
            "--input",
            vcf,
            "--outdir",
            str(tmp_path / "out"),
            "--haplogrep-path",
            haplogroup_tests._haplogrep(tmp_path, in_process=False),
        )
    message = str(exc_info.value)
    assert "16570" in message and "REF A" in message and "past 16569" in message
    assert not (tmp_path / "calls.jsonl").exists()


@needs_htslib
@_USE_LINEAGE_FIXTURES
def test_2757_lineage_mt_accepts_rcrs_matching_vcf_including_lowercase_deletions_and_3107n(
    tmp_path: Path,
) -> None:
    """Positive test: rCRS VCFs with lowercase bases, multi-base deletions,
    and rCRS's 3107N spacer continue to classify cleanly without warning."""
    rcrs = pinned_sequences()[0]
    del_ref = rcrs[289:294]
    span_3107 = rcrs[3105:3107]
    assert span_3107[1] == "N"
    body = (
        f"chrM\t290\t.\t{del_ref.lower()}\t{del_ref[0]}\t50\tPASS\t.\tGT\t1\n"
        f"chrM\t2706\t.\t{rcrs[2705].lower()}\tG\t50\tPASS\t.\tGT\t1\n"
        f"chrM\t3106\t.\t{span_3107.lower()}\t{span_3107[0]}\t50\tPASS\t.\tGT\t1\n"
        f"chrM\t3107\t.\tn\tC\t50\tPASS\t.\tGT\t1\n"
        f"chrM\t7028\t.\t{rcrs[7027]}\tT\t50\tPASS\t.\tGT\t1\n"
    )
    vcf = haplogroup_tests._vcf(tmp_path / "rcrs.vcf.gz", {"chrM": 16_569}, body)
    result = haplogroup_tests._classify(
        vcf,
        tmp_path / "out",
        haplogrep_path=haplogroup_tests._haplogrep(tmp_path, in_process=False),
    )
    assert result.exit_code == 0
    assert "mt_reference_unconfirmed" not in {w.code for w in result.warnings}
    call = haplogroup_tests._haplogrep_call(tmp_path)
    assert [row[1] for row in call["records"]] == [
        "290",
        "2706",
        "3106",
        "3107",
        "7028",
    ]


@needs_htslib
@_USE_LINEAGE_FIXTURES
def test_2757_lineage_mt_accepts_chm13_all_sites_vcf_by_ref_alleles(
    tmp_path: Path,
) -> None:
    """Positive test: an all-sites CHM13 VCF without header MD5 is identified
    by its REF alleles and mapped onto the rCRS."""
    chm13 = pinned_sequences()[1]
    body = (
        f"chrM\t174\t.\t{chm13[173]}\tG\t50\tPASS\t.\tGT\t1\n"
        f"chrM\t2706\t.\t{chm13[2705].lower()}\t.\t50\tPASS\t.\tGT\t0\n"
        f"chrM\t9631\t.\t{chm13[9630]}\t.\t50\tPASS\t.\tGT\t0\n"
    )
    vcf = haplogroup_tests._vcf(tmp_path / "chm13.vcf.gz", {"chrM": 16_569}, body)
    result = haplogroup_tests._classify(
        vcf,
        tmp_path / "out",
        haplogrep_path=haplogroup_tests._haplogrep(tmp_path, in_process=False),
    )
    assert result.exit_code == 0
    assert "mapped onto the rCRS" in result.details["mt_reference"]
    assert not result.warnings
    call = haplogroup_tests._haplogrep_call(tmp_path)
    assert [row[1:4] for row in call["records"]] == [
        ["750", "A", "G"],
        ["10208", "T", "C"],
    ]


@needs_htslib
@_USE_LINEAGE_FIXTURES
@pytest.mark.parametrize("md5", ["", RCRS_MD5])
def test_2757_lineage_mt_accepts_shared_ref_sites_vcf(tmp_path: Path, md5: str) -> None:
    """Positive test: VCFs with variants only where rCRS and CHM13 share REF
    bases match both references and keep existing confirmation behavior."""
    rcrs, chm13 = pinned_sequences()
    shared_sites = (73, 263, 750)
    for pos in shared_sites:
        assert rcrs[pos - 1] == chm13[pos - 1]
    meta = f"##contig=<ID=chrM,length=16569,md5={md5}>\n" if md5 else ""
    body = "".join(
        f"chrM\t{pos}\t.\t{rcrs[pos - 1]}\tG\t50\tPASS\t.\tGT\t1\n"
        for pos in shared_sites
    )
    vcf = haplogroup_tests._vcf(
        tmp_path / "shared.vcf.gz", {} if md5 else {"chrM": 16_569}, body, meta
    )
    result = haplogroup_tests._classify(
        vcf,
        tmp_path / "out",
        haplogrep_path=haplogroup_tests._haplogrep(tmp_path, in_process=False),
    )
    assert result.exit_code == 0
    warned = "mt_reference_unconfirmed" in {w.code for w in result.warnings}
    assert warned is (md5 != RCRS_MD5)


@needs_htslib
@pytest.mark.parametrize("md5", ["", RCRS_MD5])
def test_2757_mito_check_allows_empty_mtdna_vcf(tmp_path: Path, md5: str) -> None:
    """Edge case: an empty mtDNA VCF (no records) must not trigger a REF
    mismatch error."""
    meta = f"##contig=<ID=chrM,length=16569,md5={md5}>\n" if md5 else ""
    vcf = haplogroup_tests._vcf(
        tmp_path / "empty.vcf.gz", {} if md5 else {"chrM": 16_569}, "", meta
    )
    problem, origin = _mito_check(vcf, "chrM")
    assert problem is None
    assert origin == ("rCRS" if md5 == RCRS_MD5 else None)


def test_2757_ref_mismatches_handles_edge_cases() -> None:
    """Direct unit tests for ref_mismatches and ref_agreement edge cases."""
    from wgsextract_cli.core.ref_library.mitochondrial import (
        RefMismatch,
        ref_mismatches,
    )

    rcrs, chm13 = pinned_sequences()

    assert ref_mismatches([]) == (None, None)
    assert ref_agreement([]) == (True, True)

    # Shared site (matches both)
    assert ref_mismatches([(73, "a")]) == (None, None)
    assert ref_agreement([(73, "a")]) == (True, True)

    # 3107N matches rCRS only; 3107C matches CHM13 only; 3107A matches neither
    assert ref_mismatches([(3107, "n")]) == (None, RefMismatch(3107, "N", "C"))
    assert ref_mismatches([(3107, "c")]) == (RefMismatch(3107, "C", "N"), None)
    assert ref_mismatches([(3107, "A")]) == (
        RefMismatch(3107, "A", "N"),
        RefMismatch(3107, "A", "C"),
    )

    # Deletion spanning past end of 16569 bp chrM
    overrun = rcrs[16568] + "A"
    assert ref_mismatches([(16569, overrun)]) == (
        RefMismatch(16569, overrun, rcrs[16568]),
        RefMismatch(16569, overrun, chm13[16568]),
    )

    # Position completely past 16569 bp
    assert ref_mismatches([(16570, "A")]) == (
        RefMismatch(16570, "A", ""),
        RefMismatch(16570, "A", ""),
    )
    assert ref_agreement([(16570, "A")]) == (False, False)

    # Position before 1 (0 and negative) returns out-of-range mismatches, never skipped
    assert ref_mismatches([(0, "A")]) == (
        RefMismatch(0, "A", ""),
        RefMismatch(0, "A", ""),
    )
    assert ref_agreement([(0, "A")]) == (False, False)
    assert ref_mismatches([(-5, "g")]) == (
        RefMismatch(-5, "G", ""),
        RefMismatch(-5, "G", ""),
    )
    # Position 0 after an earlier CHM13-only mismatch still flags rCRS at position 0
    assert ref_mismatches([(2706, "A"), (0, "T")]) == (
        RefMismatch(0, "T", ""),
        RefMismatch(2706, "A", "G"),
    )

    # Split mismatch: pos 2706 agrees with rCRS only, pos 7028 agrees with CHM13 only
    assert ref_mismatches([(2706, "A"), (7028, "T")]) == (
        RefMismatch(7028, "T", "C"),
        RefMismatch(2706, "A", "G"),
    )

    # Multi-base deletion matching rCRS only
    del_rcrs = rcrs[289:294]
    assert del_rcrs != chm13[289:294]
    assert ref_mismatches([(290, del_rcrs.lower())]) == (
        None,
        RefMismatch(290, del_rcrs, chm13[289:294]),
    )


def test_2757_ref_mismatch_message_formats_bounds_and_long_shared_prefix() -> None:
    """Pure-Python diagnostic tests (no HTS tools required): distinguish
    before-1 vs past-16569 bounds and report the first differing base when a
    long REF allele shares a 20+ base prefix."""
    from wgsextract_cli.commands.lineage import _ref_mismatch_message
    from wgsextract_cli.core.ref_library.mitochondrial import (
        RefMismatch,
        ref_mismatches,
    )

    rcrs, chm13 = pinned_sequences()

    before_rcrs, before_chm13 = ref_mismatches([(0, "A")])
    assert before_rcrs is not None and before_chm13 is not None
    before_msg = _ref_mismatch_message("chrM", before_rcrs, before_chm13)
    assert "position 0 has REF A (before position 1)" in before_msg
    assert "past 16569" not in before_msg

    past_rcrs, past_chm13 = ref_mismatches([(16570, "A")])
    assert past_rcrs is not None and past_chm13 is not None
    past_msg = _ref_mismatch_message("chrM", past_rcrs, past_chm13)
    assert "position 16570 has REF A (past 16569" in past_msg
    assert "before position 1" not in past_msg

    # Split mismatch where rCRS fails at pos 0 and CHM13 already failed at pos 2706
    split_rcrs, split_chm13 = ref_mismatches([(2706, "A"), (0, "T")])
    assert split_rcrs is not None and split_chm13 is not None
    split_msg = _ref_mismatch_message("chrM", split_rcrs, split_chm13)
    assert "position 0 has REF T (before position 1 of rCRS)" in split_msg
    assert f"position 2706 has REF A ({CHM13_CHRM} has G)" in split_msg

    # Long REF (>20 bp) matching rCRS for the first 20 bases and disagreeing at pos 21
    long_obs = rcrs[:20] + "R"
    long_rcrs, long_chm13 = ref_mismatches([(1, long_obs)])
    assert long_rcrs == RefMismatch(1, long_obs, rcrs[:21])
    assert long_chm13 == RefMismatch(1, long_obs, chm13[:21])
    long_msg = _ref_mismatch_message("chrM", long_rcrs, long_chm13)
    assert (
        f"first differs from rCRS at position 21 (REF R vs rCRS {rcrs[20]})" in long_msg
    )
    assert f"rCRS has {rcrs[:20]}... (21 bp)" not in long_msg


# #2167: rCRS repeat-tract and placeholder normalization contracts share this
# mtDNA REF-evidence module rather than adding resource_policy selector fan-out.
@pytest.mark.parametrize("token", ["5747del", "5752del", "A5747d", "5752-"])
def test_paper_5747_5752_deletion(token: str) -> None:
    assert normalize_notation([token]) == (MtVariant(5746, "GA", "G"),)
    assert normalize_variant(5751, "AA", "A") == MtVariant(5746, "GA", "G")


@pytest.mark.parametrize(
    ("tokens", "expected"),
    [
        (["303del"], MtVariant(302, "AC", "A")),
        (["309del"], MtVariant(302, "AC", "A")),
        (["310del"], MtVariant(309, "CT", "C")),
        (["311del"], MtVariant(310, "TC", "T")),
        (["315del"], MtVariant(310, "TC", "T")),
        (["309.1C"], MtVariant(302, "A", "AC")),
        (["315.1C"], MtVariant(310, "T", "TC")),
        (["315.2C", "315.1C"], MtVariant(310, "T", "TCC")),
        (["315.1CC"], MtVariant(310, "T", "TCC")),
        (["16184del"], MtVariant(16183, "AC", "A")),
        (["16188del"], MtVariant(16183, "AC", "A")),
        (["16189del"], MtVariant(16188, "CT", "C")),
        (["16193del"], MtVariant(16189, "TC", "T")),
        (["16188.1C"], MtVariant(16183, "A", "AC")),
        (["16193.1C"], MtVariant(16189, "T", "TC")),
        (["5747-5749del"], MtVariant(5746, "GAAA", "G")),
        (["5750del", "5752del", "5751del"], MtVariant(5746, "GAAA", "G")),
        (["514-515del"], MtVariant(513, "GCA", "G")),
        (["522-523del"], MtVariant(513, "GCA", "G")),
        (["523-524del"], MtVariant(513, "GCA", "G")),
        (["308-309del"], MtVariant(302, "ACC", "A")),
        (["1del"], MtVariant(1, "GA", "A")),
        (["16569.1G"], MtVariant(16568, "T", "TG")),
        (["11778A"], MtVariant(11778, "G", "A")),
        (["G11778A"], MtVariant(11778, "G", "A")),
        (["310C", "310.1C"], MtVariant(310, "T", "CC")),
    ],
)
def test_repeat_tract_notation(tokens: list[str], expected: MtVariant) -> None:
    assert normalize_notation(tokens) == (expected,)
    assert normalize_variant(*expected) == expected


@pytest.mark.parametrize(
    "tokens",
    [
        ["315.2C"],
        ["315.1C", "315.1C"],
        ["5752del", "5752del"],
        ["5752del", "5752G"],
        ["315del", "315.1C"],
        ["11778A", "11778A"],
        ["11778R"],
        ["G11778A!"],
        ["C11778A"],
        ["0del"],
        ["16570del"],
        ["5752-5747del"],
        ["16569-16570del"],
        ["1-16569del"],
    ],
)
def test_invalid_notation_is_not_reference_evidence(tokens: list[str]) -> None:
    with pytest.raises(ValueError):
        normalize_notation(tokens)


@pytest.mark.parametrize(
    "tokens",
    [
        ["303del", "309del"],
        ["312.1C", "315.1C"],
        ["303del", "308-309del"],
        ["310C", "315.1C"],
    ],
)
def test_normalized_notation_overlap_requires_haplotype_alignment(
    tokens: list[str],
) -> None:
    with pytest.raises(ValueError, match="requires haplotype alignment"):
        normalize_notation(tokens)


@pytest.mark.parametrize(
    "variant",
    [
        (0, "G", "A"),
        (16570, "G", "A"),
        (11778, "C", "A"),
        (11778, "G", "G"),
        (11778, "G", "R"),
        (11778, "G", "<DEL>"),
        (11778, "G", ""),
        (3107, "N", "A"),
    ],
)
def test_invalid_vcf_alleles_are_rejected(variant: tuple[int, str, str]) -> None:
    with pytest.raises(ValueError):
        normalize_variant(*variant)


@pytest.mark.parametrize("variant", [(3106, "CN", "C"), (3107, "N", "C")])
def test_placeholder_only_vcf_event_is_not_comparable(
    variant: tuple[int, str, str],
) -> None:
    with pytest.raises(MtPlaceholderVariantError, match="placeholder-only"):
        normalize_variant(*variant)


def test_placeholder_only_notation_event_is_not_comparable() -> None:
    with pytest.raises(MtPlaceholderVariantError, match="placeholder-only"):
        normalize_notation(["3107del"])


def test_deletion_after_placeholder_has_one_right_anchored_event() -> None:
    sequence = pinned_sequences()[0]
    assert sequence[3107:3109] == "TT"
    expected = MtVariant(3108, "TT", "T")
    assert normalize_notation(["3108del"]) == (expected,)
    assert normalize_notation(["3109del"]) == (expected,)
    assert normalize_variant(3107, "NT", "N") == expected
    assert normalize_variant(3106, "CNT", "CN") == expected
    assert normalize_variant(3108, "TT", "T") == expected


def test_deletion_after_placeholder_requires_an_available_right_anchor() -> None:
    sequence = pinned_sequences()[0]
    with pytest.raises(ValueError, match="requires an available right anchor"):
        normalize_variant(3107, sequence[3106:], "N")


def test_event_changing_real_bases_across_placeholder_remains_invalid() -> None:
    with pytest.raises(ValueError) as exc_info:
        normalize_variant(3106, "CN", "A")
    assert not isinstance(exc_info.value, MtPlaceholderVariantError)


@needs_tools("bcftools", "samtools")
def test_normalization_matches_bcftools_on_rcrs(tmp_path: Path) -> None:
    sequence = pinned_sequences()[0]
    fasta = tmp_path / "rcrs.fa"
    fasta.write_text(f">MT\n{sequence}\n", encoding="utf-8")
    subprocess.run(["samtools", "faidx", str(fasta)], check=True)
    # Original right-placed VCF alleles, including a tandem-repeat deletion,
    # multi-base homopolymer deletion, padded SNP and the linear origin.
    variants = [
        (1, "GA", "A"),
        (308, "CC", "C"),
        (309, "CT", "C"),
        (314, "C", "CCC"),
        (521, "ACA", "A"),
        (5750, "AAA", "A"),
        (11777, sequence[11776:11779], sequence[11776] + "A" + sequence[11778]),
        (16187, "CC", "C"),
        (16192, "C", "CC"),
        (16569, "G", "GG"),
    ]
    # Notation-derived alleles must also be stable under bcftools normalization.
    notation_groups = [
        ["303del"],
        ["308-309del"],
        ["315.1C", "315.2C"],
        ["523-524del"],
        ["5747del"],
        ["5752del"],
        ["16193.1C"],
    ]
    variants.extend(
        variant for tokens in notation_groups for variant in normalize_notation(tokens)
    )
    vcf = tmp_path / "calls.vcf"
    vcf.write_text(
        "##fileformat=VCFv4.2\n##contig=<ID=MT,length=16569>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        + "".join(f"MT\t{p}\t.\t{r}\t{a}\t.\tPASS\t.\n" for p, r, a in variants),
        encoding="utf-8",
    )
    result = subprocess.run(
        ["bcftools", "norm", "-f", str(fasta), str(vcf)],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    observed = []
    for line in result.stdout.splitlines():
        if not line.startswith("#"):
            fields = line.split("\t")
            observed.append(MtVariant(int(fields[1]), fields[3], fields[4]))
    expected = [normalize_variant(*variant) for variant in variants]
    assert sorted(observed) == sorted(expected)
    # Equivalent alleles must reconstruct exactly the same complete sequence.
    for original, normalized in zip(variants, expected, strict=True):

        def apply(variant: tuple[int, str, str]) -> str:
            p, ref, alt = variant
            return sequence[: p - 1] + alt + sequence[p - 1 + len(ref) :]

        assert apply(original) == apply(normalized)
