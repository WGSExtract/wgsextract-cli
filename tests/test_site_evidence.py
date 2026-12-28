"""#1889: point read counts never become caller genotypes."""

import csv
import json
from pathlib import Path

import pytest

from tests.htslib_helpers import needs_htslib, sam_to_bam, snp_sample, write_fasta
from wgsextract_cli import api
from wgsextract_cli.core.alignment_evidence import AlignmentReads
from wgsextract_cli.core.site_evidence import Site, classify, collect, read_sites
from wgsextract_cli.core.utils import UsageError


@pytest.mark.parametrize(
    ("bases", "reason", "state", "depth"),
    [
        (".....,,,,,", "reference_supported", "reference_supported", 10),
        ("", "zero_depth", "not_assessed", 0),
        (".,", "low_depth", "not_assessed", 2),
        ("..........", "single_strand", "not_assessed", 10),
        (".....,,,,G", "non_reference_reads", "non_reference_reads", 10),
        (".....,,,,,+1T", "indel_skip_or_ambiguous", "not_assessed", 10),
        (".....,,,,,*", "indel_skip_or_ambiguous", "not_assessed", 10),
        (".....,,,,,>", "indel_skip_or_ambiguous", "not_assessed", 10),
    ],
)
def test_conservative_states(bases: str, reason: str, state: str, depth: int) -> None:
    row = classify(Site("chr1", 10, "A", "T"), "A", bases)
    assert (row["reason"], row["state"], row["depth"]) == (reason, state, depth)
    assert row["callable"] == (state == "reference_supported")
    assert row["alt_count"] == 0  # Off-target G is still detected above.


def test_saturation_never_supports_reference() -> None:
    row = classify(Site("1", 1, "A"), "A", ".....,,,,,", saturated=True)
    assert row["state"] == "not_assessed"
    assert row["reason"] == "depth_saturated"


@pytest.mark.parametrize(
    ("suffix", "content", "expected"),
    [
        ("bed", "chr1\t0\t1\n", Site("chr1", 1)),
        ("tsv", "chrom\tpos\tref\talt\nchr1\t1\tA\tG\n", Site("chr1", 1, "A", "G")),
        (
            "vcf",
            "##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\nchr1\t1\t.\tA\tG\t.\tPASS\t.\n",
            Site("chr1", 1, "A", "G"),
        ),
    ],
)
def test_site_coordinates(
    tmp_path: Path, suffix: str, content: str, expected: Site
) -> None:
    path = tmp_path / f"sites.{suffix}"
    path.write_text(content)
    assert read_sites(path) == [expected]


@needs_htslib
@pytest.mark.parametrize("kind", ["bam", "cram"])
def test_small_alignment_counts_and_complete_rows(tmp_path: Path, kind: str) -> None:
    sample = snp_sample(tmp_path)
    alignment = AlignmentReads.checked(
        Path(getattr(sample, kind)), Path(sample.ref), "S"
    )
    work = tmp_path / "work"
    work.mkdir()
    sites = [
        Site("chr1", 800),
        Site("chr1", 1000),
        Site("chr1", 1),
        Site("chr1", 800, "AA", "A"),
        Site("chrX", 800),
        Site("1", 800),
        Site("chr1", 800),
    ]
    rows = collect(alignment, sites, work)
    assert [r["state"] for r in rows] == [
        "reference_supported",
        "non_reference_reads",
        "not_assessed",
        "not_assessed",
        "not_assessed",
        "not_assessed",
        "reference_supported",
    ]
    assert rows[0]["depth"] == 20
    assert rows[0]["ref_count"] == 20
    assert rows[1]["non_ref_fraction"] == 1
    assert rows[2]["depth"] == 0
    assert [r["reason"] for r in rows[3:6]] == [
        "unsupported_allele",
        "contig_missing",
        "contig_missing",
    ]
    assert rows[3]["depth"] is None


@needs_htslib
def test_base_mapping_duplicate_and_unavailable_quality_filters(tmp_path: Path) -> None:
    fasta = write_fasta(tmp_path / "ref.fa", {"chr1": "A" * 100})
    header = ["@HD\tVN:1.6", "@SQ\tSN:chr1\tLN:100", "@RG\tID:rg\tSM:S"]
    reads = []
    for i, (flag, mq, qual, seq) in enumerate(
        [(0, 20, "5", "A")] * 5
        + [(16, 20, "5", "A")] * 5
        + [
            (0, 19, "I", "T"),
            (0, 60, "!", "T"),
            (0, 60, "4", "T"),
            (65, 60, "I", "T"),
            (1024, 60, "I", "T"),
            (256, 60, "I", "T"),
            (2048, 60, "I", "T"),
            (512, 60, "I", "T"),
            (0, 255, "I", "T"),
            (0, 60, "*", "T"),
        ]
    ):
        quality = "*" if qual == "*" else qual * 20
        reads.append(
            f"r{i}\t{flag}\tchr1\t1\t{mq}\t20M\t*\t0\t0\t{seq * 20}\t{quality}\tRG:Z:rg"
        )
    bam = sam_to_bam([*header, *reads], tmp_path / "s.bam")
    alignment = AlignmentReads.checked(Path(bam), fasta)
    (row,) = collect(alignment, [Site("chr1", 10, "A", "T")], tmp_path)
    assert (row["state"], row["depth"], row["alt_count"]) == (
        "reference_supported",
        10,
        0,
    )


@needs_htslib
def test_ref_and_sample_checks(tmp_path: Path) -> None:
    sample = snp_sample(tmp_path)
    with pytest.raises(UsageError, match="sample"):
        AlignmentReads.checked(Path(sample.bam), Path(sample.ref), "other")
    alignment = AlignmentReads.checked(Path(sample.bam), Path(sample.ref))
    wrong = {"A": "C", "C": "G", "G": "T", "T": "A"}[sample.calls[0][2]]
    with pytest.raises(UsageError, match="REF mismatch"):
        collect(alignment, [Site("chr1", 1000, wrong)], tmp_path)


@needs_htslib
def test_site_evidence_api_writes_table_and_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from wgsextract_cli.commands.vcf import site_evidence
    from wgsextract_cli.core.table_writer import Column

    observed_columns: list[Column] = []
    write_table = site_evidence.write_table

    def record_columns(path, columns, rows, table_format):
        observed_columns.extend(columns)
        return write_table(path, columns, rows, table_format)

    monkeypatch.setattr(site_evidence, "write_table", record_columns)
    sample = snp_sample(tmp_path)
    sites = tmp_path / "sites.tsv"
    sites.write_text("chr1\t800\nchr1\t1000\nchr1\t1\n")
    result = api.vcf.site_evidence(
        api.VcfSiteEvidenceParams(
            sites=sites,
            alignment=Path(sample.bam),
            alignment_reference=Path(sample.ref),
        )
    )
    (output,) = [o for o in result.outputs if o.role == "site_evidence"]
    with Path(output.path).open(encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle, delimiter="\t"))
    assert [r["state"] for r in rows] == [
        "reference_supported",
        "non_reference_reads",
        "not_assessed",
    ]
    assert Path(output.path).parent == tmp_path / "WGSEv6"
    assert result.details["site_evidence_policy"]["genotypes_inferred"] is False
    assert next(c for c in observed_columns if c.name == "callable").type == "BOOLEAN"


@needs_htslib
@pytest.mark.parametrize("source_gvcf", [False, True])
@pytest.mark.parametrize("contig", ["chr1", "1"])
def test_panel_alignment_adds_evidence_without_genotypes(
    tmp_path: Path, contig: str, source_gvcf: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.htslib_helpers import bgzip_index
    from wgsextract_cli.core import reference_evidence

    def no_companion(path: str) -> None:
        pytest.fail("Explicit alignment must not discover companion evidence")

    monkeypatch.setattr(reference_evidence, "companion", no_companion)
    sample = snp_sample(tmp_path, contig=contig)
    vcf = tmp_path / "sample.vcf"
    vcf.write_text(
        f'##fileformat=VCFv4.2\n##contig=<ID={contig},length=3000>\n##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS\n"
    )
    if source_gvcf:
        ref = Path(sample.ref).read_text(encoding="utf-8").splitlines()[1][799]
        text = vcf.read_text(encoding="utf-8").replace(
            "#CHROM",
            "##GVCFBlock0-20=minGQ=0(inclusive),maxGQ=20(exclusive)\n"
            '##INFO=<ID=END,Number=1,Type=Integer,Description="End">\n'
            '##FORMAT=<ID=MIN_DP,Number=1,Type=Integer,Description="Minimum depth">\n'
            '##FORMAT=<ID=GQ,Number=1,Type=Integer,Description="Quality">\n#CHROM',
        )
        vcf.write_text(
            text
            + f"{contig}\t800\t.\t{ref}\t<NON_REF>\t.\tPASS\tEND=800\tGT:MIN_DP:GQ\t0/0:20:60\n",
            encoding="utf-8",
        )
    indexed = Path(bgzip_index(vcf))
    panel = tmp_path / "panel.json"
    # The panel coordinate parser uses chr-prefixed contig names.
    ref = Path(sample.ref).read_text(encoding="utf-8").splitlines()[1][799]
    alt_ref = sample.calls[0][2]
    alt = sample.calls[0][3]
    panel.write_text(
        json.dumps(
            {
                "schema": "wgsextract.panel/1",
                "version": "1",
                "id": "reads",
                "name": "Read evidence",
                "build": "GRCh38",
                "sites": [
                    {"id": "s", "locus": f"GRCh38:chr1:800:{ref}>T"},
                    {"id": "alt", "locus": f"GRCh38:chr1:1000:{alt_ref}>{alt}"},
                ],
                "haplotypes": [
                    {
                        "id": "h",
                        "gene": "MTHFR",
                        "sites": [
                            f"GRCh38:chr1:800:{ref}",
                            f"GRCh38:chr1:1000:{alt_ref}",
                        ],
                        "alleles": {
                            "reference": [ref, alt_ref],
                            "alternate": [ref, alt],
                        },
                    }
                ],
            }
        )
    )
    result = api.health.panel_audit(
        api.HealthPanelAuditParams(
            panel=panel,
            vcf_input=indexed,
            alignment=Path(sample.bam),
            alignment_reference=Path(sample.ref),
            build="hg38",
            research_panel=True,
        )
    )
    report = next(o for o in result.outputs if o.role == "panel_audit")
    document = json.loads(Path(report.path).read_text(encoding="utf-8"))
    site, alt_site = document["sites"]
    assert site["read_evidence"]["state"] == "reference_supported"
    assert site["genotype"] == ("0/0" if source_gvcf else None)
    assert site["status"] == ("confident_reference" if source_gvcf else "not_assessed")
    assert document["reference_evidence"] == ("input" if source_gvcf else None)
    assert alt_site["read_evidence"]["state"] == "uncalled_variant_reads"
    (haplotype,) = document["haplotypes"]
    assert haplotype["status"] == ("partial" if source_gvcf else "not_assessed")
    assert [s["read_evidence"]["state"] for s in haplotype["sites"]] == [
        "reference_supported",
        "uncalled_variant_reads",
    ]
    assert "diplotype" not in haplotype


@needs_htslib
@pytest.mark.parametrize("sample", [None, "second"])
def test_gvcf_preserves_unknown_read_counts(tmp_path: Path, sample: str | None) -> None:
    from tests.htslib_helpers import bgzip_index

    path = tmp_path / "sample.g.vcf"
    path.write_text(
        "##fileformat=VCFv4.2\n##contig=<ID=chr1,length=100>\n"
        "##GVCFBlock0-20=minGQ=0(inclusive),maxGQ=20(exclusive)\n"
        '##INFO=<ID=END,Number=1,Type=Integer,Description="End">\n'
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
        '##FORMAT=<ID=DP,Number=1,Type=Integer,Description="Depth">\n'
        '##FORMAT=<ID=MIN_DP,Number=1,Type=Integer,Description="Minimum depth">\n'
        '##FORMAT=<ID=GQ,Number=1,Type=Integer,Description="Quality">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS\n"
        "chr1\t1\t.\tA\t<NON_REF>\t.\tPASS\tEND=10\tGT:DP:MIN_DP:GQ\t0/0:20:20:60\n",
        encoding="utf-8",
    )
    if sample:
        text = (
            path.read_text(encoding="utf-8")
            .replace("FORMAT\tS\n", "FORMAT\tS\tsecond\n")
            .replace("0/0:20:20:60\n", "0/0:1:1:60\t0/0:20:20:60\n")
        )
        path.write_text(text, encoding="utf-8")
    gvcf = Path(bgzip_index(path))
    sites = tmp_path / "sites.tsv"
    sites.write_text("chr1\t1\tA\tG\nchr1\t50\tA\tG\n", encoding="utf-8")
    result = api.vcf.site_evidence(
        api.VcfSiteEvidenceParams(sites=sites, gvcf=gvcf, sample=sample)
    )
    table = next(o for o in result.outputs if o.role == "site_evidence")
    with Path(table.path).open(encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle, delimiter="\t"))
    assert [r["state"] for r in rows] == ["reference_supported", "not_assessed"]
    assert [r["depth"] for r in rows] == ["", ""]
    assert result.details["site_evidence_policy"]["thresholds"]["min_depth"] > 0
    if sample:
        with pytest.raises(api.CommandFailed, match="sample"):
            api.vcf.site_evidence(api.VcfSiteEvidenceParams(sites=sites, gvcf=gvcf))


@needs_htslib
def test_overlapping_mates_count_once_and_indels_veto(tmp_path: Path) -> None:
    fasta = write_fasta(tmp_path / "ref.fa", {"chr1": "A" * 100})
    header = ["@HD\tVN:1.6", "@SQ\tSN:chr1\tLN:100", "@RG\tID:rg\tSM:S"]
    reads = []
    for i in range(10):
        reads.extend(
            [
                f"p{i}\t99\tchr1\t1\t60\t20M\t=\t5\t24\t{'A' * 20}\t{'I' * 20}\tRG:Z:rg",
                f"p{i}\t147\tchr1\t5\t60\t20M\t=\t1\t-24\t{'A' * 20}\t{'I' * 20}\tRG:Z:rg",
            ]
        )
    bam = sam_to_bam([*header, *reads], tmp_path / "paired.bam")
    alignment = AlignmentReads.checked(Path(bam), fasta)
    (row,) = collect(alignment, [Site("chr1", 10, "A")], tmp_path)
    assert row["depth"] == 10
    # An insertion/deletion anchor must not be interpreted as clean REF support.
    for cigar, length in (("10M1I10M", 21), ("10M1D10M", 20)):
        bam = sam_to_bam(
            [
                *header,
                *(
                    f"r{i}\t{16 if i % 2 else 0}\tchr1\t1\t60\t{cigar}\t*\t0\t0\t{'A' * length}\t{'I' * length}\tRG:Z:rg"
                    for i in range(10)
                ),
            ],
            tmp_path / "indel.bam",
        )
        alignment = AlignmentReads.checked(Path(bam), fasta)
        (row,) = collect(alignment, [Site("chr1", 10, "A")], tmp_path)
        assert row["state"] == "not_assessed"
        assert row["reason"] == "indel_skip_or_ambiguous"


@pytest.mark.parametrize("alt", ["A", "A,G"])
def test_alt_must_not_include_reference(alt: str) -> None:
    assert not Site("chr1", 1, "A", alt).supported
    assert (
        classify(Site("chr1", 1, None, alt), "A", ".....,,,,,")["reason"]
        == "unsupported_allele"
    )


def test_multiallelic_counts_include_all_requested_alts() -> None:
    row = classify(Site("chr1", 1, "A", "G,T"), "A", ".,Gt")
    assert (row["alt_count"], row["alt_fraction"], row["non_ref_fraction"]) == (
        2,
        0.5,
        0.5,
    )


@needs_htslib
@pytest.mark.parametrize("contig", ["chrX", "chrY", "chrM"])
def test_non_autosomal_read_evidence_is_not_assessed(
    tmp_path: Path, contig: str
) -> None:
    sample = snp_sample(tmp_path, contig=contig)
    alignment = AlignmentReads.checked(Path(sample.bam), Path(sample.ref))
    (row,) = collect(alignment, [Site(contig, 800)], tmp_path)
    assert (row["state"], row["reason"], row["depth"], row["callable"]) == (
        "not_assessed",
        "unsupported_ploidy",
        None,
        False,
    )


@needs_htslib
def test_raw_saturation_and_out_of_range_sites(tmp_path: Path) -> None:
    fasta = write_fasta(tmp_path / "ref.fa", {"chr1": "A" * 100})
    bam = sam_to_bam(
        [
            "@HD\tVN:1.6",
            "@SQ\tSN:chr1\tLN:100",
            "@RG\tID:rg\tSM:S",
            *(
                f"r{i}\t{16 if i % 2 else 0}\tchr1\t1\t60\t20M\t*\t0\t0\t{'A' * 20}\t{'I' * 20}\tRG:Z:rg"
                for i in range(10_000)
            ),
        ],
        tmp_path / "s.bam",
    )
    rows = collect(
        AlignmentReads.checked(Path(bam), fasta),
        [Site("chr1", 10), Site("chr1", 101), Site("chrZ", 1)],
        tmp_path,
    )
    assert [r["reason"] for r in rows] == [
        "depth_saturated",
        "position_out_of_range",
        "contig_missing",
    ]
    assert all(r["depth"] is None and not r["callable"] for r in rows)


@needs_htslib
@pytest.mark.parametrize("source", ["alignment", "gvcf"])
def test_sites_vcf_build_must_match_evidence(tmp_path: Path, source: str) -> None:
    from tests.htslib_helpers import bgzip_index

    sites = tmp_path / "sites.vcf"
    sites.write_text(
        "##fileformat=VCFv4.2\n##contig=<ID=chr1,length=99>\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\nchr1\t1\t.\tA\tG\t.\tPASS\t.\n",
        encoding="utf-8",
    )
    if source == "alignment":
        sample = snp_sample(tmp_path)
        params = api.VcfSiteEvidenceParams(
            sites=sites,
            alignment=Path(sample.bam),
            alignment_reference=Path(sample.ref),
        )
    else:
        gvcf = tmp_path / "s.g.vcf"
        gvcf.write_text(
            '##fileformat=VCFv4.2\n##contig=<ID=chr1,length=100>\n##GVCFBlock0-20=minGQ=0(inclusive),maxGQ=20(exclusive)\n##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS\n',
            encoding="utf-8",
        )
        params = api.VcfSiteEvidenceParams(sites=sites, gvcf=Path(bgzip_index(gvcf)))
    with pytest.raises(api.CommandFailed, match="contig lengths differ"):
        api.vcf.site_evidence(params)
    assert not (tmp_path / "WGSEv6").exists()


@pytest.mark.parametrize(
    "options",
    [
        {"alignment": Path("a.bam"), "gvcf": Path("a.g.vcf.gz")},
        {"alignment_reference": Path("ref.fa")},
    ],
)
def test_panel_rejects_conflicting_evidence_options(options: dict[str, Path]) -> None:
    with pytest.raises(UsageError, match="--alignment"):
        api.HealthPanelAuditParams(
            panel=Path("panel.toml"),
            vcf_input=Path("sample.vcf"),
            research_panel=True,
            **options,
        )


@needs_htslib
def test_failed_sample_check_removes_default_output_folder(tmp_path: Path) -> None:
    sample = snp_sample(tmp_path)
    sites = tmp_path / "sites.tsv"
    sites.write_text("chr1\t800\n", encoding="utf-8")
    with pytest.raises(api.CommandFailed, match="sample"):
        api.vcf.site_evidence(
            api.VcfSiteEvidenceParams(
                sites=sites,
                alignment=Path(sample.bam),
                alignment_reference=Path(sample.ref),
                sample="other",
            )
        )
    assert not (tmp_path / "WGSEv6").exists()


def test_read_sites_uppercase_gzip(tmp_path):
    import gzip

    path = tmp_path / "SITES.VCF.GZ"
    path.write_bytes(gzip.compress(b"1\t3\t.\tA\tG\t.\tPASS\t.\n"))
    assert read_sites(path) == [Site("1", 3, "A", "G")]
