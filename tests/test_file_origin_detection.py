"""Tests for conservative file_origin metadata extraction across BAM/CRAM, FASTQ, and VCF."""

from __future__ import annotations

import gzip
import json
import sys
import time
from pathlib import Path

import pytest

from tests.htslib_helpers import needs_tools
from wgsextract_cli import api
from wgsextract_cli.api import InspectParams
from wgsextract_cli.commands.inspect.cache import input_signature
from wgsextract_cli.commands.inspect.render import render_info
from wgsextract_cli.commands.inspect.runner import (
    BODY_SAMPLE_VERSION,
    _current_cached_metrics,
)
from wgsextract_cli.commands.inspect.unaligned import render_unaligned
from wgsextract_cli.core.alignment.metrics import determine_sequencer
from wgsextract_cli.core.file_origin import (
    extract_alignment_origin,
    extract_fastq_origin,
    extract_vcf_origin,
    lab_from_filename,
)
from wgsextract_cli.core.utils import run_command
from wgsextract_cli.core.vcf_header import attributes as vcf_attributes


def _trace_line_count(
    fn: object, *args: object, **kwargs: object
) -> tuple[int, object]:
    """Count Python bytecode line events deterministically (CPU-speed independent)."""
    assert callable(fn)
    lines = 0

    def tracer(_frame: object, event: str, _arg: object) -> object:
        nonlocal lines
        if event == "line":
            lines += 1
        return tracer

    previous_trace = sys.gettrace()
    sys.settrace(tracer)
    try:
        result = fn(*args, **kwargs)
    finally:
        sys.settrace(previous_trace)
    return lines, result


def test_vcf_header_attributes_and_flowcell_stay_linear_on_pathological_inputs() -> (
    None
):
    # P0 regression: malformed unclosed-quote VCF attribute line must stay O(N).
    malformed_small = (
        '##DRAGENCommandLine=<ID=dragen,Version="4.2.4",Broken="' + ("a" * 2_000) + ">"
    )
    malformed_large = (
        '##DRAGENCommandLine=<ID=dragen,Version="4.2.4",Broken="' + ("a" * 8_000) + ">"
    )
    steps_n, attrs_n = _trace_line_count(
        vcf_attributes, malformed_small[len("##DRAGENCommandLine=<") : -1]
    )
    steps_4n, attrs_4n = _trace_line_count(
        vcf_attributes, malformed_large[len("##DRAGENCommandLine=<") : -1]
    )
    origin = extract_vcf_origin(malformed_large)
    assert isinstance(attrs_n, dict) and isinstance(attrs_4n, dict)
    assert attrs_4n["ID"] == "dragen"
    assert attrs_4n["Version"] == '"4.2.4"'
    assert origin["caller"] == "DRAGEN 4.2.4"
    # O(N) scales ~4x from N to 4N; O(N^2) scales ~16x.
    assert steps_4n <= steps_n * 5, (
        f"VCF header parsing scaled super-linearly: N={steps_n}, 4N={steps_4n}"
    )

    # Also test escaped quotes and quoted commas in structured attributes.
    quoted = vcf_attributes(
        r'ID=HaplotypeCaller,Description="a, \"b\", c",Version="4.5.0.0"'
    )
    assert quoted["ID"] == "HaplotypeCaller"
    assert quoted["Description"] == r'"a, \"b\", c"'
    assert quoted["Version"] == '"4.5.0.0"'

    # Pathological QNAME with many hyphens/underscores must stay O(N), not O(N^2).
    qname_n = "HWI-" + ("A_B-" * 6_250) + "notaflowcell"
    qname_4n = "HWI-" + ("A_B-" * 25_000) + "notaflowcell"
    t0 = time.process_time()
    for _ in range(5):
        origin_n = extract_alignment_origin("", first_qname=qname_n)
    cpu_n = time.process_time() - t0
    t1 = time.process_time()
    for _ in range(5):
        origin_4n = extract_alignment_origin("", first_qname=qname_4n)
    cpu_4n = time.process_time() - t1
    assert "flowcell" not in origin_n
    assert "flowcell" not in origin_4n
    # Scaling check: O(N) is ~4x; O(N^2) is ~16x. Floor avoids divide-by-zero on fast CPUs.
    assert cpu_4n <= max(cpu_n * 10, 0.05), (
        f"QNAME flowcell parsing scaled super-linearly: N={cpu_n:.4f}s, 4N={cpu_4n:.4f}s"
    )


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


def test_alignment_origin_strict_provenance_no_sequencer_lab_promotion() -> None:
    header = "\n".join(
        [
            "@HD\tVN:1.6\tSO:coordinate",
            "@RG\tID:rg1\tSM:.\tCN:unknown\tPM:none\tPL:-\tPU:n/a\tDT:not-a-date",
            "@PG\tID:samtools\tPN:samtools\tVN:1.19",
            "@PG\tID:dragen\tPN:DRAGEN\tVN:4.2.4\tCL:dragen -f -r /ref",
        ]
    )
    # Generic SN instrument serial or sequencer provider note must NEVER become a lab
    # fact or leak parenthetical provider names into file_origin.machine.
    sn_qname = "SN123456:42:H7G2YDSX5:1:1101:1000:2000"
    sn_origin = extract_alignment_origin(
        header,
        first_qname=sn_qname,
        sequencer=determine_sequencer(sn_qname, header),
        filename="/data/plain_genome.bam",
    )
    assert "lab" not in sn_origin
    assert sn_origin["machine"] == "Illumina / Solexa"
    assert "FTDNA" not in str(sn_origin)
    assert sn_origin["machine_source"] == "read_name"
    assert sn_origin["platform"] == "Illumina"
    assert sn_origin["platform_source"] == "read_name"
    assert sn_origin["aligner"] == "DRAGEN 4.2.4"
    assert sn_origin["flowcell"] == "H7G2YDSX5"
    assert sn_origin["flowcell_source"] == "read_name"
    assert "run_date" not in sn_origin
    assert "sample_id" not in sn_origin

    dante_qname = "A00910:42:H7G2YDSX5:1:1101:1000:2000"
    dante_origin = extract_alignment_origin(
        header,
        first_qname=dante_qname,
        sequencer=determine_sequencer(dante_qname, header),
        filename="/data/plain_genome.bam",
    )
    assert "lab" not in dante_origin
    assert dante_origin["machine"] == "Illumina NovaSeq 6000"
    assert "Dante" not in str(dante_origin)
    assert dante_origin["machine_source"] == "read_name"

    # Header-derived PL:ONT must tag machine/platform as "header" EVEN WHEN
    # the QNAME happens to match an Illumina pattern (or is unrecognized).
    ont_header = "@HD\tVN:1.6\n@RG\tID:rg1\tSM:S1\tPL:ONT\n"
    for qname in ("unrecognized_read_001", "A00123:42:H7G2YDSX5:1:1101:1000:2000"):
        ont_seq = determine_sequencer(qname, ont_header)
        ont_origin = extract_alignment_origin(
            ont_header, first_qname=qname, sequencer=ont_seq
        )
        assert ont_origin["machine"] == "Oxford Nanopore"
        assert ont_origin["machine_source"] == "header"
        assert ont_origin["platform"] == "ONT"
        assert ont_origin["platform_source"] == "header"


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
        ("resequencing.com.bam", None),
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


def test_alignment_origin_aligner_skips_non_aligners_and_ambiguous_roles() -> None:
    header_non_aligner = "\n".join(
        [
            "@HD\tVN:1.6",
            "@PG\tID:samtools\tPN:samtools\tVN:1.19\tCL:samtools view --reference bwa-mem2.fa -b",
            "@PG\tID:bwa_index\tPN:bwa\tVN:0.7.17\tCL:bwa index ref.fa",
            "@PG\tID:dorado_bc\tPN:dorado\tVN:0.7.0\tCL:dorado basecaller sup.model pod5/",
            "@PG\tID:sentieon_dedup\tPN:sentieon\tVN:202308\tCL:sentieon driver -i bwa --algo Dedup",
            "@PG\tID:dragen_vc\tPN:dragen\tVN:4.2\tCL:dragen --enable-map-align=false --enable-variant-caller=true",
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

    header_dorado_align = "\n".join(
        [
            "@HD\tVN:1.6",
            "@PG\tID:dorado\tPN:dorado\tVN:0.7.2\tCL:dorado aligner ref.fa reads.bam",
        ]
    )
    assert extract_alignment_origin(header_dorado_align)["aligner"] == "Dorado 0.7.2"


def test_fastq_origin_extraction_and_platform_provenance() -> None:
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

    # Sequence/quality profile inference must tag platform_source="sequence", not "read_name".
    hifi_origin = extract_fastq_origin(
        "/data/hifi.fastq.gz",
        sequencer=None,
        platform="pacbio",
        platform_evidence="FASTQ HiFi quality and length profile",
        read_length=15_000.0,
        paired=False,
    )
    assert hifi_origin["platform"] == "PacBio"
    assert hifi_origin["platform_source"] == "sequence"
    assert hifi_origin["paired"] is False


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
                "##Clair3_version=1.0.8",
            ],
            "Clair3 1.0.8",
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


def test_vcf_origin_rejects_filtering_and_utility_headers_as_callers() -> None:
    utility_header = "\n".join(
        [
            "##fileformat=VCFv4.2",
            "##bcftools_viewVersion=1.19+htslib-1.19",
            "##bcftools_concatVersion=1.19+htslib-1.19",
            '##GATKCommandLine=<ID=VariantFiltration,Version="4.5.0.0">',
            '##INFO=<ID=NOTE,Number=1,Type=String,Description="Compared against Clair3 truthset">',
            "##commandline=bcftools view /data/Clair3/input.vcf",
            '##commandline="/opt/Clair3 tools/bcftools" view input.vcf',
            '##commandline="/opt/Clair3 tools/bcftools"',
            "##source=bcftools view 1.19",
        ]
    )
    origin = extract_vcf_origin(
        utility_header,
        sources=["bcftools view 1.19", "GATK VariantFiltration", "Clair3"],
    )
    assert "caller" not in origin
    # Direct Clair3 command invocation IS recognized.
    clair_cmd_origin = extract_vcf_origin(
        "##fileformat=VCFv4.2\n##commandline=bash /opt/bin/run_clair3.sh --bam_fn=a.bam\n"
    )
    assert clair_cmd_origin["caller"] == "Clair3"


def test_cli_renderers_prefer_header_file_origin_machine() -> None:
    aligned_data = {
        "filename": "ada.bam",
        "ref_model_str": "hs38DH",
        "avg_read_len": 150.0,
        "std_read_len": 0.0,
        "is_paired": True,
        "avg_insert_size": 310.0,
        "std_insert_size": 10.0,
        "sequencer": "MGI DNB T7 v2x",
        "file_origin": {
            "machine": "DNBSEQ-T7",
            "machine_source": "header",
            "lab": "BGI",
            "lab_source": "header",
            "aligner": "bwa-mem2 2.2.1",
        },
        "file_stats": {"sorted": True, "indexed": True, "size_gb": 12.0},
    }
    aligned_out = render_info(aligned_data, detailed=False)
    assert "DNBSEQ-T7" in aligned_out
    assert "MGI DNB T7 v2x" not in aligned_out
    assert "BGI" in aligned_out
    assert "bwa-mem2 2.2.1" in aligned_out

    unaligned_data = {
        **aligned_data,
        "file_stats": {
            "unaligned": True,
            "sorted": False,
            "indexed": False,
            "size_gb": 8.0,
        },
    }
    unaligned_out = render_unaligned(unaligned_data, detailed=False)
    assert "DNBSEQ-T7" in unaligned_out
    assert "MGI DNB T7 v2x" not in unaligned_out


@pytest.mark.parametrize("sampling_current", [False, True])
def test_cache_migration_requires_current_sampling_before_insert_upgrade(
    tmp_path: Path,
    sampling_current: bool,
) -> None:
    bam = tmp_path / "single_end.bam"
    bam.write_bytes(b"fake-bam-bytes")
    sig = input_signature(str(bam))
    cache_path = tmp_path / "single_end.bam.wgse_info.json"
    legacy_payload = {
        "input_signature": sig,
        "ref_model_str": "hs38DH",
        "avg_read_len": 150.0,
        "std_read_len": 5.0,
        "is_paired": False,
        "avg_insert_size": 0,
        "std_insert_size": 0,
        "first_qname": "A00123:8:H7G2YDSX5:1:1101:1000:2000",
        "alignment_health": {"map_quality": [60.0, 0.0]},
        "file_stats": {"sorted": True, "indexed": False, "size_gb": 0.1},
    }
    if sampling_current:
        legacy_payload["body_sample_version"] = BODY_SAMPLE_VERSION
    cache_path.write_text(json.dumps(legacy_payload), encoding="utf-8")

    data, _ = _current_cached_metrics(
        str(bam),
        "@HD\tVN:1.6\n@RG\tID:rg1\tSM:S1\tCN:BGI\n",
        None,
        "hs38DH",
        str(tmp_path),
        str(cache_path),
        sig,
        unaligned=False,
        save_upgrades=False,
    )
    if not sampling_current:
        assert data == {}
        return
    assert data["avg_insert_size"] == 150.0
    assert data["file_origin"]["insert_size"] == 150.0
    assert data["file_origin"]["lab"] == "BGI"


@needs_tools("samtools")
def test_end_to_end_bam_fast_info_populates_file_origin_with_zero_writes(
    tmp_path: Path,
) -> None:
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
    sam.unlink()
    before_entries = sorted(p.name for p in tmp_path.iterdir())

    result = api.inspect.inspect(InspectParams(input=bam, detailed=False, cache=False))
    # P1: read-only inspect (cache=False) MUST leave source folder untouched (zero NAS writes).
    assert sorted(p.name for p in tmp_path.iterdir()) == before_entries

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


def test_end_to_end_fastq_info_lone_r1_vs_single_end(tmp_path: Path) -> None:
    seq = "ACGT" * 37 + "AC"
    qual = "I" * len(seq)

    # Lone R1 without R2 MUST leave paired omitted (unknown), not single-end.
    lone_r1 = tmp_path / "Nebula_sample_R1.fastq.gz"
    lone_r1.write_bytes(
        gzip.compress(
            f"@E200012345L1C001R001000001/1\n{seq}\n+\n{qual}\n".encode(),
            compresslevel=1,
        )
    )
    r1_result = api.inspect.inspect(InspectParams(input=lone_r1))
    assert r1_result.details is not None
    assert r1_result.details["layout"] == "read 1 only (its R2 file is missing)"
    r1_origin = r1_result.details["file_origin"]
    assert isinstance(r1_origin, dict)
    assert r1_origin["lab"] == "Nebula Genomics"
    assert r1_origin["lab_source"] == "filename"
    assert r1_origin["machine"] == "MGI DNB T7 v2x"
    assert r1_origin["machine_source"] == "read_name"
    assert r1_origin["platform"] == "DNBSEQ"
    assert r1_origin["read_length"] == float(len(seq))
    assert "paired" not in r1_origin

    # Truly unmated single-end FASTQ reports paired=False.
    se_dir = tmp_path / "single"
    se_dir.mkdir()
    single = se_dir / "sample.fastq.gz"
    single.write_bytes(
        gzip.compress(
            f"@E200012345L1C001R001000001\n{seq}\n+\n{qual}\n".encode(),
            compresslevel=1,
        )
    )
    se_result = api.inspect.inspect(InspectParams(input=single))
    assert se_result.details is not None
    se_origin = se_result.details["file_origin"]
    assert isinstance(se_origin, dict)
    assert se_origin["paired"] is False


@needs_tools("bcftools")
def test_end_to_end_vcf_info_populates_file_origin(tmp_path: Path) -> None:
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
    result = api.inspect.inspect(InspectParams(input=vcf))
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

    # Incidental "Clair3" mention inside ##INFO must NOT be recorded in sources or file_origin.caller.
    incidental = tmp_path / "incidental.vcf"
    incidental.write_text(
        "\n".join(
            [
                "##fileformat=VCFv4.2",
                "##contig=<ID=chr1,length=248956422>",
                '##INFO=<ID=NOTE,Number=1,Type=String,Description="Compared against Clair3 truthset">',
                "##commandline=bcftools view /data/Clair3/input.vcf",
                '##commandline="/opt/Clair3 tools/bcftools" view input.vcf',
                '##commandline="/opt/Clair3 tools/bcftools"',
                "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tADA01",
                "chr1\t1000\t.\tA\tG\t50\tPASS\t.\tGT\t0/1",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    inc_result = api.inspect.inspect(InspectParams(input=incidental))
    assert inc_result.details is not None
    inc_sources = inc_result.details["sources"]
    assert isinstance(inc_sources, list)
    assert "Clair3" not in inc_sources
    inc_origin = inc_result.details["file_origin"]
    assert isinstance(inc_origin, dict)
    assert "caller" not in inc_origin


def test_single_end_casava_fastq_reports_paired_false_and_platform_fact_v5(
    tmp_path: Path,
) -> None:
    """Single-end Illumina FASTQ with CASAVA 1:N:0 header (no R1 token) reports paired=False,
    and platform FactSpec version is bumped to 5 so /1 /2 mate-suffixed read names refresh."""
    from wgsextract_cli import api
    from wgsextract_cli.api import InspectParams
    from wgsextract_cli.core.sample_facts import FACTS

    assert FACTS["platform"].version >= 5

    fq = tmp_path / "single_end_sample.fastq"
    fq.write_text(
        "@A00123:45:H2K3LDSX2:1:1101:1000:1000 1:N:0:ATCACG\n"
        + ("ACGT" * 25)
        + "\n+\n"
        + ("I" * 100)
        + "\n",
        encoding="utf-8",
    )
    res = api.inspect.inspect(InspectParams(input=fq))
    assert res.details is not None
    assert res.details["layout"] == "single-end"
    origin = res.details["file_origin"]
    assert isinstance(origin, dict)
    assert origin["paired"] is False
    assert origin["platform"] == "Illumina"

    # Two interleaved lane files (sample_L001.fastq + sample_L002.fastq, each starting
    # with a /1, /2 pair) must be recognized as paired, never single-end.
    lane_dir = tmp_path / "interleaved_lanes"
    lane_dir.mkdir()
    interleaved_reads = (
        "@A00123:45:H2K3LDSX2:1:1101:1000:1000/1\n"
        + ("ACGT" * 25)
        + "\n+\n"
        + ("I" * 100)
        + "\n"
        "@A00123:45:H2K3LDSX2:1:1101:1000:1000/2\n"
        + ("TGCA" * 25)
        + "\n+\n"
        + ("I" * 100)
        + "\n"
    )
    l1 = lane_dir / "sample_L001.fastq"
    l2 = lane_dir / "sample_L002.fastq"
    l1.write_text(interleaved_reads, encoding="utf-8")
    l2.write_text(interleaved_reads, encoding="utf-8")
    lane_res = api.inspect.inspect(InspectParams(input=l1))
    assert lane_res.details is not None
    assert lane_res.details["layout"] == "interleaved pairs"
    lane_origin = lane_res.details["file_origin"]
    assert isinstance(lane_origin, dict)
    assert lane_origin["paired"] is True

    # Mixed-interleaved multi-file set (one interleaved lane + one /2-only lane) must
    # stay unknown (omit paired) rather than reporting paired=True or paired=False.
    mixed_dir = tmp_path / "mixed_lanes"
    mixed_dir.mkdir()
    m1 = mixed_dir / "sample_L001.fastq"
    m2 = mixed_dir / "sample_L002.fastq"
    m1.write_text(interleaved_reads, encoding="utf-8")
    m2.write_text(
        "@A00123:45:H2K3LDSX2:1:1101:2000:2000/2\n"
        + ("TGCA" * 25)
        + "\n+\n"
        + ("I" * 100)
        + "\n",
        encoding="utf-8",
    )
    mixed_res = api.inspect.inspect(InspectParams(input=m1))
    assert mixed_res.details is not None
    mixed_origin = mixed_res.details["file_origin"]
    assert isinstance(mixed_origin, dict)
    assert "paired" not in mixed_origin


@pytest.mark.parametrize("raises", [False, True])
def test_trace_line_count_restores_existing_trace(raises):
    previous = sys.gettrace()

    def outer_trace(frame, event, arg):
        return outer_trace

    def counted():
        if raises:
            raise ValueError("counted failure")
        return 7

    sys.settrace(outer_trace)
    try:
        if raises:
            with pytest.raises(ValueError, match="counted failure"):
                _trace_line_count(counted)
        else:
            assert _trace_line_count(counted)[1] == 7
        assert sys.gettrace() is outer_trace
    finally:
        sys.settrace(previous)
