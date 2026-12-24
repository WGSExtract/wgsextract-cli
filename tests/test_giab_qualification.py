"""Regression tests for the standalone GIAB qualification runner."""

import csv
import hashlib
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
