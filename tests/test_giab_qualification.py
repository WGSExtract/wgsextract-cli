"""Regression tests for the standalone GIAB qualification runner."""

import csv
import hashlib
import shutil
import subprocess
import sys
import tomllib
from dataclasses import replace
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="LongRun uses POSIX locking"
)


def test_slice_clips_to_confident_ploidy_on_each_side_of_par(tmp_path: Path) -> None:
    from scripts.giab_qualification import intersect, read_bed, select_scope

    confidence = tmp_path / "confident.bed"
    confidence.write_text("chr20\t6\t20\nchrX\t6\t14\nchrX\t13\t19\n", encoding="utf-8")
    scope = select_scope({"chr20": 30, "chrX": 30}, ["chrX:10-15"], autosomes=False)
    bed = read_bed(confidence, scope)

    assert intersect(bed, {"chrX": [(0, 12)]}) == {"chrX": [(9, 12)]}
    assert intersect(bed, {"chrX": [(12, 30)]}) == {"chrX": [(12, 15)]}
    with pytest.raises(ValueError, match="outside this benchmark/reference"):
        select_scope({"chr20": 30}, ["chr20:10-15"], autosomes=False)


def test_existing_corrupt_asset_is_rejected(tmp_path: Path) -> None:
    from scripts.giab_qualification import Asset

    asset = Asset(
        "https://example.invalid/truth.bed", "d41d8cd98f00b204e9800998ecf8427e"
    )
    asset.path(tmp_path).write_text("wrong release\n", encoding="utf-8")
    with pytest.raises(ValueError, match="md5 mismatch"):
        asset.fetch(tmp_path)


@pytest.mark.parametrize("file", ["sample.fa", "sample.fa.fai"])
def test_score_rejects_tampered_cached_reference(tmp_path: Path, file: str) -> None:
    from scripts.giab_qualification import CONFIG, Asset, load_benchmark, score

    reference = b">chrX\nACTG\n"
    index = b"chrX\t4\t6\t4\t5\n"
    config = tomllib.loads(CONFIG.read_text(encoding="utf-8"))
    benchmark = replace(
        load_benchmark(config, "xy-grch38"),
        reference=Asset("https://example.invalid/sample.fa.gz", ""),
        fasta_sha256=hashlib.sha256(reference).hexdigest(),
        fai_sha256=hashlib.sha256(index).hexdigest(),
    )
    (tmp_path / "sample.fa").write_bytes(reference)
    (tmp_path / "sample.fa.fai").write_bytes(index)
    (tmp_path / file).write_bytes(
        b">chrX\nACAG\n" if file == "sample.fa" else b"chrX\t4\t7\t4\t5\n"
    )

    with pytest.raises(ValueError, match=rf"sha256 mismatch for .*{file}:"):
        score(
            benchmark, {"cache": tmp_path, "query": tmp_path / "query.vcf.gz"}, tmp_path
        )


def test_report_uses_pass_totals_and_keeps_undefined_metrics(tmp_path: Path) -> None:
    from scripts.giab_qualification import summarize

    prefix = tmp_path / "happy"
    prefix.with_suffix(".extended.csv").write_text(
        "Type,Subtype,Subset,Filter,Genotype,QQ.Field,QQ,TRUTH.TOTAL,QUERY.TOTAL,"
        "QUERY.UNK,METRIC.Precision,METRIC.Recall,METRIC.F1_Score\n"
        "SNP,*,*,ALL,*,QUAL,*,80,90,5,0.2,0.3,0.24\n"
        "SNP,*,*,PASS,*,QUAL,*,80,90,5,0.9,0.8,0.85\n"
        "SNP,*,chrX_PAR,PASS,*,QUAL,*,20,20,0,0.8,0.7,0.75\n"
        "SNP,*,chrX_PAR,PASS,*,QUAL,30,20,20,0,1,0.2,0.33\n"
        "INDEL,*,chrX_PAR,PASS,*,QUAL,*,0,3,3,0.0,0.0,\n"
        "SNP,*,chrY_nonPAR,PASS,*,QUAL,*,0,2,0,0.0,0.0,\n"
        "INDEL,*,chrY_nonPAR,PASS,*,QUAL,*,4,0,0,0.0,0.0,\n",
        encoding="utf-8",
    )

    summarize(prefix, {"*": 200, "chrX_PAR": 50, "chrY_nonPAR": 40})

    with prefix.with_suffix(".metrics.tsv").open(encoding="utf-8") as stream:
        rows = list(csv.DictReader(stream, delimiter="\t"))
    assert [
        (
            row["Subset"],
            row["assessed_bp"],
            row["METRIC.Precision"],
            row["METRIC.Recall"],
        )
        for row in rows
    ] == [
        ("*", "200", "0.9", "0.8"),
        ("chrX_PAR", "50", "0.8", "0.7"),
        ("chrX_PAR", "50", "", ""),
        ("chrY_nonPAR", "40", "0.0", ""),
        ("chrY_nonPAR", "40", "", "0.0"),
    ]


@pytest.mark.skipif(
    not (shutil.which("bcftools") and shutil.which("samtools")),
    reason="bcftools and samtools required",
)
@pytest.mark.parametrize(("ref", "accepted"), [("Y", True), ("G", False)])
def test_score_accepts_iupac_truth_ref_but_not_a_mismatch(
    tmp_path: Path, ref: str, accepted: bool
) -> None:
    from scripts.giab_qualification import CONFIG, Asset, load_benchmark, score

    def asset(name: str, text: str | None = None) -> Asset:
        path = tmp_path / name
        if text is not None:
            path.write_text(text, encoding="utf-8")
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        return Asset(f"https://example.invalid/{name}", digest)

    # Like GRCh38 chrX:222582, where the reference base and the truth REF are both Y.
    fasta = asset("sample.fa", ">chrX\nACGTYACGTACGTACGTACG\n")
    subprocess.run(["samtools", "faidx", tmp_path / "sample.fa"], check=True)
    vcf = (
        "##fileformat=VCFv4.2\n##contig=<ID=chrX,length=20>\n"
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="genotype">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tHG002\n"
        f"chrX\t5\t.\t{ref}\tC\t.\t.\t.\tGT\t1\n"
        "chrX\t10\t.\tA\tT\t.\t.\t.\tGT\t1\n"
    )
    (tmp_path / "plain.vcf").write_text(vcf, encoding="utf-8")
    truth = tmp_path / "truth.vcf.gz"
    subprocess.run(
        ["bcftools", "view", "-Oz", "-o", truth, tmp_path / "plain.vcf"], check=True
    )
    subprocess.run(["bcftools", "index", "-t", truth], check=True)
    query = tmp_path / "query.vcf.gz"
    subprocess.run(
        ["bcftools", "view", "-t", "chrX:10", "-Oz", "-o", query, truth], check=True
    )
    subprocess.run(["bcftools", "index", "-t", query], check=True)
    happy = tmp_path / "hap.py"
    happy.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        "prefix = sys.argv[sys.argv.index('-o') + 1]\n"
        "open(prefix + '.extended.csv', 'w').write(\n"
        "    'Type,Subtype,Subset,Filter,Genotype,QQ,TRUTH.TOTAL,QUERY.TOTAL,QUERY.UNK\\n'\n"
        "    'SNP,*,*,PASS,*,*,1,1,0\\n')\n",
        encoding="utf-8",
    )
    happy.chmod(0o755)
    whole = asset("whole.bed", "chrX\t0\t20\n")
    config = tomllib.loads(CONFIG.read_text(encoding="utf-8"))
    benchmark = replace(
        load_benchmark(config, "xy-grch38"),
        reference=Asset("https://example.invalid/sample.fa.gz", ""),
        fasta_sha256=fasta.digest,
        fai_sha256=asset("sample.fa.fai").digest,
        vcf=asset("truth.vcf.gz"),
        index=asset("truth.vcf.gz.tbi"),
        bed=whole,
        tracks={
            name: whole if name in {"chrX_nonPAR", "difficult"} else asset("no.bed", "")
            for name in (
                "chrX_PAR",
                "chrX_nonPAR",
                "chrY_nonPAR",
                "difficult",
                "not_difficult",
            )
        },
    )
    plan = {
        "cache": str(tmp_path),
        "query": str(query),
        "regions": ["chrX:1-20"],
        "comparator": "hap.py",
        "happy": str(happy),
        "rtg": None,
        "threads": 1,
    }
    out = tmp_path / "out"
    out.mkdir()
    if accepted:
        score(benchmark, plan, out)
        assert (out / "happy.metrics.tsv").is_file()
    else:
        with pytest.raises(subprocess.CalledProcessError, match="norm"):
            score(benchmark, plan, out)


@pytest.mark.skipif(
    not (shutil.which("bcftools") and shutil.which("samtools")),
    reason="bcftools and samtools required",
)
@pytest.mark.parametrize(
    ("pos", "ref", "accepted"),
    [
        (4, "TY", True),  # the reference's own code
        (4, "ty", True),
        (6, "MC", True),  # M covers the reference A
        (3, "AY", False),  # the reference is GT: Y covers T, but A is wrong
        (6, "YC", False),  # Y does not cover the reference A
        (4, "TR", False),  # a different code
        (4, "TYN", False),  # N where the reference is A
        (19, "CGY", False),  # past the contig's end
    ],
)
def test_3076_ambiguous_ref_alleles_are_checked_against_the_reference(
    tmp_path: Path, pos: int, ref: str, accepted: bool
) -> None:
    from scripts.giab_qualification import check_ref_alleles

    fasta = tmp_path / "ref.fa"
    fasta.write_text(">chrX\nACGTYACGTACGTACGTACG\n", encoding="utf-8")
    subprocess.run(["samtools", "faidx", fasta], check=True)
    vcf = tmp_path / "calls.vcf"
    vcf.write_text(
        "##fileformat=VCFv4.2\n##contig=<ID=chrX,length=20>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        "chrX\t2\t.\tC\tT\t.\t.\t.\n"
        f"chrX\t{pos}\t.\t{ref}\tG\t.\t.\t.\n",
        encoding="utf-8",
    )
    if accepted:
        check_ref_alleles(vcf, fasta)
    else:
        with pytest.raises(ValueError, match=f"mismatch in .* at chrX:{pos}:"):
            check_ref_alleles(vcf, fasta)


@pytest.mark.skipif(not shutil.which("bcftools"), reason="bcftools required")
def test_vcfeval_tally_places_records_by_ploidy_region_and_type(tmp_path: Path) -> None:
    from scripts.giab_qualification import tally, vcfeval_rows

    header = (
        "##fileformat=VCFv4.2\n"
        '##FILTER=<ID=LowQual,Description="low">\n'
        "##contig=<ID=chrX,length=5000>\n"
        '##INFO=<ID=BASE,Number=1,Type=String,Description="status">\n'
        '##INFO=<ID=CALL,Number=1,Type=String,Description="status">\n'
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="genotype">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tHG002\n"
    )

    def vcf(name: str, field: str, rows: list[tuple[int, str, str, str, str]]) -> Path:
        path = tmp_path / name
        path.write_text(
            header
            + "".join(
                f"chrX\t{pos}\t.\t{ref}\t{alt}\t50\tPASS\t{field}={status}\tGT\t{gt}\n"
                for pos, ref, alt, status, gt in rows
            ),
            encoding="utf-8",
        )
        return path

    truth_vcf = vcf(
        "truth.vcf",
        "BASE",
        [
            (100, "A", "C", "TP", "0|1"),
            (101, "A", "AT", "FN", "1"),
            (150, "A", "C", "FN_CA", "1"),
            (160, "A", "ATTT", "IGN", "1"),
            (900, "A", "ATTT", "IGN", "1"),
        ],
    )
    query_vcf = vcf(
        "query.vcf",
        "CALL",
        [
            (100, "A", "C,AT", "TP", "0/1"),
            (120, "A", "C,AT", "FP", "2"),
            (150, "A", "C", "FP_CA", "0/1"),
            (170, "A", "C", "IGN", "0/0"),
            (900, "A", "C", "OUT", "1"),
        ],
    )
    # Position 100 is the last PAR base and 101 the first haploid one.
    strata = {"chrX_PAR": {"chrX": [(0, 100)]}, "chrX_nonPAR": {"chrX": [(100, 5000)]}}
    confidence = {"chrX": [(0, 200)]}
    truth = tally(truth_vcf, "BASE", strata, confidence)
    query = tally(query_vcf, "CALL", strata, confidence)

    assert truth["*/INDEL"] == {"FN": 1, "SKIPPED": 1}
    rows = {
        (row["Subset"], row["Type"]): row
        for row in vcfeval_rows(truth, query, ["*", *strata])
    }
    haploid = rows["chrX_nonPAR", "SNP"]
    assert (haploid["TRUTH.FN"], haploid["QUERY.FP"], haploid["FP.gt"]) == (1, 1, 1)
    assert (haploid["QUERY.TOTAL"], haploid["QUERY.UNK"]) == (2, 1)
    assert haploid["METRIC.F1_Score"] == "0.000000"
    assert rows["chrX_nonPAR", "INDEL"]["QUERY.FP"] == 1
    assert rows["chrX_PAR", "SNP"]["METRIC.F1_Score"] == "1.000000"
    assert rows["chrX_PAR", "INDEL"]["METRIC.Precision"] == ""
    assert rows["*", "SNP"]["METRIC.Recall"] == "0.500000"


@pytest.mark.parametrize(
    "contig",
    [
        "ID=chr1,assembly=hg38,length=100",
        'assembly="test,with,commas",length=100,ID=chr1',
    ],
)
def test_query_contig_fields_are_order_independent(monkeypatch, contig):
    from scripts import giab_qualification as giab

    header = f"##contig=<{contig}>\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tHG002\n"
    monkeypatch.setattr(giab.subprocess, "check_output", lambda *a, **k: header)
    giab.check_query(Path("query.vcf"), {"chr1": [(0, 10)]}, {"chr1": 100})
    with pytest.raises(ValueError, match="wrong reference length"):
        giab.check_query(Path("query.vcf"), {"chr1": [(0, 10)]}, {"chr1": 101})
    with pytest.raises(ValueError, match="absent"):
        giab.check_query(Path("query.vcf"), {"chr2": [(0, 10)]}, {"chr2": 100})
