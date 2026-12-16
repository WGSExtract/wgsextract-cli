"""Tests for conservative file_origin metadata extraction across BAM/CRAM, FASTQ, and VCF."""

from __future__ import annotations

import gzip
from pathlib import Path

import pytest

from tests.htslib_helpers import needs_tools
from wgsextract_cli import api
from wgsextract_cli.api import FastqInfoParams, InfoParams, VcfInfoParams
from wgsextract_cli.core.alignment.metrics import determine_sequencer
from wgsextract_cli.core.file_origin import (
    extract_alignment_origin,
    extract_fastq_origin,
    extract_vcf_origin,
    lab_from_filename,
)
from wgsextract_cli.core.utils import run_command


def test_alignment_origin_parses_rg_and_pg_headers_with_header_source() -> None:
    header = "\n".join(
        [
            "@HD\tVN:1.6\tSO:coordinate",
            "@SQ\tSN:chr1\tLN:248956422",
            "@RG\tID:rg1\tSM:NA12878\tPL:DNBSEQ\tPM:DNBSEQ-T7\tCN:BGI\tPU:E200012345L1\tDT:2024-03-15T08:30:00Z",
            "@PG\tID:samtools\tPN:samtools\tVN:1.19\tCL:samtools sort",
            "@PG\tID:bwa-mem2\tPN:bwa-mem2\tVN:2.2.1\tCL:bwa-mem2 mem ref.fa r1.fq r2.fq",
            "@PG\tID:MarkDuplicates\tPN:picard\tVN:3.1.0\tCL:picard MarkDuplicates",
        ]
    )
    origin = extract_alignment_origin(
        header,
        first_qname="E200012345L1C001R001000001",
        sequencer="MGI DNB T7 v2x",
        filename="/data/DanteLabs_sample.cram",
        ref_model_str="hs38DH [1K38h] (Full), rCRS, 3366 SNs",
        avg_read_len=149.4,
        is_paired=True,
        avg_insert_size=311.2,
    )
    assert origin == {
        "lab": "BGI",
        "lab_source": "header",
        "machine": "DNBSEQ-T7",
        "machine_source": "header",
        "platform": "DNBSEQ",
        "platform_source": "header",
        "aligner": "bwa-mem2 2.2.1",
        "aligner_source": "header",
        "flowcell": "E200012345L1",
        "flowcell_source": "header",
        "run_date": "2024-03-15",
        "run_date_source": "header",
        "sample_id": "NA12878",
        "sample_id_source": "header",
        "reference": "hs38DH [1K38h] (Full), rCRS, 3366 SNs",
        "read_length": 149.4,
        "paired": True,
        "insert_size": 311.2,
    }


def test_alignment_origin_falls_back_to_read_name_and_ignores_placeholders() -> None:
    header = "\n".join(
        [
            "@HD\tVN:1.6\tSO:coordinate",
            "@RG\tID:rg1\tSM:.\tCN:unknown\tPM:none\tPL:-\tPU:n/a\tDT:not-a-date",
            "@PG\tID:samtools\tPN:samtools\tVN:1.19",
            "@PG\tID:dragen\tPN:DRAGEN\tVN:4.2.4\tCL:dragen -f -r /ref",
        ]
    )
    qname = "A00910:42:H7G2YDSX5:1:1101:1000:2000"
    seq = determine_sequencer(qname, header)
    origin = extract_alignment_origin(
        header,
        first_qname=qname,
        sequencer=seq,
        filename="/data/plain_genome.bam",
    )
    assert origin["lab"] == "Dante Labs"
    assert origin["lab_source"] == "read_name"
    assert origin["machine"] == "Illumina NS 6000 (Dante)"
    assert origin["machine_source"] == "read_name"
    assert origin["platform"] == "Illumina"
    assert origin["platform_source"] == "read_name"
    assert origin["aligner"] == "DRAGEN 4.2.4"
    assert origin["aligner_source"] == "header"
    assert origin["flowcell"] == "H7G2YDSX5"
    assert origin["flowcell_source"] == "read_name"
    assert "run_date" not in origin
    assert "sample_id" not in origin


@pytest.mark.parametrize(
    ("filename", "expected"),
    [
        ("Sequencing_com_sample.bam", "Sequencing.com"),
        ("sample.sequencing.com.cram", "Sequencing.com"),
        ("DanteLabs_12345.bam", "Dante Labs"),
        ("ada_Nebula_WGS.cram", "Nebula Genomics"),
        ("YSEQ_hg38.bam", "YSEQ"),
        ("FTDNA_BigY700.bam", "FTDNA"),
        ("23andMe_v5.vcf.gz", "23andMe"),
        ("AncestryDNA_imputed.vcf.gz", "AncestryDNA"),
        ("MyHeritage_sample.cram", "MyHeritage"),
        ("Novogene_R1.fastq.gz", "Novogene"),
        # Negative cases: never guess wildly from generic names or substrings
        ("sample_hg38.bam", None),
        ("abgix_genome.cram", None),
        ("nebular_study.bam", None),
        ("dantesque_calls.vcf.gz", None),
    ],
)
def test_lab_from_filename_matches_only_unambiguous_provider_tokens(
    filename: str, expected: str | None
) -> None:
    assert lab_from_filename(filename) == expected


def test_alignment_origin_aligner_skips_non_aligners_and_handles_sentieon() -> None:
    header_non_aligner = "\n".join(
        [
            "@HD\tVN:1.6",
            "@PG\tID:samtools\tPN:samtools\tVN:1.19\tCL:samtools view -b",
            "@PG\tID:sentieon_dedup\tPN:sentieon\tVN:202308\tCL:sentieon driver --algo Dedup",
        ]
    )
    assert "aligner" not in extract_alignment_origin(header_non_aligner)

    header_sentieon = "\n".join(
        [
            "@HD\tVN:1.6",
            "@PG\tID:bwa\tPN:sentieon\tVN:202308\tCL:sentieon bwa mem ref.fa r1.fq",
        ]
    )
    assert extract_alignment_origin(header_sentieon)["aligner"] == "Sentieon 202308"


def test_fastq_origin_extraction() -> None:
    origin = extract_fastq_origin(
        "/data/Nebula_R1.fastq.gz",
        sequencer="MGI DNB T7 v2x",
        platform=None,
        read_length=150.0,
        paired=True,
        runs=["E200099999"],
    )
    assert origin == {
        "lab": "Nebula Genomics",
        "lab_source": "filename",
        "machine": "MGI DNB T7 v2x",
        "machine_source": "read_name",
        "platform": "DNBSEQ",
        "platform_source": "read_name",
        "flowcell": "E200099999",
        "flowcell_source": "read_name",
        "read_length": 150.0,
        "paired": True,
    }


@pytest.mark.parametrize(
    ("header_lines", "expected_caller"),
    [
        (
            [
                "##fileformat=VCFv4.2",
                '##DRAGENCommandLine=<ID=dragen,Version="4.2.4",CommandLineOptions="--vc">',
            ],
            "DRAGEN 4.2.4",
        ),
        (
            [
                "##fileformat=VCFv4.2",
                "##DeepVariant_version=1.6.1",
            ],
            "DeepVariant 1.6.1",
        ),
        (
            [
                "##fileformat=VCFv4.2",
                '##GATKCommandLine=<ID=VariantFiltration,Version="4.5.0.0">',
                '##GATKCommandLine=<ID=HaplotypeCaller,Version="4.5.0.0">',
            ],
            "GATK HaplotypeCaller 4.5.0.0",
        ),
        (
            [
                "##fileformat=VCFv4.2",
                "##bcftools_viewVersion=1.19+htslib-1.19",
                "##bcftools_callVersion=1.19+htslib-1.19",
            ],
            "bcftools call 1.19",
        ),
        (
            [
                "##fileformat=VCFv4.2",
                "##source=Clair3 v1.0.8",
            ],
            "Clair3 1.0.8",
        ),
        (
            [
                "##fileformat=VCFv4.2",
                "##source=freeBayes v1.3.6",
            ],
            "freeBayes v1.3.6",
        ),
    ],
)
def test_vcf_origin_detects_callers_and_center(
    header_lines: list[str], expected_caller: str
) -> None:
    header = "\n".join([*header_lines, "##sequencing_center=Broad Institute"])
    origin = extract_vcf_origin(
        header,
        filename="DanteLabs_calls.vcf.gz",
        reference="GRCh38",
        build="GRCh38",
        samples=["SAMPLE1"],
    )
    assert origin["caller"] == expected_caller
    assert origin["caller_source"] == "header"
    assert origin["lab"] == "Broad Institute"
    assert origin["lab_source"] == "header"
    assert origin["reference"] == "GRCh38"
    assert origin["build"] == "GRCh38"
    assert origin["sample_count"] == 1
    assert origin["sample_id"] == "SAMPLE1"


def test_end_to_end_bam_fast_info_populates_file_origin(tmp_path: Path) -> None:
    needs_tools("samtools")
    sam = tmp_path / "sample.sam"
    bam = tmp_path / "sample.bam"
    seq = "A" * 150
    qual = "I" * 150
    sam.write_text(
        "\n".join(
            [
                "@HD\tVN:1.6\tSO:coordinate",
                "@SQ\tSN:chr1\tLN:248956422",
                "@RG\tID:rg1\tSM:ADA01\tPL:DNBSEQ\tPM:DNBSEQ-T7\tCN:Dante Labs\tPU:E200012345L1\tDT:2025-01-10",
                "@PG\tID:bwa-mem2\tPN:bwa-mem2\tVN:2.2.1\tCL:bwa-mem2 mem ref.fa r1.fq r2.fq",
                f"E200012345L1C001R001000001\t99\tchr1\t1000\t60\t150M\t=\t1160\t310\t{seq}\t{qual}\tRG:Z:rg1",
                f"E200012345L1C001R001000001\t147\tchr1\t1160\t60\t150M\t=\t1000\t-310\t{seq}\t{qual}\tRG:Z:rg1",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    run_command(["samtools", "view", "-bS", "-o", str(bam), str(sam)])

    result = api.info.info(InfoParams(input=bam, detailed=False, cache=False))
    assert result.details is not None
    origin = result.details["file_origin"]
    assert isinstance(origin, dict)
    assert origin["lab"] == "Dante Labs"
    assert origin["lab_source"] == "header"
    assert origin["machine"] == "DNBSEQ-T7"
    assert origin["machine_source"] == "header"
    assert origin["platform"] == "DNBSEQ"
    assert origin["platform_source"] == "header"
    assert origin["aligner"] == "bwa-mem2 2.2.1"
    assert origin["flowcell"] == "E200012345L1"
    assert origin["run_date"] == "2025-01-10"
    assert origin["sample_id"] == "ADA01"
    assert origin["read_length"] == 150.0
    assert origin["paired"] is True
    assert origin["insert_size"] == 310.0


def test_end_to_end_fastq_info_populates_file_origin(tmp_path: Path) -> None:
    fq = tmp_path / "Nebula_sample_R1.fastq.gz"
    seq = "ACGT" * 37 + "AC"
    qual = "I" * len(seq)
    fq.write_bytes(
        gzip.compress(
            f"@E200012345L1C001R001000001/1\n{seq}\n+\n{qual}\n".encode(),
            compresslevel=1,
        )
    )
    result = api.fastq.info(FastqInfoParams(input=fq))
    assert result.details is not None
    origin = result.details["file_origin"]
    assert isinstance(origin, dict)
    assert origin["lab"] == "Nebula Genomics"
    assert origin["lab_source"] == "filename"
    assert origin["machine"] == "MGI DNB T7 v2x"
    assert origin["machine_source"] == "read_name"
    assert origin["platform"] == "DNBSEQ"
    assert origin["read_length"] == float(len(seq))
    assert origin["paired"] is False


def test_end_to_end_vcf_info_populates_file_origin(tmp_path: Path) -> None:
    needs_tools("bcftools")
    vcf = tmp_path / "Sequencing_com_calls.vcf"
    vcf.write_text(
        "\n".join(
            [
                "##fileformat=VCFv4.2",
                "##contig=<ID=chr1,length=248956422>",
                '##DRAGENCommandLine=<ID=dragen,Version="4.2.4">',
                "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tADA01",
                "chr1\t1000\t.\tA\tG\t50\tPASS\t.\tGT\t0/1",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    result = api.vcf.info(VcfInfoParams(vcf_input=vcf))
    assert result.details is not None
    origin = result.details["file_origin"]
    assert isinstance(origin, dict)
    assert origin["caller"] == "DRAGEN 4.2.4"
    assert origin["caller_source"] == "header"
    assert origin["lab"] == "Sequencing.com"
    assert origin["lab_source"] == "filename"
    assert origin["sample_count"] == 1
    assert origin["sample_id"] == "ADA01"
    assert origin["build"] == "GRCh38"
