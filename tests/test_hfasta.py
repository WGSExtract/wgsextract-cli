"""Tests for #2779: guaranteed-haploid ``.hfna`` / ``.hfna.gz`` consensus format for chrM and chrY."""

from __future__ import annotations

import gzip
from pathlib import Path

import pytest

from tests.cli_helpers import run_wgsextract
from tests.htslib_helpers import bgzip_index, needs_htslib
from wgsextract_cli import api
from wgsextract_cli.api._specs.consensus import (
    ConsensusDfastaParams,
    ConsensusHfastaParams,
)
from wgsextract_cli.api._specs.inspect import InspectParams
from wgsextract_cli.core.input_kinds import detect_input_kind, input_kind
from wgsextract_cli.core.mygenomes.facts import file_facts
from wgsextract_cli.core.mygenomes.files import classify
from wgsextract_cli.core.raw.diploid_codes import HAPLOID_FASTA_FORMAT_VERSION
from wgsextract_cli.core.raw.reader import (
    DiploidFastaReader,
    is_dfasta_header,
    is_hfasta_header,
    is_hfasta_path,
)
from wgsextract_cli.core.result_files import file_kind as manifest_file_kind
from wgsextract_cli.core.utils import run_command
from wgsextract_cli.server.library import _kind as library_kind


def _write_ref(path: Path, contigs: dict[str, str]) -> Path:
    path.write_text(
        "".join(f">{name}\n{seq}\n" for name, seq in contigs.items()),
        encoding="ascii",
        newline="\n",
    )
    run_command(["samtools", "faidx", str(path)], capture_output=True)
    return path


def _write_gvcf(path: Path, body: str, contigs: dict[str, int]) -> Path:
    header = (
        "##fileformat=VCFv4.2\n"
        "##DeepVariant_version=1.6.1\n"
        "##GVCFBlock0-99=minGQ=0(inclusive),maxGQ=99(exclusive)\n"
        + "".join(f"##contig=<ID={c},length={n}>\n" for c, n in contigs.items())
        + '##INFO=<ID=END,Number=1,Type=Integer,Description="Block end">\n'
        '##ALT=<ID=NON_REF,Description="Any non-reference allele">\n'
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
        '##FORMAT=<ID=DP,Number=1,Type=Integer,Description="Depth">\n'
        '##FORMAT=<ID=MIN_DP,Number=1,Type=Integer,Description="Min block depth">\n'
        '##FORMAT=<ID=GQ,Number=1,Type=Integer,Description="Genotype quality">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tSampleA\n"
    )
    plain = path.with_suffix("")
    plain.write_text(header + body, encoding="utf-8", newline="\n")
    return Path(bgzip_index(plain, path))


def _write_bam(
    path: Path, contig: str, ref_seq: str, read_seq: str, cigar: str
) -> Path:
    sam = path.with_suffix(".sam")
    qual = "I" * len(read_seq)
    lines = [
        "@HD\tVN:1.6\tSO:coordinate",
        f"@SQ\tSN:{contig}\tLN:{len(ref_seq)}",
        "@RG\tID:1\tSM:MaleSample",
    ]
    for idx in range(12):
        flag = 0 if idx % 2 == 0 else 16
        lines.append(
            f"r{idx}\t{flag}\t{contig}\t1\t60\t{cigar}\t*\t0\t0\t{read_seq}\t{qual}\tRG:Z:1"
        )
    sam.write_text("\n".join(lines) + "\n", encoding="ascii", newline="\n")
    run_command(
        ["samtools", "view", "-b", "-o", str(path), str(sam)], capture_output=True
    )
    run_command(["samtools", "index", str(path)], capture_output=True)
    return path


@needs_htslib
def test_consensus_hfasta_chrm_from_gvcf_with_indels_and_inspect(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    chrm_ref = "GATCACAGGTCTATCACCCTATTAACCACT"  # 30 bp
    ref = _write_ref(tmp_path / "hs38_mt.fa", {"chrM": chrm_ref})
    # pos 1..24 ref block; pos 2 A->G (haploid 1); pos 5..7 ACA->A (2bp del);
    # pos 12 T->TGGG (3bp ins); pos 18 C->T diploid het 0/1; pos 25..30 uncalled (6 N).
    body = (
        "chrM\t1\t.\tG\t<NON_REF>\t50\tPASS\tEND=24\tGT:MIN_DP:GQ\t0/0:40:60\n"
        "chrM\t2\t.\tA\tG\t50\tPASS\t.\tGT:DP:GQ\t1:40:60\n"
        "chrM\t5\t.\tACA\tA\t50\tPASS\t.\tGT:DP:GQ\t1/1:40:60\n"
        "chrM\t12\t.\tT\tTGGG\t50\tPASS\t.\tGT:DP:GQ\t1:40:60\n"
        "chrM\t18\t.\tC\tT\t50\tPASS\t.\tGT:DP:GQ\t0/1:40:60\n"
    )
    gvcf = _write_gvcf(tmp_path / "ada.g.vcf.gz", body, {"chrM": len(chrm_ref)})

    out_dir = tmp_path / "out_n"
    res = api.consensus.hfasta(
        ConsensusHfastaParams(input=gvcf, target="mt", ref=ref, outdir=out_dir)
    )
    assert res.exit_code == 0
    hfna = out_dir / "ada_chrM.hfna.gz"
    assert hfna.is_file()
    assert Path(f"{hfna}.fai").is_file()
    assert Path(f"{hfna}.gzi").is_file()
    assert res.metrics["target"] == "mt"
    assert res.metrics["contig"] == "chrM"
    assert res.metrics["called_del_bases"] == 2
    assert res.metrics["insertion_contigs"] == 1
    assert res.metrics["het_sites_resolved"] == 1
    assert res.metrics["unread_bases"] == 7  # 6 uncalled tail + 1 masked het
    assert any(w.code == "haploid_het_calls_resolved" for w in res.warnings)

    with DiploidFastaReader(hfna) as reader:
        assert reader.indexed is True
        assert reader.metadata["format"] == HAPLOID_FASTA_FORMAT_VERSION
        assert reader.metadata["assembly_type"] == "haploid"
        assert reader.metadata["target"] == "chrM"
        assert reader.sample == "SampleA"
        sliced = reader.fetch_region("chrM", 1, len(chrm_ref), include_insertions=True)
        # No diploid IUPAC ambiguity codes anywhere in main sequence or insertion.
        assert not (set(sliced.sequence.upper()) & set("RYSWKMBDHV"))
        assert sliced.sequence[1] == "G"  # pos 2 SNV
        assert sliced.sequence[4:7] == "A--"  # pos 5..7 deletion
        assert sliced.sequence[11] == "t"  # pos 12 lowercase insertion anchor
        assert sliced.sequence[17] == "N"  # pos 18 diploid het masked to N
        assert sliced.sequence[24:] == "NNNNNN"
        assert 12 in sliced.insertions
        assert sliced.insertions[12].seq == "GGG"

    # Re-run with --het-policy alt -> pos 18 resolves to T without IUPAC ambiguity.
    out_alt = tmp_path / "out_alt"
    api.consensus.hfasta(
        ConsensusHfastaParams(
            input=gvcf, target="mt", ref=ref, outdir=out_alt, het_policy="alt"
        )
    )
    with DiploidFastaReader(out_alt / "ada_chrM.hfna.gz") as reader_alt:
        alt_seq = reader_alt.fetch_region("chrM", 1, len(chrm_ref)).sequence
        assert alt_seq[17] == "T"

    # Fast inspect on .hfna.gz
    fast = api.inspect.inspect(InspectParams(input=hfna, outdir=tmp_path / "fast"))
    assert fast.exit_code == 0
    assert fast.metrics["inspect_kind"] == "hfasta"
    assert fast.details is not None
    assert fast.details["haploid"] is True
    assert fast.details["assembly_type"] == "haploid"
    assert fast.details["target"] == "chrM"
    assert fast.details["contig_names"] == ["chrM"]
    assert fast.details["total_bases"] == len(chrm_ref)
    assert fast.details["index_state"] == "present"
    assert not (tmp_path / "fast" / "ada_chrM_hfasta_info.html").exists()

    # Detailed inspect + M5 verification + CLI text output
    det_dir = tmp_path / "det"
    capsys.readouterr()
    run_wgsextract(
        "inspect",
        "--input",
        str(hfna),
        "--detailed",
        "--verify-md5",
        "--ref",
        str(ref),
        "--outdir",
        str(det_dir),
    )
    cli_out = capsys.readouterr().out
    assert "HAPLOID CONSENSUS FASTA (.hfna) SUMMARY" in cli_out
    assert "Target:      chrM" in cli_out
    assert "Integrity:   OK (M5 verified)" in cli_out
    assert "Unread(N)" in cli_out
    html_report = det_dir / "ada_chrM_hfasta_info.html"
    assert html_report.is_file()
    assert "Haploid Consensus FASTA (.hfna) Summary" in html_report.read_text(
        encoding="utf-8"
    )


@needs_htslib
def test_consensus_hfasta_chry_from_bam_with_indels(tmp_path: Path) -> None:
    chry_ref = (
        "GATCACAGGTCTATCACCCTATTAACCACTCACGGGAGCTCTCCATGCATTTGGTATTTTCGTCTGGGGG"
        "GTGTGCACGCGATAGCATTGCGAGACGCTGGAGCCGGAGCACCCTATGTCGCAGTATCTGTCTTTGATTC"
        "CTGCCTCAT"
    )  # 149 bp
    ref = _write_ref(tmp_path / "hs38_y.fa", {"chrY": chry_ref})
    # pos 11 C->A, 3bp deletion at pos 31..33 (CAC), 3bp insertion ACG after pos 63, uncovered tail 104..149.
    read_seq = (
        chry_ref[:10]
        + "A"
        + chry_ref[11:30]
        + chry_ref[33:63]
        + "ACG"
        + chry_ref[63:103]
    )
    bam = _write_bam(tmp_path / "male.bam", "chrY", chry_ref, read_seq, "30M3D30M3I40M")

    out_dir = tmp_path / "y_out"
    res = api.consensus.hfasta(
        ConsensusHfastaParams(input=bam, target="y", ref=ref, outdir=out_dir)
    )
    assert res.exit_code == 0
    hfna = out_dir / "male_chrY.hfna.gz"
    assert hfna.is_file()
    assert Path(f"{hfna}.fai").is_file()
    assert Path(f"{hfna}.gzi").is_file()
    assert res.metrics["contig"] == "chrY"
    assert res.metrics["called_del_bases"] == 3
    assert res.metrics["insertion_contigs"] == 1
    unread = res.metrics["unread_bases"]
    assert isinstance(unread, int) and unread > 0

    with DiploidFastaReader(hfna) as reader:
        assert reader.metadata["target"] == "chrY"
        assert reader.metadata["caller"] == "bcftools"
        sliced = reader.fetch_region("chrY", 1, len(chry_ref), include_insertions=True)
        assert sliced.sequence[10] == "A"
        assert sliced.sequence[30:33] == "---"
        assert sliced.sequence[62].islower()
        assert 63 in sliced.insertions
        assert sliced.insertions[63].seq == "ACG"
        assert set(sliced.sequence[103:]) == {"N"}


@needs_htslib
def test_consensus_hfasta_female_chry_safeguard_and_warning(tmp_path: Path) -> None:
    # Female dFASTA: heterozygous non-PAR chrX + all-N chrY.
    x_seq = "ACGT" * 250
    x_seq = "R" + x_seq[1:500] + "Y" + x_seq[501:]
    y_seq = "N" * 500
    dfna = tmp_path / "female.dfna"
    dfna.write_text(
        f">chrX [LN={len(x_seq)}] [format=wgse-diploid-fasta/1] [assembly_type=diploid] [name=Jane] [reference=hs38]\n"
        f"{x_seq}\n"
        f">chrY [LN={len(y_seq)}]\n"
        f"{y_seq}\n",
        encoding="ascii",
        newline="\n",
    )
    run_command(["samtools", "faidx", str(dfna)], capture_output=True)

    out_dir = tmp_path / "female_y"
    res = api.consensus.hfasta(
        ConsensusHfastaParams(input=dfna, target="y", outdir=out_dir)
    )
    assert res.exit_code == 0
    assert res.metrics["called_bases"] == 0
    assert res.metrics["unread_bases"] == len(y_seq)
    warn_codes = {w.code for w in res.warnings}
    assert "chry_no_called_bases" in warn_codes
    with DiploidFastaReader(out_dir / "female_chrY.hfna.gz") as reader:
        assert reader.fetch_region("chrY", 1, len(y_seq)).sequence == "N" * len(y_seq)


@needs_htslib
def test_consensus_hfasta_from_dfasta_plain_no_compress(tmp_path: Path) -> None:
    chrm_ref = "GATCACAGGTCTATCACCCT"
    ref = _write_ref(tmp_path / "hs38.fa", {"chrM": chrm_ref})
    body = (
        "chrM\t1\t.\tG\t<NON_REF>\t50\tPASS\tEND=20\tGT:MIN_DP:GQ\t0/0:30:50\n"
        "chrM\t3\t.\tT\tC\t50\tPASS\t.\tGT:DP:GQ\t1/1:30:50\n"
        "chrM\t8\t.\tG\tGAA\t50\tPASS\t.\tGT:DP:GQ\t1/1:30:50\n"
    )
    gvcf = _write_gvcf(tmp_path / "s.g.vcf.gz", body, {"chrM": len(chrm_ref)})
    dfna_dir = tmp_path / "dfna"
    api.consensus.dfasta(ConsensusDfastaParams(input=gvcf, ref=ref, outdir=dfna_dir))

    hfna_dir = tmp_path / "hfna"
    res = api.consensus.hfasta(
        ConsensusHfastaParams(
            input=dfna_dir / "s.dfna.gz",
            target="mt",
            compress=False,
            outdir=hfna_dir,
        )
    )
    assert res.exit_code == 0
    plain = hfna_dir / "s_chrM.hfna"
    assert plain.is_file()
    assert Path(f"{plain}.fai").is_file()
    assert not Path(f"{plain}.gzi").exists()
    with DiploidFastaReader(plain) as reader:
        sliced = reader.fetch_region("chrM", 1, len(chrm_ref), include_insertions=True)
        assert sliced.sequence[2] == "C"
        assert sliced.sequence[7] == "g"
        assert sliced.insertions[8].seq == "AA"


def test_hfasta_recognition_and_strict_integrity_check(tmp_path: Path) -> None:
    hfna_gz = tmp_path / "sample_chrM.hfna.gz"
    header = f">chrM [LN=4] [format={HAPLOID_FASTA_FORMAT_VERSION}] [assembly_type=haploid] [target=chrM] [name=Ada] [reference=hs38]\n"
    hfna_gz.write_bytes(gzip.compress((header + "ARGT\n").encode("ascii"), mtime=0))

    assert is_hfasta_path(hfna_gz) is True
    assert is_hfasta_header(header) is True
    assert is_dfasta_header(header) is False
    # Phased .hfna header (wgse-diploid-fasta/1 + assembly_type=haploid) is also hFASTA!
    phased_hdr = ">chr1 [format=wgse-diploid-fasta/1] [assembly_type=haploid] [haplotype=maternal] [LN=4]"
    assert is_hfasta_header(phased_hdr) is True
    assert is_dfasta_header(phased_hdr) is False

    assert input_kind(hfna_gz) == "hfasta"
    assert detect_input_kind(hfna_gz) == "hfasta"
    assert library_kind(hfna_gz) == "hFASTA"
    assert manifest_file_kind(hfna_gz) == "fasta"
    assert classify(hfna_gz)[0] == "fasta"
    facts = file_facts(hfna_gz, "fasta")
    assert facts["build"] == "hg38"
    assert facts["samples"] == ["Ada"]
    assert facts["reference"] == "hs38"

    # Strict wgse-haploid-fasta/1 containing diploid ambiguity 'R' flags an integrity issue.
    det = api.inspect.inspect(InspectParams(input=hfna_gz, detailed=True, html=False))
    assert det.exit_code == 0
    assert det.metrics["inspect_kind"] == "hfasta"
    assert det.details is not None
    issues = det.details["integrity_issues"]
    assert isinstance(issues, list)
    assert any(isinstance(msg, str) and "diploid ambiguity" in msg for msg in issues)
