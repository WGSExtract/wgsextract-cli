"""Reference evidence for PGS scoring and ancestry calibration."""

import json
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from tests.htslib_helpers import bgzip_index, needs_htslib
from tests.test_pgs import (
    FIXTURES,
    GOOD_REFERENCE,
    _calibrated,
    _calibrated_world,
    _gvcf_score,
    _params,
    _reference,
)
from wgsextract_cli import api
from wgsextract_cli.core.results import fingerprint


@needs_htslib
@pytest.mark.parametrize(
    ("records", "reason"),
    [
        pytest.param(
            [
                GOOD_REFERENCE,
                "chr1\t20\t.\tCC\tC,T\t.\tPASS\t.\tGT\t1/2",
            ],
            "overlapping_nonreference",
            id="spanning-deletion-anchor",
        ),
        pytest.param(
            [GOOD_REFERENCE.replace("\t1\t", "\t20\t", 1).replace("0/0:", "0:")],
            "no_call",
            id="haploid-reference-anchor",
        ),
        pytest.param(
            [GOOD_REFERENCE.replace("0/0:", "0:")],
            "no_call",
            id="haploid-reference-interior",
        ),
    ],
)
def test_1898_gvcf_scores_only_diploid_nonvariant_sites(
    tmp_path: Path, records: list[str], reason: str
) -> None:
    result = _gvcf_score(
        tmp_path, ["##fileformat=VCFv4.2", "##contig=<ID=chr1,length=100>"], records
    )
    assert result.metrics["variants_matched"] == 0
    assert result.metrics["score_sum"] is None
    assert result.details is not None
    assert result.details["match_counts"][reason] == 1


@needs_htslib
def test_1898_haploid_reference_does_not_end_a_clair3_deletion_shadow(
    tmp_path: Path,
) -> None:
    result = _gvcf_score(
        tmp_path,
        ["##fileformat=VCFv4.2", "##contig=<ID=chr1,length=100>", "##source=Clair3"],
        [
            "chr1\t18\t.\tC\t<*>\t.\tPASS\t.\tGT:GQ:DP\t./.:0:40",
            "chr1\t19\t.\tC\t<*>\t.\tPASS\t.\tGT:GQ:DP\t0:50:20",
            "chr1\t20\t.\tC\t<*>\t.\tPASS\t.\tGT:GQ:DP\t0/0:50:20",
        ],
    )
    assert result.metrics["variants_matched"] == 0
    assert result.details is not None
    assert result.details["match_counts"]["low_quality_reference"] == 1


@needs_htslib
@pytest.mark.parametrize(
    ("build", "contig"),
    [
        ("GRCh37", "ID=chr1,length=248387328"),
        ("GRCh38", "length=248387328,ID=chr1"),
    ],
)
def test_1898_chm13_vcf_is_not_a_supported_scoring_build(
    tmp_path: Path, build: str, contig: str
) -> None:
    vcf = tmp_path / "input.vcf"
    vcf.write_text(
        (FIXTURES / "variants.vcf")
        .read_text(encoding="utf-8")
        .replace("ID=chr1,length=100", contig),
        encoding="utf-8",
    )
    scoring = tmp_path / "score.txt"
    scoring.write_text(
        (FIXTURES / "additive.txt")
        .read_text(encoding="utf-8")
        .replace("GRCh38", build),
        encoding="utf-8",
    )
    with pytest.raises(api.CommandFailed, match="VCF contig lengths disagree"):
        api.score.pgs(
            replace(_params(tmp_path), input=vcf, scoring_file=scoring, build=build)
        )


@needs_htslib
def test_1898_chm13_fasta_cannot_supply_grch38_reference_alleles(
    tmp_path: Path,
) -> None:
    ref = _reference(tmp_path)
    index = ref.with_suffix(".fa.fai")
    # Keep only the scored bases in the fixture, but declare CHM13's dictionary.
    index.write_text(
        index.read_text(encoding="utf-8").replace("\t100\t", "\t248387328\t", 1),
        encoding="utf-8",
    )
    with pytest.raises(
        api.CommandFailed, match="Reference FASTA contig lengths disagree"
    ):
        api.score.pgs(
            replace(_params(tmp_path), input=FIXTURES / "sample.vcf", ref=ref)
        )


@needs_htslib
def test_1630_lowercase_vcf_alleles_keep_pgs_dosages(tmp_path: Path) -> None:
    vcf = tmp_path / "lowercase.vcf"
    text = (FIXTURES / "variants.vcf").read_text(encoding="utf-8")
    vcf.write_text(
        text.replace("\tA\tG\t", "\ta\tg\t").replace("\tC\tT\t", "\tc\tT\t"),
        encoding="utf-8",
    )

    result = api.score.pgs(replace(_params(tmp_path), input=vcf))

    assert result.metrics["score_sum"] == pytest.approx(1.0)
    assert result.details["match_counts"] == {"called": 2, "missing": 3, "no_call": 1}


@needs_htslib
@pytest.mark.parametrize("header_lengths", [True, False])
@pytest.mark.parametrize("direct_gvcf", [True, False])
@pytest.mark.parametrize(
    ("prefix", "marker"),
    [("chr", "symbolic"), ("", "wgseReferenceEvidence"), ("", "GVCFBlock")],
)
def test_863_ancestry_projection_takes_only_callable_reference_from_the_gvcf(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    header_lengths: bool,
    direct_gvcf: bool,
    prefix: str,
    marker: str,
) -> None:
    """Issue #863: missing ancestry sites became hom-ref even where the
    caller's gVCF says no read covered them."""
    world = _calibrated_world(tmp_path / "genome", monkeypatch, whole_genome=True)
    calls = tmp_path / "calls"
    calls.mkdir()
    genotypes = world["world"]["genotypes"]
    half = len(genotypes) // 2
    uncovered = {i for i, g in enumerate(genotypes[:half]) if g == 0}
    uncovered = set(sorted(uncovered)[-4:])
    # #1898: a haploid reference call must not contribute to the diploid
    # ancestry projection used for PGS percentile calibration either.
    haploid = next(
        i for i, g in enumerate(genotypes[:half]) if g == 0 and i not in uncovered
    )
    # Reference evidence covers chr1-chr11; chr12-chr22's absent sites have
    # no reads, not a hom-ref genotype.
    lines = [
        "##fileformat=VCFv4.2",
        *(
            f"##contig=<ID={prefix}{c}{',length=40000' if header_lengths else ''}>"
            for c in range(1, 23)
        ),
        *(
            [
                '##INFO=<ID=END,Number=1,Type=Integer,Description="End">',
                '##ALT=<ID=*,Description="Any other allele">',
            ]
            if marker == "symbolic"
            else [f"##{marker}=<ID=reference>"]
        ),
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">',
        '##FORMAT=<ID=DP,Number=1,Type=Integer,Description="Depth">',
        '##FORMAT=<ID=MIN_DP,Number=1,Type=Integer,Description="Minimum depth">',
        '##FORMAT=<ID=GQ,Number=1,Type=Integer,Description="Quality">',
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS",
    ]
    for i, ((c, pos, ref, alt), g) in enumerate(
        zip(world["world"]["sites"], genotypes, strict=True)
    ):
        if g:
            gt = ("0/1", "1/1")[g - 1]
            lines.append(f"{prefix}{c}\t{pos}\t.\t{ref}\t{alt}\t50\tPASS\t.\tGT:DP:GQ\t{gt}:30:50")  # fmt: skip
        elif i in uncovered:
            lines.append(f"{prefix}{c}\t{pos}\t.\t{ref}\t{alt}\t.\tPASS\t.\tGT:DP:GQ\t0/0:0:0")  # fmt: skip
        elif i < half:
            alt, info = ("<*>", f"END={pos}") if marker == "symbolic" else (".", ".")
            gt = "0" if i == haploid else "0/0"
            lines.append(f"{prefix}{c}\t{pos}\t.\t{ref}\t{alt}\t.\tPASS\t{info}\tGT:DP:MIN_DP:GQ\t{gt}:30:30:50")  # fmt: skip
    plain = calls / "v.g.vcf"
    plain.write_text("\n".join(lines) + "\n", encoding="utf-8")
    subprocess.run(["bgzip", "-f", str(plain)], check=True)
    subprocess.run(["tabix", "-p", "vcf", str(calls / "v.g.vcf.gz")], check=True)
    variants = calls / "v.vcf"
    variants.write_text(
        "\n".join(
            line
            for line in lines
            if (
                line.startswith("#")
                and not line.startswith(
                    (
                        "##wgseReferenceEvidence",
                        "##GVCFBlock",
                        "##INFO=<ID=END",
                        "##ALT=",
                    )
                )
            )
            or (
                not line.startswith("#")
                and not line.split("\t")[9].startswith(("0/0:", "0:"))
            )
        )
        + "\n",
        encoding="utf-8",
    )
    world["vcf"] = Path(bgzip_index(variants))
    if direct_gvcf:
        world["vcf"] = calls / "v.g.vcf.gz"
    (calls / "v.manifest.json").write_text(
        json.dumps(
            {
                "status": "ok",
                "outputs": [
                    {
                        "path": str(path),
                        "role": role,
                        "fingerprint": fingerprint(path),
                    }
                    for path, role in (
                        (world["vcf"], "variants"),
                        (calls / "v.g.vcf.gz", "reference_evidence"),
                    )
                ],
            }
        ),
        encoding="utf-8",
    )

    result = _calibrated(world, tmp_path / "out")
    assert result.exit_code == 0, result.error
    calibration = result.details["ancestry_calibration"]
    second = genotypes[half:]
    assert calibration["pca_sites_fraction"] == pytest.approx(
        (half - len(uncovered) - 1 + int((second > 0).sum())) / len(genotypes)
    )
    assert calibration["pca_missing_site_states"] == {
        "callable_reference": int((genotypes[:half] == 0).sum()) - len(uncovered) - 1,
        "no_call": 1,
        "uncovered": int((second == 0).sum()) + len(uncovered),
    }
    assert result.details["percentile_status"] == "ancestry_projection_incomplete"
