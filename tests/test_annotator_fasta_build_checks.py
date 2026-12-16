"""Regressions for issue #2754: annotator build checks and indel safety without FASTA."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.fast_htslib_queries import install_fast_htslib_queries
from tests.htslib_helpers import needs_tools, reference_for_vcf, write_fasta
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vcf_annotation_helpers import (
    AM_HEADER,
    HG19_CHR1,
    HG38_CHR1,
    REVEL_HEADER,
    _query,
    _sample,
    _tsv,
    _vcf,
)
from wgsextract_cli import api
from wgsextract_cli.commands.vcf.matching import normalized_inputs
from wgsextract_cli.core.utils import UsageError, WGSExtractError

pytestmark = [
    needs_tools("bcftools", "bgzip", "tabix"),
    pytest.mark.usefixtures("reuse_tool_versions"),
]

_CADD_HEADER = "## CADD GRCh38-v1.7\n#Chrom\tPos\tRef\tAlt\tRawScore\tPHRED"
_PHARMGKB_HEADER = (
    "##changes=WGS Extract placed each clinical annotation's rsID on its GRCh38 SNV\n"
    "#CHROM\tPOS\tREF\tALT\tPHARMGKB"
)
_GNOMAD_V4_HEADER = (
    "## gnomAD v4.1 joint exomes+genomes, PASS alleles; table schema 4\n"
    "#CHROM\tPOS\tREF\tALT\tAF\tAF_grpmax_joint\tnhomalt_joint\tfafmax_faf95_max_joint"
)


@pytest.fixture(autouse=True)
def _fast_htslib(monkeypatch: pytest.MonkeyPatch) -> None:
    install_fast_htslib_queries(monkeypatch)


def _grch37_snv_sample(tmp_path: Path) -> str:
    return _sample(tmp_path, ["100 snv C T . PASS . GT 0/1"], length=HG19_CHR1)


def _grch38_snv_sample(tmp_path: Path) -> str:
    return _sample(tmp_path, ["100 snv C T . PASS . GT 0/1"], length=HG38_CHR1)


@pytest.mark.parametrize(
    "annotator",
    [
        "gnomad_vcf",
        "gnomad_tsv",
        "cadd",
        "revel_tsv",
        "revel_vcf",
        "spliceai",
        "alphamissense_tsv",
        "pharmgkb_tsv",
        "phylop_tsv",
    ],
)
def test_2754_build_mismatch_without_ref_is_refused_for_all_annotators(
    tmp_path: Path, annotator: str
) -> None:
    """A GRCh37 query VCF annotated against a GRCh38 resource without --ref
    must fail cleanly with a usage error instead of silently annotating."""
    query = Path(_grch37_snv_sample(tmp_path))
    outdir = tmp_path / "out"

    if annotator == "gnomad_vcf":
        resource = Path(
            _vcf(
                tmp_path / "gnomad.vcf.gz",
                ["100 . C T . . AF=0.05 GT 0/1"],
                contig="1",
                length=HG38_CHR1,
                info=("AF",),
            )
        )
        result = api.annotate.gnomad(
            api.AnnotateGnomadParams(
                vcf_input=query, gnomad_file=resource, outdir=outdir
            ),
            check=False,
        )
    elif annotator == "gnomad_tsv":
        resource = Path(
            _tsv(
                tmp_path / "renamed_af.tsv.gz",
                _GNOMAD_V4_HEADER,
                ["chr1 100 C T 0.05 0.1 1 0.04"],
            )
        )
        result = api.annotate.gnomad(
            api.AnnotateGnomadParams(
                vcf_input=query, gnomad_file=resource, outdir=outdir
            ),
            check=False,
        )
    elif annotator == "cadd":
        resource = Path(
            _tsv(
                tmp_path / "scores.tsv.gz",
                _CADD_HEADER,
                ["1 100 C T 2.5 24.1"],
            )
        )
        result = api.annotate.cadd(
            api.AnnotateCaddParams(vcf_input=query, cadd_file=resource, outdir=outdir),
            check=False,
        )
    elif annotator == "revel_tsv":
        resource = Path(
            _tsv(
                tmp_path / "revel_hg38.tsv.gz",
                REVEL_HEADER,
                ["1 100 100 C T 0.812"],
            )
        )
        result = api.annotate.revel(
            api.AnnotateRevelParams(
                vcf_input=query, revel_file=resource, outdir=outdir
            ),
            check=False,
        )
    elif annotator == "revel_vcf":
        resource = Path(
            _vcf(
                tmp_path / "revel.vcf.gz",
                ["100 . C T . . REVEL=0.812 GT 0/1"],
                contig="1",
                length=HG38_CHR1,
                info=("REVEL",),
            )
        )
        result = api.annotate.revel(
            api.AnnotateRevelParams(
                vcf_input=query, revel_file=resource, outdir=outdir
            ),
            check=False,
        )
    elif annotator == "spliceai":
        resource = Path(
            _vcf(
                tmp_path / "spliceai.vcf.gz",
                ["100 . C T . . SpliceAI=T|G1|0.9|0|0|0|1|2|3|4 GT 0/1"],
                contig="1",
                length=HG38_CHR1,
                info=("SpliceAI",),
            )
        )
        result = api.annotate.spliceai(
            api.AnnotateSpliceaiParams(
                vcf_input=query, spliceai_file=resource, outdir=outdir
            ),
            check=False,
        )
    elif annotator == "alphamissense_tsv":
        # No build token in filename; genome column inside TSV identifies hg38.
        resource = Path(
            _tsv(
                tmp_path / "am.tsv.gz",
                AM_HEADER,
                ["chr1 100 C T hg38 P1 ENST1 A1V 0.95 likely_pathogenic"],
            )
        )
        result = api.annotate.alphamissense(
            api.AnnotateAlphamissenseParams(
                vcf_input=query, am_file=resource, outdir=outdir
            ),
            check=False,
        )
    elif annotator == "pharmgkb_tsv":
        resource = Path(
            _tsv(
                tmp_path / "pgx.tsv.gz",
                _PHARMGKB_HEADER,
                ["chr1 100 C T rs1|CYP2C19|1A|Metabolism/PK|drug"],
            )
        )
        result = api.annotate.pharmgkb(
            api.AnnotatePharmgkbParams(
                vcf_input=query, pharmgkb_file=resource, outdir=outdir
            ),
            check=False,
        )
    else:
        assert annotator == "phylop_tsv"
        resource = Path(
            _tsv(
                tmp_path / "phylop_hg38.tsv.gz",
                "#Chr\tStart\tEnd\tScore",
                ["1 100 100 3.25"],
            )
        )
        result = api.annotate.phylop(
            api.AnnotatePhylopParams(
                vcf_input=query, phylop_file=resource, outdir=outdir
            ),
            check=False,
        )

    assert result.status == "failed"
    assert result.error is not None
    assert result.error.kind == "usage"
    assert "mismatch" in result.error.message.lower()


def test_2754_phylop_coordinate_bounds_mismatch_without_metadata_is_refused(
    tmp_path: Path,
) -> None:
    """A coordinate-only PhyloP table with no build header or filename token
    must still fail when a coordinate exceeds the GRCh38 contig length."""
    query = Path(_grch38_snv_sample(tmp_path))
    table = Path(
        _tsv(
            tmp_path / "scores.tsv.gz",
            "#Chr\tStart\tEnd\tScore",
            ["1 100 100 3.25", "1 249100000 249100000 1.5"],
        )
    )
    result = api.annotate.phylop(
        api.AnnotatePhylopParams(
            vcf_input=query, phylop_file=table, outdir=tmp_path / "out"
        ),
        check=False,
    )
    assert result.status == "failed"
    assert result.error is not None
    assert result.error.kind == "usage"
    assert "249,100,000" in result.error.message


def test_2754_normalized_inputs_checks_non_ref_alt_table_build_with_ref(
    tmp_path: Path,
) -> None:
    """matching.normalized_inputs must not return early without a build check
    for non-REF/ALT tables (e.g. a user PhyloP TSV annotated with --ref)."""
    query = _grch38_snv_sample(tmp_path)
    ref = reference_for_vcf(tmp_path / "hg38.fa.gz", query)
    table = _tsv(
        tmp_path / "phylop_hg19.tsv.gz",
        "#Chr\tStart\tEnd\tScore",
        ["1 100 100 3.25"],
    )
    work = tmp_path / "work"
    work.mkdir()
    with pytest.raises((UsageError, WGSExtractError), match="mismatch"):
        normalized_inputs(
            query,
            table,
            str(ref),
            str(work),
            clinical=False,
            columns="CHROM,POS,-,INFO/PHYLOP",
            resource_source=table,
        )


def test_2754_indels_not_silently_matched_without_ref_while_snvs_match(
    tmp_path: Path,
) -> None:
    """Without --ref, allele annotators must match confirmed-build SNVs only,
    leave indels unmatched, and explicitly warn with --ref guidance."""
    query = Path(
        _sample(
            tmp_path,
            [
                "100 snv C T . PASS . GT 0/1",
                "200 del CA C . PASS . GT 0/1",
                "300 mixed G A,GA . PASS . GT 1/2",
            ],
            length=HG38_CHR1,
        )
    )
    gnomad = Path(
        _vcf(
            tmp_path / "gnomad_hg38.vcf.gz",
            [
                "100 . C T . . AF=0.05 GT 0/1",
                "200 . CA C . . AF=0.02 GT 0/1",
                "300 . G A . . AF=0.10 GT 0/1",
                "300 . G GA . . AF=0.03 GT 0/1",
            ],
            contig="1",
            length=HG38_CHR1,
            info=("AF",),
        )
    )
    outdir = tmp_path / "out"
    result = api.annotate.gnomad(
        api.AnnotateGnomadParams(vcf_input=query, gnomad_file=gnomad, outdir=outdir),
        check=False,
    )
    assert result.status == "ok", result.error
    assert _query(outdir / "gnomad_annotated.vcf.gz", "%ID:%ALT:%GNOMAD_AF\n") == [
        "snv:T:0.05",
        "del:C:.",
        "mixed:A:0.1",
        "mixed:GA:.",
    ]
    assert result.metrics.get("unmatched_indels_no_reference") == 2
    indel_warnings = [
        w
        for w in result.warnings
        if w.code == "annotation_indels_unmatched_no_reference"
    ]
    assert len(indel_warnings) == 1
    assert "--ref" in indel_warnings[0].message
    assert indel_warnings[0].details.get("count") == 2


@needs_tools("samtools")
def test_2754_indels_left_align_and_match_when_ref_is_provided(
    tmp_path: Path,
) -> None:
    """With --ref FASTA, shifted indels are left-aligned and matched cleanly
    without emitting the no-reference indel warning."""
    ref = write_fasta(tmp_path / "hg38.fa", {"chr1": "C" + "A" * 40})
    query = Path(
        _vcf(
            tmp_path / "query.vcf.gz",
            [
                "6 del AA A . PASS . GT 0/1",
                "20 snv A G . PASS . GT 0/1",
            ],
            contig="chr1",
            length=41,
        )
    )
    gnomad = Path(
        _vcf(
            tmp_path / "gnomad.vcf.gz",
            [
                "10 . AA A . . AF=0.02 GT 0/1",
                "20 . A G . . AF=0.05 GT 0/1",
            ],
            contig="chr1",
            length=41,
            info=("AF",),
        )
    )
    outdir = tmp_path / "out"
    result = api.annotate.gnomad(
        api.AnnotateGnomadParams(
            vcf_input=query, gnomad_file=gnomad, ref=ref, outdir=outdir
        ),
        check=False,
    )
    assert result.status == "ok", result.error
    assert _query(outdir / "gnomad_annotated.vcf.gz", "%ID:%POS:%GNOMAD_AF\n") == [
        "del:1:0.02",
        "snv:20:0.05",
    ]
    assert "unmatched_indels_no_reference" not in result.metrics
    assert not any(
        w.code == "annotation_indels_unmatched_no_reference" for w in result.warnings
    )


def test_2754_phylop_table_with_ref_refuses_build_mismatch(tmp_path: Path) -> None:
    """End-to-end annotate phylop with --ref and a user TSV for another build
    must refuse the mismatch instead of bypassing build validation."""
    query = Path(_grch38_snv_sample(tmp_path))
    ref = reference_for_vcf(tmp_path / "hg38.fa.gz", str(query))
    table = Path(
        _tsv(
            tmp_path / "phylop_hg19.tsv.gz",
            "#Chr\tStart\tEnd\tScore",
            ["1 100 100 3.25"],
        )
    )
    result = api.annotate.phylop(
        api.AnnotatePhylopParams(
            vcf_input=query, phylop_file=table, ref=ref, outdir=tmp_path / "out"
        ),
        check=False,
    )
    assert result.status == "failed"
    assert result.error is not None
    assert result.error.kind == "usage"
    assert "mismatch" in result.error.message.lower()


def test_2754_cadd_indel_file_without_ref_skips_indels_and_warns(
    tmp_path: Path,
) -> None:
    """CADD with an indel table but no --ref must still match confirmed-build
    SNVs, skip unnormalized indels, and advise passing --ref."""
    query = Path(
        _sample(
            tmp_path,
            [
                "100 snv C T . PASS . GT 0/1",
                "400 del CA C . PASS . GT 1/1",
            ],
            length=HG38_CHR1,
        )
    )
    snvs = Path(
        _tsv(tmp_path / "cadd_hg38.tsv.gz", _CADD_HEADER, ["1 100 C T 2.5 24.1"])
    )
    indels = Path(
        _tsv(tmp_path / "cadd_indel_hg38.tsv.gz", _CADD_HEADER, ["1 400 CA C 4.2 31"])
    )
    outdir = tmp_path / "out"
    result = api.annotate.cadd(
        api.AnnotateCaddParams(
            vcf_input=query, cadd_file=snvs, cadd_indel_file=indels, outdir=outdir
        ),
        check=False,
    )
    assert result.status == "ok", result.error
    assert _query(outdir / "cadd_annotated.vcf.gz", "%ID:%CADD_RAW:%CADD_PHRED\n") == [
        "snv:2.5:24.1",
        "del:.:.",
    ]
    assert result.metrics.get("unmatched_indels_no_reference") == 1
    assert any(
        w.code == "annotation_indels_unmatched_no_reference" and "--ref" in w.message
        for w in result.warnings
    )


def test_2754_unverifiable_build_without_ref_emits_warning(tmp_path: Path) -> None:
    """When build cannot be determined on a non-REF/ALT table without --ref,
    annotation proceeds with an explicit annotation_build_unverified warning."""
    query = Path(_grch38_snv_sample(tmp_path))
    table = Path(
        _tsv(
            tmp_path / "phylop.tsv.gz",
            "#Chr\tStart\tEnd\tScore",
            ["1 100 100 3.25"],
        )
    )
    outdir = tmp_path / "out"
    result = api.annotate.phylop(
        api.AnnotatePhylopParams(vcf_input=query, phylop_file=table, outdir=outdir),
        check=False,
    )
    assert result.status == "ok", result.error
    assert _query(outdir / "phylop_annotated.vcf.gz", "%ID:%PHYLOP\n") == ["snv:3.25"]
    build_warnings = [
        w for w in result.warnings if w.code == "annotation_build_unverified"
    ]
    assert len(build_warnings) == 1
    assert "--ref" in build_warnings[0].message
