"""Regressions for issue #2754: annotator build checks and indel safety without FASTA."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.fast_htslib_queries import install_fast_htslib_queries
from tests.htslib_helpers import needs_tools, write_fasta
from tests.reference_fixture_helpers import reference_for_vcf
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
from tests.vcf_pipeline_helpers import fast_bgzip_index_text
from wgsextract_cli import api
from wgsextract_cli.commands.annotate.matching import normalized_inputs
from wgsextract_cli.core.utils import UsageError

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
    with pytest.raises(UsageError, match="mismatch"):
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


def test_2754_chrm_16569_vs_16571_without_ref_is_refused(tmp_path: Path) -> None:
    """Without a FASTA, matching.py does not strip incompatible Yoruba/rCRS chrM
    records; 16,571 vs 16,569 chrM lengths must be refused with UsageError."""
    query = Path(
        fast_bgzip_index_text(
            tmp_path / "hg19_yoruba.vcf.gz",
            "##fileformat=VCFv4.2\n"
            f"##contig=<ID=chr1,length={HG19_CHR1}>\n"
            "##contig=<ID=chrM,length=16571>\n"
            '##FORMAT=<ID=GT,Number=1,Type=String,Description="g">\n'
            "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS\n"
            "chr1\t100\tauto\tC\tT\t.\tPASS\t.\tGT\t0/1\n"
            "chrM\t100\tmito\tA\tG\t.\tPASS\t.\tGT\t1/1\n",
        )
    )
    resource = Path(
        fast_bgzip_index_text(
            tmp_path / "gnomad_rcrs.vcf.gz",
            "##fileformat=VCFv4.2\n"
            f"##contig=<ID=1,length={HG19_CHR1}>\n"
            "##contig=<ID=MT,length=16569>\n"
            '##INFO=<ID=AF,Number=A,Type=Float,Description="f">\n'
            "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
            "1\t100\t.\tC\tT\t.\t.\tAF=0.05\n"
            "MT\t100\t.\tA\tG\t.\t.\tAF=0.12\n",
        )
    )
    result = api.annotate.gnomad(
        api.AnnotateGnomadParams(
            vcf_input=query, gnomad_file=resource, outdir=tmp_path / "out"
        ),
        check=False,
    )
    assert result.status == "failed"
    assert result.error is not None
    assert result.error.kind == "usage"
    assert "16,569" in result.error.message and "16,571" in result.error.message


@needs_tools("samtools")
def test_2754_phylop_coordinate_table_with_ref_does_not_shift_indel_position(
    tmp_path: Path,
) -> None:
    """Coordinate-only PhyloP tables use --ref for build checks only and must
    not left-align/move a repeat deletion before position lookup."""
    ref = write_fasta(tmp_path / "ref.fa", {"chr1": "C" + "A" * 40})
    query = Path(
        _vcf(
            tmp_path / "query.vcf.gz",
            ["6 del AA A . PASS . GT 0/1"],
            contig="chr1",
            length=41,
        )
    )
    table = Path(
        _tsv(
            tmp_path / "phylop.tsv.gz",
            "#Chr\tStart\tEnd\tScore",
            ["1 1 1 9.0", "1 6 6 1.5"],
        )
    )
    outdir = tmp_path / "out"
    result = api.annotate.phylop(
        api.AnnotatePhylopParams(
            vcf_input=query, phylop_file=table, ref=ref, outdir=outdir
        ),
        check=False,
    )
    assert result.status == "ok", result.error
    assert _query(outdir / "phylop_annotated.vcf.gz", "%ID:%POS:%PHYLOP\n") == [
        "del:6:1.5"
    ]


def test_2754_bigwig_refuses_conflicting_vcf_assembly_without_contig_lengths(
    tmp_path: Path,
) -> None:
    """bigWig annotation must reject a VCF declaring ##assembly=GRCh37 against
    a GRCh38 bigWig even when the VCF omits ##contig lengths."""
    pybigwig = pytest.importorskip("pyBigWig")
    track = tmp_path / "gerp.bw"
    with pybigwig.open(str(track), "w") as bw:
        bw.addHeader([("chr1", HG38_CHR1)])
        bw.addEntries("chr1", 99, values=[2.5], span=1, step=1)
    query = Path(
        fast_bgzip_index_text(
            tmp_path / "grch37_no_len.vcf.gz",
            "##fileformat=VCFv4.2\n"
            "##assembly=GRCh37\n"
            "##contig=<ID=chr1>\n"
            '##FORMAT=<ID=GT,Number=1,Type=String,Description="g">\n'
            "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS\n"
            "chr1\t100\tsnv\tC\tT\t.\tPASS\t.\tGT\t0/1\n",
        )
    )
    result = api.annotate.gerp(
        api.AnnotateGerpParams(
            vcf_input=query, gerp_file=track, outdir=tmp_path / "out"
        ),
        check=False,
    )
    assert result.status == "failed"
    assert result.error is not None
    assert result.error.kind == "usage"
    assert "mismatch" in result.error.message.lower()


def test_2754_bigwig_warns_when_query_and_track_have_unverified_build(
    tmp_path: Path,
) -> None:
    """bigWig annotation emits annotation_build_unverified when neither contig
    lengths nor assembly headers identify a human build."""
    pybigwig = pytest.importorskip("pyBigWig")
    track = tmp_path / "scores.bw"
    with pybigwig.open(str(track), "w") as bw:
        bw.addHeader([("chr1", 1000)])
        bw.addEntries("chr1", 99, values=[2.5], span=1, step=1)
    query = Path(
        fast_bgzip_index_text(
            tmp_path / "no_build.vcf.gz",
            "##fileformat=VCFv4.2\n"
            "##contig=<ID=chr1>\n"
            '##FORMAT=<ID=GT,Number=1,Type=String,Description="g">\n'
            "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS\n"
            "chr1\t100\tsnv\tC\tT\t.\tPASS\t.\tGT\t0/1\n",
        )
    )
    outdir = tmp_path / "out"
    result = api.annotate.gerp(
        api.AnnotateGerpParams(vcf_input=query, gerp_file=track, outdir=outdir),
        check=False,
    )
    assert result.status == "ok", result.error
    assert _query(outdir / "gerp_annotated.vcf.gz", "%ID:%GERP\n") == ["snv:2.5"]
    bigwig_warnings = [
        w for w in result.warnings if w.code == "annotation_build_unverified"
    ]
    assert len(bigwig_warnings) == 1
    assert "bigwig" in bigwig_warnings[0].message.lower()
    assert "--ref" not in bigwig_warnings[0].message


def test_2754_conflicting_declared_assembly_and_contig_length_is_refused(
    tmp_path: Path,
) -> None:
    """A VCF declaring ##assembly=GRCh37 while carrying GRCh38 chr1 length must
    be refused instead of silently discarding the declared assembly."""
    query = Path(
        fast_bgzip_index_text(
            tmp_path / "contradictory.vcf.gz",
            "##fileformat=VCFv4.2\n"
            "##assembly=GRCh37\n"
            f"##contig=<ID=chr1,length={HG38_CHR1}>\n"
            '##FORMAT=<ID=GT,Number=1,Type=String,Description="g">\n'
            "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS\n"
            "chr1\t100\tsnv\tC\tT\t.\tPASS\t.\tGT\t0/1\n",
        )
    )
    gnomad = Path(
        _vcf(
            tmp_path / "gnomad_hg38.vcf.gz",
            ["100 . C T . . AF=0.05 GT 0/1"],
            contig="1",
            length=HG38_CHR1,
            info=("AF",),
        )
    )
    result = api.annotate.gnomad(
        api.AnnotateGnomadParams(
            vcf_input=query, gnomad_file=gnomad, outdir=tmp_path / "out"
        ),
        check=False,
    )
    assert result.status == "failed"
    assert result.error is not None
    assert result.error.kind == "usage"
    assert "conflicting" in result.error.message.lower()


def test_2754_shared_non_diagnostic_spikein_contig_warns_unverified(
    tmp_path: Path,
) -> None:
    """Sharing only an arbitrary non-diagnostic contig length must not suppress
    the annotation_build_unverified warning."""
    query = Path(
        _vcf(
            tmp_path / "spikein_query.vcf.gz",
            ["100 snv C T . PASS . GT 0/1"],
            contig="spikein",
            length=5000,
        )
    )
    gnomad = Path(
        _vcf(
            tmp_path / "spikein_gnomad.vcf.gz",
            ["100 . C T . . AF=0.05 GT 0/1"],
            contig="spikein",
            length=5000,
            info=("AF",),
        )
    )
    result = api.annotate.gnomad(
        api.AnnotateGnomadParams(
            vcf_input=query, gnomad_file=gnomad, outdir=tmp_path / "out"
        ),
        check=False,
    )
    assert result.status == "ok", result.error
    assert any(w.code == "annotation_build_unverified" for w in result.warnings)


def test_2754_distinct_t2t_builds_conflict_and_bare_t2t_is_unverified(
    tmp_path: Path,
) -> None:
    """Distinct T2T Major Builds (CHM13 vs HG002 vs PR1) must conflict cleanly,
    while bare 't2t' is ambiguous and remains unverified."""
    chm13_query = Path(
        fast_bgzip_index_text(
            tmp_path / "chm13.vcf.gz",
            "##fileformat=VCFv4.2\n"
            "##assembly=T2T-CHM13v2.0\n"
            "##contig=<ID=chr1,length=248387328>\n"
            '##FORMAT=<ID=GT,Number=1,Type=String,Description="g">\n'
            "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS\n"
            "chr1\t100\tsnv\tC\tT\t.\tPASS\t.\tGT\t0/1\n",
        )
    )
    hg002_table = Path(
        _tsv(
            tmp_path / "phylop_t2t_hg002.tsv.gz",
            "#Chr\tStart\tEnd\tScore",
            ["chr1 100 100 3.0"],
        )
    )
    pr1_table = Path(
        _tsv(
            tmp_path / "phylop_t2t_pr1.tsv.gz",
            "#Chr\tStart\tEnd\tScore",
            ["chr1 100 100 3.0"],
        )
    )
    for bad_table, out_name in ((hg002_table, "out_hg002"), (pr1_table, "out_pr1")):
        failed = api.annotate.phylop(
            api.AnnotatePhylopParams(
                vcf_input=chm13_query, phylop_file=bad_table, outdir=tmp_path / out_name
            ),
            check=False,
        )
        assert failed.status == "failed"
        assert failed.error is not None
        assert failed.error.kind == "usage"
        assert "mismatch" in failed.error.message.lower()

    bare_t2t_query = Path(
        fast_bgzip_index_text(
            tmp_path / "bare_t2t.vcf.gz",
            "##fileformat=VCFv4.2\n"
            "##assembly=t2t\n"
            "##contig=<ID=chr1>\n"
            '##FORMAT=<ID=GT,Number=1,Type=String,Description="g">\n'
            "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS\n"
            "chr1\t100\tsnv\tC\tT\t.\tPASS\t.\tGT\t0/1\n",
        )
    )
    bare_t2t_table = Path(
        _tsv(
            tmp_path / "phylop_t2t.tsv.gz",
            "#Chr\tStart\tEnd\tScore",
            ["chr1 100 100 3.0"],
        )
    )
    unverified = api.annotate.phylop(
        api.AnnotatePhylopParams(
            vcf_input=bare_t2t_query,
            phylop_file=bare_t2t_table,
            outdir=tmp_path / "out_bare",
        ),
        check=False,
    )
    assert unverified.status == "ok", unverified.error
    assert any(w.code == "annotation_build_unverified" for w in unverified.warnings)


def test_2754_indexed_resource_probes_out_of_bounds_final_row_and_vcf_record(
    tmp_path: Path,
) -> None:
    """Index-based probing past each known contig end must catch an out-of-bounds
    final row in a large TSV and an out-of-bounds record in a headerless-length VCF."""
    query = Path(_grch38_snv_sample(tmp_path))

    # 1. TSV with >1000 leading valid rows so the single out-of-bounds row sits at the very end.
    tsv_rows = [f"1 {p} {p} 1.0" for p in range(100, 1400)] + [
        "1 249100000 249100000 2.5"
    ]
    tsv = Path(_tsv(tmp_path / "scores.tsv.gz", "#Chr\tStart\tEnd\tScore", tsv_rows))
    tsv_res = api.annotate.phylop(
        api.AnnotatePhylopParams(
            vcf_input=query, phylop_file=tsv, outdir=tmp_path / "out_tsv"
        ),
        check=False,
    )
    assert tsv_res.status == "failed"
    assert tsv_res.error is not None
    assert tsv_res.error.kind == "usage"
    assert "249,100,000" in tsv_res.error.message

    # 2. Indexed VCF resource with no ##contig lengths and no build token, but a record past chr1 end.
    vcf_res_file = Path(
        fast_bgzip_index_text(
            tmp_path / "scores.vcf.gz",
            "##fileformat=VCFv4.2\n"
            "##contig=<ID=1>\n"
            '##INFO=<ID=AF,Number=A,Type=Float,Description="f">\n'
            "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
            "1\t100\t.\tC\tT\t.\t.\tAF=0.05\n"
            "1\t249100000\t.\tC\tT\t.\t.\tAF=0.01\n",
        )
    )
    vcf_res = api.annotate.gnomad(
        api.AnnotateGnomadParams(
            vcf_input=query, gnomad_file=vcf_res_file, outdir=tmp_path / "out_vcf"
        ),
        check=False,
    )
    assert vcf_res.status == "failed"
    assert vcf_res.error is not None
    assert vcf_res.error.kind == "usage"
    assert "249,100,000" in vcf_res.error.message


@needs_tools("samtools")
def test_2754_query_vs_fasta_secondary_contig_length_mismatch_raises_usage_error(
    tmp_path: Path,
) -> None:
    """When chr1 agrees with the FASTA but chr2 differs, build concordance must
    fail directly with UsageError even on coordinate-only PhyloP tables."""
    ref = write_fasta(tmp_path / "ref.fa", {"chr1": "A" * 50, "chr2": "C" * 50})
    query = Path(
        fast_bgzip_index_text(
            tmp_path / "bad_chr2.vcf.gz",
            "##fileformat=VCFv4.2\n"
            "##contig=<ID=chr1,length=50>\n"
            "##contig=<ID=chr2,length=60>\n"
            '##FORMAT=<ID=GT,Number=1,Type=String,Description="g">\n'
            "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS\n"
            "chr1\t10\tsnv\tA\tG\t.\tPASS\t.\tGT\t0/1\n",
        )
    )
    table = Path(
        _tsv(
            tmp_path / "phylop.tsv.gz",
            "#Chr\tStart\tEnd\tScore",
            ["chr1 10 10 2.0"],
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
    assert "chr2" in result.error.message


def test_2754_no_ref_counts_mnv_and_symbolic_del_but_excludes_gvcf_non_ref(
    tmp_path: Path,
) -> None:
    """Without --ref, MNVs and real symbolic variants like <DEL> are skipped
    and counted in unmatched_indels_no_reference, whereas gVCF <NON_REF> blocks
    are not counted as unmatched variants."""
    query = Path(
        fast_bgzip_index_text(
            tmp_path / "mixed_types.vcf.gz",
            "##fileformat=VCFv4.2\n"
            f"##contig=<ID=chr1,length={HG38_CHR1}>\n"
            '##ALT=<ID=DEL,Description="Deletion">\n'
            '##ALT=<ID=NON_REF,Description="gVCF non-ref">\n'
            '##INFO=<ID=END,Number=1,Type=Integer,Description="End">\n'
            '##FORMAT=<ID=GT,Number=1,Type=String,Description="g">\n'
            "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS\n"
            "chr1\t100\tsnv\tC\tT\t.\tPASS\t.\tGT\t0/1\n"
            "chr1\t200\tmnv\tAC\tGT\t.\tPASS\t.\tGT\t0/1\n"
            "chr1\t300\tsvdel\tA\t<DEL>\t.\tPASS\tEND=350\tGT\t0/1\n"
            "chr1\t400\tblock\tG\t<NON_REF>\t.\tPASS\tEND=410\tGT\t0/0\n",
        )
    )
    gnomad = Path(
        _vcf(
            tmp_path / "gnomad_hg38.vcf.gz",
            [
                "100 . C T . . AF=0.05 GT 0/1",
                "200 . AC GT . . AF=0.02 GT 0/1",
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
        "mnv:GT:.",
        "svdel:<DEL>:.",
        "block:<NON_REF>:.",
    ]
    assert result.metrics.get("unmatched_indels_no_reference") == 2
    indel_warnings = [
        w
        for w in result.warnings
        if w.code == "annotation_indels_unmatched_no_reference"
    ]
    assert len(indel_warnings) == 1
    assert indel_warnings[0].details.get("count") == 2


@needs_tools("samtools")
def test_2754_fasta_backed_exempt_chrm_16570_does_not_abort_autosomal_annotation(
    tmp_path: Path,
) -> None:
    """With a FASTA (rCRS MT=16,569), a Yoruba resource chrM=16,571 carrying a
    record at chrM:16570 must not abort in the bounds probe; chrM is skipped by
    matching.py while autosomal records still annotate cleanly."""
    ref = write_fasta(
        tmp_path / "ref.fa",
        {"chr1": "A" * 99 + "C" + "A" * 100, "MT": "A" * 16569},
    )
    query = Path(
        fast_bgzip_index_text(
            tmp_path / "query.vcf.gz",
            "##fileformat=VCFv4.2\n"
            "##contig=<ID=chr1,length=200>\n"
            "##contig=<ID=MT,length=16569>\n"
            '##FORMAT=<ID=GT,Number=1,Type=String,Description="g">\n'
            "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS\n"
            "chr1\t100\tauto\tC\tT\t.\tPASS\t.\tGT\t0/1\n"
            "MT\t100\tmito\tA\tG\t.\tPASS\t.\tGT\t1/1\n",
        )
    )
    resource = Path(
        fast_bgzip_index_text(
            tmp_path / "gnomad.vcf.gz",
            "##fileformat=VCFv4.2\n"
            "##contig=<ID=1,length=200>\n"
            "##contig=<ID=chrM,length=16571>\n"
            '##INFO=<ID=AF,Number=A,Type=Float,Description="f">\n'
            "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
            "1\t100\t.\tC\tT\t.\t.\tAF=0.05\n"
            "chrM\t16570\t.\tA\tG\t.\t.\tAF=0.2\n",
        )
    )
    outdir = tmp_path / "out"
    result = api.annotate.gnomad(
        api.AnnotateGnomadParams(
            vcf_input=query, gnomad_file=resource, ref=ref, outdir=outdir
        ),
        check=False,
    )
    assert result.status == "ok", result.error
    assert _query(outdir / "gnomad_annotated.vcf.gz", "%ID:%GNOMAD_AF\n") == [
        "auto:0.05",
        "mito:.",
    ]
    assert any(
        w.code == "annotation_mito_reference_incompatible" for w in result.warnings
    )


def test_2754_tsv_numeric_build_alias_38_in_genome_column_is_refused(
    tmp_path: Path,
) -> None:
    """Explicit numeric build aliases like '38' in a TSV genome column must be
    recognized as GRCh38 and refused against a GRCh37 query VCF."""
    query = Path(_grch37_snv_sample(tmp_path))
    table = Path(
        _tsv(
            tmp_path / "am.tsv.gz",
            AM_HEADER,
            ["chr1 100 C T 38 P1 ENST1 A1V 0.95 likely_pathogenic"],
        )
    )
    result = api.annotate.alphamissense(
        api.AnnotateAlphamissenseParams(
            vcf_input=query, am_file=table, outdir=tmp_path / "out"
        ),
        check=False,
    )
    assert result.status == "failed"
    assert result.error is not None
    assert result.error.kind == "usage"
    assert "mismatch" in result.error.message.lower()


def test_2754_tsv_assembly_hg002_and_reference_hg01243_v3_conflict_with_chm13(
    tmp_path: Path,
) -> None:
    """TSV ##assembly=HG002 must parse as T2T HG002 and ##reference=hg01243_v3.fna.gz
    must parse as T2T PR1, both conflicting with a T2T CHM13 query VCF."""
    chm13_query = Path(
        fast_bgzip_index_text(
            tmp_path / "chm13.vcf.gz",
            "##fileformat=VCFv4.2\n"
            "##assembly=T2T-CHM13v2.0\n"
            "##contig=<ID=chr1,length=248387328>\n"
            '##FORMAT=<ID=GT,Number=1,Type=String,Description="g">\n'
            "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS\n"
            "chr1\t100\tsnv\tC\tT\t.\tPASS\t.\tGT\t0/1\n",
        )
    )
    hg002_tsv = Path(
        _tsv(
            tmp_path / "scores_a.tsv.gz",
            "##assembly=HG002\n#Chr\tStart\tEnd\tScore",
            ["chr1 100 100 3.0"],
        )
    )
    pr1_tsv = Path(
        _tsv(
            tmp_path / "scores_b.tsv.gz",
            "##reference=hg01243_v3.fna.gz\n#Chr\tStart\tEnd\tScore",
            ["chr1 100 100 3.0"],
        )
    )
    for bad_table, out_name, expected_build in (
        (hg002_tsv, "out_hg002", "T2T HG002"),
        (pr1_tsv, "out_pr1", "T2T PR1"),
    ):
        result = api.annotate.phylop(
            api.AnnotatePhylopParams(
                vcf_input=chm13_query,
                phylop_file=bad_table,
                outdir=tmp_path / out_name,
            ),
            check=False,
        )
        assert result.status == "failed"
        assert result.error is not None
        assert result.error.kind == "usage"
        assert expected_build in result.error.message

    pr1_vcf = Path(
        fast_bgzip_index_text(
            tmp_path / "scores_pr1.vcf.gz",
            "##fileformat=VCFv4.2\n"
            "##reference=file:///refs/hg01243_v3.fna.gz\n"
            "##contig=<ID=chr1>\n"
            '##INFO=<ID=AF,Number=A,Type=Float,Description="f">\n'
            "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
            "chr1\t100\t.\tC\tT\t.\t.\tAF=0.05\n",
        )
    )
    vcf_result = api.annotate.gnomad(
        api.AnnotateGnomadParams(
            vcf_input=chm13_query,
            gnomad_file=pr1_vcf,
            outdir=tmp_path / "out_pr1_vcf",
        ),
        check=False,
    )
    assert vcf_result.status == "failed"
    assert vcf_result.error is not None
    assert vcf_result.error.kind == "usage"
    assert "T2T PR1" in vcf_result.error.message


def test_2754_nonzero_bounds_probe_without_stdout_fails_instead_of_passing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When the index bounds probe exits nonzero with empty stdout, it must
    raise an error rather than silently passing the bounds check."""
    import io

    from wgsextract_cli.commands.annotate import resource_ref_check

    query = Path(_grch38_snv_sample(tmp_path))
    resource = Path(
        fast_bgzip_index_text(
            tmp_path / "gnomad_hg38.vcf.gz",
            "##fileformat=VCFv4.2\n"
            f"##contig=<ID=1,length={HG38_CHR1}>\n"
            '##INFO=<ID=AF,Number=A,Type=Float,Description="f">\n'
            "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
            "1\t100\t.\tC\tT\t.\t.\tAF=0.05\n",
        )
    )
    real_popen = getattr(resource_ref_check, "popen", None)

    class _FailingProbe:
        def __init__(self, stderr: object) -> None:
            self.stdout = io.StringIO("")
            self._stderr = stderr

        def __enter__(self) -> _FailingProbe:
            return self

        def __exit__(self, *_exc: object) -> None:
            return None

        def poll(self) -> int:
            return 1

        def kill(self) -> None:
            return None

        def wait(self) -> int:
            if hasattr(self._stderr, "write"):
                self._stderr.write(b"simulated index read error\n")
            return 1

    def failing_probe_popen(cmd: list[str], **kwargs: object) -> object:
        if cmd[:2] == ["bcftools", "query"] and "-R" in cmd:
            return _FailingProbe(kwargs.get("stderr"))
        assert real_popen is not None
        return real_popen(cmd, **kwargs)

    monkeypatch.setattr(resource_ref_check, "popen", failing_probe_popen, raising=False)
    result = api.annotate.gnomad(
        api.AnnotateGnomadParams(
            vcf_input=query, gnomad_file=resource, outdir=tmp_path / "out"
        ),
        check=False,
    )
    assert result.status == "failed"
    assert result.error is not None
    assert "bounds probe failed" in result.error.message.lower()
    assert "simulated index read error" in result.error.message
