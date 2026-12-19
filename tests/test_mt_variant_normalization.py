"""rCRS repeat-tract regressions for SAM2/HaploGrep and VCF comparison."""

import subprocess
from pathlib import Path

import pytest

from tests.htslib_helpers import needs_tools
from wgsextract_cli.core.mt_variant_normalization import (
    MtPlaceholderVariantError,
    MtVariant,
    normalize_notation,
    normalize_variant,
)
from wgsextract_cli.core.ref_library.mitochondrial import pinned_sequences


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
