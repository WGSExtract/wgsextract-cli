"""Tests for #2779: guaranteed-haploid ``.cfa`` / ``.cfa.gz`` consensus format for chrM and chrY."""

from __future__ import annotations

import gzip
import hashlib
import io
from pathlib import Path

import pytest

from tests.cli_helpers import run_wgsextract
from tests.htslib_helpers import bgzip_index, needs_htslib
from wgsextract_cli import api
from wgsextract_cli.api._specs.consensus import (
    ConsensusCfastaParams,
    ConsensusHfastaParams,
)
from wgsextract_cli.api._specs.inspect import InspectParams
from wgsextract_cli.commands.consensus import hfasta as hfasta_cmd
from wgsextract_cli.core import sex_inference
from wgsextract_cli.core.atomic_output import publish_output_set
from wgsextract_cli.core.input_kinds import detect_input_kind, input_kind
from wgsextract_cli.core.mygenomes.facts import file_facts
from wgsextract_cli.core.mygenomes.files import classify
from wgsextract_cli.core.raw._io import detect_format_tags, query_vcf_records
from wgsextract_cli.core.raw.consensus_codes import HAPLOID_FASTA_FORMAT_VERSION
from wgsextract_cli.core.raw.gvcf_to_hfasta import (
    cfasta_to_haploid_fasta,
    gvcf_to_haploid_fasta,
)
from wgsextract_cli.core.raw.reader import (
    ConsensusFastaReader,
    is_cfasta_header,
    is_hfasta_header,
    is_hfasta_path,
)
from wgsextract_cli.core.result_files import file_kind as manifest_file_kind
from wgsextract_cli.core.utils import WGSExtractError, run_command, run_pipeline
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
def test_consensus_hfasta_missing_reference_explains_how_to_install(tmp_path: Path):
    bam = _write_bam(tmp_path / "sample.bam", "chrM", "ACTG", "ACTG", "4M")
    library = tmp_path / "reference library"
    library.mkdir()

    result = api.consensus.hfasta(
        ConsensusHfastaParams(input=bam, target="mt", ref=library),
        check=False,
    )

    assert result.exit_code == 3
    assert result.error is not None
    assert "wgsextract ref get <CODE> --ref " in result.error.message
    assert str(library) in result.error.message


@needs_htslib
def test_hfasta_from_cfasta_names_missing_reference_path(tmp_path: Path) -> None:
    cfa = tmp_path / "sample.cfa"
    cfa.write_text(
        ">chrM [LN=4] [format=wgse-diploid-fasta/1]\nACTG\n", encoding="ascii"
    )
    missing = tmp_path / "no such reference.fa"

    result = api.consensus.hfasta(
        ConsensusHfastaParams(input=cfa, target="mt", ref=missing), check=False
    )

    assert result.exit_code == 3
    assert result.error is not None
    assert f"Reference FASTA not found: {missing}" in result.error.message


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
    hfna = out_dir / "ada_chrM.cfa.gz"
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

    with ConsensusFastaReader(hfna) as reader:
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
    with ConsensusFastaReader(out_alt / "ada_chrM.cfa.gz") as reader_alt:
        alt_seq = reader_alt.fetch_region("chrM", 1, len(chrm_ref)).sequence
        assert alt_seq[17] == "T"

    # Fast inspect on haploid .cfa.gz
    fast = api.inspect.inspect(InspectParams(input=hfna, outdir=tmp_path / "fast"))
    assert fast.exit_code == 0
    assert fast.metrics["inspect_kind"] == "cfasta"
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
    assert "HAPLOID CONSENSUS FASTA (.cfa) SUMMARY" in cli_out
    assert "Target:      chrM" in cli_out
    assert "Integrity:   OK (M5 verified)" in cli_out
    assert "Unread(N)" in cli_out
    html_report = det_dir / "ada_chrM_hfasta_info.html"
    assert html_report.is_file()
    assert "Haploid Consensus FASTA (.cfa) Summary" in html_report.read_text(
        encoding="utf-8"
    )


@needs_htslib
@pytest.mark.parametrize(
    ("target", "fasta", "vcf", "ok"),
    [
        ("mt", "NC_012920.1", "J01415.2", True),
        ("mt", "NC_012920.1", "chrM", True),
        ("mt", "NC_012920.1", "CP068254.1", False),
        ("mt", "chrM", "CP068254.1", False),
        ("mt", "NC_012920.1", "NC_001807.4", False),
        ("y", "NC_000024.10", "NC_000024.9", False),
    ],
)
def test_hfasta_refuses_accessions_of_two_sequences(
    tmp_path: Path, target: str, fasta: str, vcf: str, ok: bool
) -> None:
    ref = _write_ref(tmp_path / "r.fa", {fasta: "GATCACAGGT"})
    body = f"{vcf}\t1\t.\tG\t<NON_REF>\t50\tPASS\tEND=10\tGT:MIN_DP:GQ\t0/0:40:60\n"
    gvcf = _write_gvcf(tmp_path / "s.g.vcf.gz", body, {vcf: 10})
    out = io.StringIO()
    if ok:
        stats = gvcf_to_haploid_fasta(str(gvcf), str(ref), out, target=target)
        assert stats.called_bases == 10
        return
    with pytest.raises(WGSExtractError, match="Reference mismatch"):
        gvcf_to_haploid_fasta(str(gvcf), str(ref), out, target=target)
    assert not out.getvalue()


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
    hfna = out_dir / "male_chrY.cfa.gz"
    assert hfna.is_file()
    assert Path(f"{hfna}.fai").is_file()
    assert Path(f"{hfna}.gzi").is_file()
    assert res.metrics["contig"] == "chrY"
    assert res.metrics["called_del_bases"] == 3
    assert res.metrics["insertion_contigs"] == 1
    unread = res.metrics["unread_bases"]
    assert isinstance(unread, int) and unread > 0

    with ConsensusFastaReader(hfna) as reader:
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
    # Female cFASTA: heterozygous non-PAR chrX + all-N chrY.
    x_seq = "ACGT" * 250
    x_seq = "R" + x_seq[1:500] + "Y" + x_seq[501:]
    y_seq = "N" * 500
    cfa = tmp_path / "female.cfa"
    cfa.write_text(
        f">chrX [LN={len(x_seq)}] [format=wgse-diploid-fasta/1] [assembly_type=diploid] [name=Jane] [reference=hs38]\n"
        f"{x_seq}\n"
        f">chrY [LN={len(y_seq)}]\n"
        f"{y_seq}\n",
        encoding="ascii",
        newline="\n",
    )
    run_command(["samtools", "faidx", str(cfa)], capture_output=True)

    out_dir = tmp_path / "female_y"
    res = api.consensus.hfasta(
        ConsensusHfastaParams(input=cfa, target="y", outdir=out_dir)
    )
    assert res.exit_code == 0
    assert res.metrics["called_bases"] == 0
    assert res.metrics["unread_bases"] == len(y_seq)
    warn_codes = {w.code for w in res.warnings}
    assert "chry_no_called_bases" in warn_codes
    with ConsensusFastaReader(out_dir / "female_chrY.cfa.gz") as reader:
        assert reader.fetch_region("chrY", 1, len(y_seq)).sequence == "N" * len(y_seq)


@needs_htslib
def test_consensus_hfasta_from_cfasta_plain_no_compress(tmp_path: Path) -> None:
    chrm_ref = "GATCACAGGTCTATCACCCT"
    ref = _write_ref(tmp_path / "hs38.fa", {"chrM": chrm_ref})
    body = (
        "chrM\t1\t.\tG\t<NON_REF>\t50\tPASS\tEND=20\tGT:MIN_DP:GQ\t0/0:30:50\n"
        "chrM\t3\t.\tT\tC\t50\tPASS\t.\tGT:DP:GQ\t1/1:30:50\n"
        "chrM\t8\t.\tG\tGAA\t50\tPASS\t.\tGT:DP:GQ\t1/1:30:50\n"
    )
    gvcf = _write_gvcf(tmp_path / "s.g.vcf.gz", body, {"chrM": len(chrm_ref)})
    cfa_dir = tmp_path / "cfa"
    api.consensus.cfasta(ConsensusCfastaParams(input=gvcf, ref=ref, outdir=cfa_dir))

    hfna_dir = tmp_path / "hfna"
    res = api.consensus.hfasta(
        ConsensusHfastaParams(
            input=cfa_dir / "s.cfa.gz",
            target="mt",
            compress=False,
            outdir=hfna_dir,
        )
    )
    assert res.exit_code == 0
    plain = hfna_dir / "s_chrM.cfa"
    assert plain.is_file()
    assert Path(f"{plain}.fai").is_file()
    assert not Path(f"{plain}.gzi").exists()
    with ConsensusFastaReader(plain) as reader:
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
    assert is_cfasta_header(header) is False
    # Phased .hfna header (wgse-diploid-fasta/1 + assembly_type=haploid) is also hFASTA!
    phased_hdr = ">chr1 [format=wgse-diploid-fasta/1] [assembly_type=haploid] [haplotype=maternal] [LN=4]"
    assert is_hfasta_header(phased_hdr) is True
    assert is_cfasta_header(phased_hdr) is False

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


@needs_htslib
def test_consensus_hfasta_refuses_reference_and_sidecar_overwrite(
    tmp_path: Path,
) -> None:
    chrm_ref = "GATCACAGGTCTATCACCCT"
    ref = _write_ref(tmp_path / "hs38_mt.fa", {"chrM": chrm_ref})
    ref_fai = Path(f"{ref}.fai")
    ref_dict = tmp_path / "hs38_mt.dict"
    ref_dict.write_text("@HD\tVN:1.6\n", encoding="ascii", newline="\n")
    orig_ref_bytes = ref.read_bytes()
    orig_fai_bytes = ref_fai.read_bytes()
    orig_dict_bytes = ref_dict.read_bytes()

    body = "chrM\t1\t.\tG\t<NON_REF>\t50\tPASS\tEND=20\tGT:MIN_DP:GQ\t0/0:30:50\n"
    gvcf = _write_gvcf(tmp_path / "s.g.vcf.gz", body, {"chrM": len(chrm_ref)})

    link_dir = tmp_path / "ref_dir_link"
    link_dir.symlink_to(tmp_path)
    aliased_ref = link_dir / ref.name

    for colliding_output in (ref, aliased_ref, ref_fai, ref_dict):
        res = api.consensus.hfasta(
            ConsensusHfastaParams(
                input=gvcf, target="mt", ref=ref, output=colliding_output
            ),
            check=False,
        )
        assert res.exit_code != 0
        assert res.error is not None
        assert "overwrite" in res.error.message.lower()

    assert ref.read_bytes() == orig_ref_bytes
    assert ref_fai.read_bytes() == orig_fai_bytes
    assert ref_dict.read_bytes() == orig_dict_bytes


@needs_htslib
def test_consensus_hfasta_conflicting_insertions_deterministic_both_orders(
    tmp_path: Path,
) -> None:
    chrm_ref = "GATCACAGGTCTATCACCCTATTAACCACT"  # 30 bp
    ref = _write_ref(tmp_path / "hs38_mt.fa", {"chrM": chrm_ref})
    base_block = "chrM\t1\t.\tG\t<NON_REF>\t50\tPASS\tEND=30\tGT:MIN_DP:GQ\t0/0:40:60\n"
    rec_a = "chrM\t12\t.\tT\tTAAA\t50\tPASS\t.\tGT:DP:GQ\t1:40:60\n"
    rec_b = "chrM\t12\t.\tT\tTCCC\t50\tPASS\t.\tGT:DP:GQ\t1:40:60\n"

    gvcf_ab = _write_gvcf(
        tmp_path / "ab.g.vcf.gz", base_block + rec_a + rec_b, {"chrM": len(chrm_ref)}
    )
    gvcf_ba = _write_gvcf(
        tmp_path / "ba.g.vcf.gz", base_block + rec_b + rec_a, {"chrM": len(chrm_ref)}
    )

    res_ab = api.consensus.hfasta(
        ConsensusHfastaParams(
            input=gvcf_ab, target="mt", ref=ref, outdir=tmp_path / "ab"
        )
    )
    res_ba = api.consensus.hfasta(
        ConsensusHfastaParams(
            input=gvcf_ba, target="mt", ref=ref, outdir=tmp_path / "ba"
        )
    )
    assert res_ab.exit_code == 0 and res_ba.exit_code == 0
    assert res_ab.metrics["conflicting_insertions"] == 1
    assert res_ba.metrics["conflicting_insertions"] == 1
    assert res_ab.metrics["insertion_contigs"] == 0
    assert res_ba.metrics["insertion_contigs"] == 0
    assert any(w.code == "conflicting_insertion_dropped" for w in res_ab.warnings)
    assert any(w.code == "conflicting_insertion_dropped" for w in res_ba.warnings)

    with (
        ConsensusFastaReader(tmp_path / "ab" / "ab_chrM.cfa.gz") as r_ab,
        ConsensusFastaReader(tmp_path / "ba" / "ba_chrM.cfa.gz") as r_ba,
    ):
        s_ab = r_ab.fetch_region("chrM", 1, len(chrm_ref), include_insertions=True)
        s_ba = r_ba.fetch_region("chrM", 1, len(chrm_ref), include_insertions=True)
        assert s_ab.sequence == s_ba.sequence
        assert s_ab.sequence[11] == "N"
        assert s_ab.insertions == {}
        assert s_ba.insertions == {}


@needs_htslib
def test_haploid_alt_rejects_wrong_reference_with_matching_length(
    tmp_path: Path,
) -> None:
    cfa = tmp_path / "sample.cfa"
    checksum = hashlib.md5(b"A").hexdigest().upper()
    cfa.write_text(
        f">chrM [format=wgse-consensus-fasta/1] [M5={checksum}]\nR\n",
        encoding="ascii",
    )
    ref = _write_ref(tmp_path / "ref.fa", {"chrM": "G"})
    result = io.StringIO()
    with pytest.raises(WGSExtractError, match="M5 mismatch"):
        cfasta_to_haploid_fasta(
            cfa, result, target="mt", ref_path=str(ref), het_policy="alt"
        )
    assert not result.getvalue()
    matching = _write_ref(tmp_path / "matching.fa", {"chrM": "A"})
    cfasta_to_haploid_fasta(
        cfa, result, target="mt", ref_path=str(matching), het_policy="alt"
    )
    assert result.getvalue().splitlines()[1] == "G"


@needs_htslib
def test_cfasta_to_haploid_fasta_bdhv_and_insertion_allele_metadata(
    tmp_path: Path,
) -> None:
    # Ref positions (1-based):
    # 1:A  2:C  3:C  4:A  5:A  6:C  7:A  8:G  9:T  10:G
    chrm_ref = "ACCAACAGTG"
    ref = _write_ref(tmp_path / "mt.fa", {"chrM": chrm_ref})

    # pos 1: 'B' (A/-) over ref A -> ALT must be '-'
    # pos 2: 'D' (C/-) over ref C -> ALT must be '-'
    # pos 3: 'B' (A/-) over ref C -> neither allele matches ref -> unresolved -> 'N'
    # pos 4: 'a' + ins RY with [alleles=AT,GC] -> must pick real source allele ('AT'), never fabricated 'AC'
    # pos 5: 'm' (A/C) + ins H with [anchor_alleles=A,CG] over ref A -> ALT is 'CG' ('c' + 'G')
    # pos 6: 'm' (A/C) + ins H with [anchor_alleles=AG,C] over ref C -> ALT is 'AG' ('a' + 'G')
    # pos 7: 'm' (A/C) + ins H with [anchor_alleles=AG,C] over ref A -> 1/2 must pick real source allele ('AG'), never fabricated 'CG'
    cfa = tmp_path / "het_indels.cfa"
    cfa.write_text(
        ">chrM [LN=10] [format=wgse-diploid-fasta/1] [assembly_type=diploid] [name=S1]\n"
        "BDBammmGTG\n"
        ">chrM_4 [LN=2] [anchor=chrM:4] [alleles=AT,GC]\n"
        "RY\n"
        ">chrM_5 [LN=1] [anchor=chrM:5] [anchor_alleles=A,CG]\n"
        "H\n"
        ">chrM_6 [LN=1] [anchor=chrM:6] [anchor_alleles=AG,C]\n"
        "H\n"
        ">chrM_7 [LN=1] [anchor=chrM:7] [anchor_alleles=AG,C]\n"
        "H\n",
        encoding="ascii",
        newline="\n",
    )
    run_command(["samtools", "faidx", str(cfa)], capture_output=True)

    # het_policy="alt" with reference FASTA
    alt_buf = io.StringIO()
    cfasta_to_haploid_fasta(
        cfa, alt_buf, target="mt", ref_path=str(ref), het_policy="alt"
    )
    alt_hfna = tmp_path / "alt.hfna"
    alt_hfna.write_text(alt_buf.getvalue(), encoding="ascii", newline="\n")
    run_command(["samtools", "faidx", str(alt_hfna)], capture_output=True)
    with ConsensusFastaReader(alt_hfna) as reader:
        sliced = reader.fetch_region("chrM", 1, len(chrm_ref), include_insertions=True)
        assert sliced.sequence[0] == "-"  # B over ref A -> deletion
        assert sliced.sequence[1] == "-"  # D over ref C -> deletion
        assert sliced.sequence[2] == "N"  # B over ref C -> unresolved ambiguity -> N
        assert sliced.sequence[3] == "a"
        assert sliced.insertions[4].seq in {"AT", "GC"}
        assert sliced.insertions[4].seq != "AC"
        assert sliced.sequence[4] == "c"
        assert sliced.insertions[5].seq == "G"  # anchor_alleles=A,CG over ref A -> CG
        assert sliced.sequence[5] == "a"
        assert sliced.insertions[6].seq == "G"  # anchor_alleles=AG,C over ref C -> AG
        # pos 7: anchor_alleles=AG,C over ref A must match an actual source allele (AG or C), never fabricated CG
        pos7_allele = sliced.sequence[6].upper() + (
            sliced.insertions[7].seq if 7 in sliced.insertions else ""
        )
        assert pos7_allele in {"AG", "C"}
        assert pos7_allele != "CG"

    # het_policy="alt" WITHOUT reference FASTA masks reference-dependent het calls to N
    noref_buf = io.StringIO()
    cfasta_to_haploid_fasta(
        cfa, noref_buf, target="mt", ref_path=None, het_policy="alt"
    )
    noref_hfna = tmp_path / "noref.hfna"
    noref_hfna.write_text(noref_buf.getvalue(), encoding="ascii", newline="\n")
    run_command(["samtools", "faidx", str(noref_hfna)], capture_output=True)
    with ConsensusFastaReader(noref_hfna) as reader:
        sliced_nr = reader.fetch_region(
            "chrM", 1, len(chrm_ref), include_insertions=True
        )
        assert sliced_nr.sequence[:3] == "NNN"
        assert sliced_nr.sequence[4:7] == "NNN"
        assert 5 not in sliced_nr.insertions
        assert 6 not in sliced_nr.insertions
        assert 7 not in sliced_nr.insertions

    # het_policy="n" masks all het sites including BDHV, alleles, and anchor_alleles
    n_buf = io.StringIO()
    cfasta_to_haploid_fasta(cfa, n_buf, target="mt", ref_path=str(ref), het_policy="n")
    n_hfna = tmp_path / "n.hfna"
    n_hfna.write_text(n_buf.getvalue(), encoding="ascii", newline="\n")
    run_command(["samtools", "faidx", str(n_hfna)], capture_output=True)
    with ConsensusFastaReader(n_hfna) as reader:
        sliced_n = reader.fetch_region(
            "chrM", 1, len(chrm_ref), include_insertions=True
        )
        assert sliced_n.sequence == "NNNNNNNGTG"
        assert sliced_n.insertions == {}


@needs_htslib
def test_consensus_hfasta_multisample_alignment_subsets_selected_sample(
    tmp_path: Path,
) -> None:
    chry_ref = (
        "GATCACAGGTCTATCACCCTATTAACCACTCACGGGAGCTCTCCATGCATTTGGTATTTTCGTCTGGGGG"
        "GTGTGCACGCGATAGCATTGCGAGACGCTGGAGCCGGAGCACCCTATGTCGCAGTATCTGTCTTTGATTC"
    )  # 140 bp
    ref = _write_ref(tmp_path / "hs38_y.fa", {"chrY": chry_ref})
    # SampleA has C->A at pos 11 (idx 10); SampleB has A->G at pos 21 (idx 20).
    seq_a = chry_ref[:10] + "A" + chry_ref[11:]
    seq_b = chry_ref[:20] + "G" + chry_ref[21:]
    qual = "I" * len(chry_ref)
    cigar = f"{len(chry_ref)}M"
    sam = tmp_path / "cohort.sam"
    lines = [
        "@HD\tVN:1.6\tSO:coordinate",
        f"@SQ\tSN:chrY\tLN:{len(chry_ref)}",
        "@RG\tID:rgA\tSM:SampleA",
        "@RG\tID:rgB\tSM:SampleB",
    ]
    for idx in range(12):
        flag = 0 if idx % 2 == 0 else 16
        lines.append(
            f"ra{idx}\t{flag}\tchrY\t1\t60\t{cigar}\t*\t0\t0\t{seq_a}\t{qual}\tRG:Z:rgA"
        )
        lines.append(
            f"rb{idx}\t{flag}\tchrY\t1\t60\t{cigar}\t*\t0\t0\t{seq_b}\t{qual}\tRG:Z:rgB"
        )
    sam.write_text("\n".join(lines) + "\n", encoding="ascii", newline="\n")
    bam = tmp_path / "cohort.bam"
    run_command(
        ["samtools", "view", "-b", "-o", str(bam), str(sam)], capture_output=True
    )
    run_command(["samtools", "index", str(bam)], capture_output=True)

    # Without --sample, ambiguous multi-sample BAM is rejected.
    ambig = api.consensus.hfasta(
        ConsensusHfastaParams(
            input=bam, target="y", ref=ref, outdir=tmp_path / "ambig"
        ),
        check=False,
    )
    assert ambig.exit_code != 0
    assert ambig.error is not None
    assert "--sample" in ambig.error.message

    # Selecting SampleA yields ONLY SampleA's allele at pos 11 and REF at pos 21.
    out_a = tmp_path / "out_a"
    res_a = api.consensus.hfasta(
        ConsensusHfastaParams(
            input=bam, target="y", ref=ref, sample="SampleA", outdir=out_a
        )
    )
    assert res_a.exit_code == 0
    assert res_a.metrics["sample"] == "SampleA"
    with ConsensusFastaReader(out_a / "cohort_chrY.cfa.gz") as reader_a:
        got_a = reader_a.fetch_region("chrY", 1, len(chry_ref)).sequence
        assert got_a[10] == "A"
        assert got_a[20] == chry_ref[20]

    # Selecting SampleB yields ONLY SampleB's allele at pos 21 and REF at pos 11.
    out_b = tmp_path / "out_b"
    res_b = api.consensus.hfasta(
        ConsensusHfastaParams(
            input=bam, target="y", ref=ref, sample="SampleB", outdir=out_b
        )
    )
    assert res_b.exit_code == 0
    assert res_b.metrics["sample"] == "SampleB"
    with ConsensusFastaReader(out_b / "cohort_chrY.cfa.gz") as reader_b:
        got_b = reader_b.fetch_region("chrY", 1, len(chry_ref)).sequence
        assert got_b[10] == chry_ref[10]
        assert got_b[20] == "G"


@needs_htslib
def test_query_vcf_records_rejects_multisample_without_sample(tmp_path: Path) -> None:
    vcf_plain = tmp_path / "two.vcf"
    vcf_plain.write_text(
        "##fileformat=VCFv4.2\n"
        "##contig=<ID=chrM,length=20>\n"
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS1\tS2\n"
        "chrM\t2\t.\tA\tG\t50\tPASS\t.\tGT\t0\t1\n",
        encoding="utf-8",
        newline="\n",
    )
    vcf_gz = Path(bgzip_index(vcf_plain, tmp_path / "two.vcf.gz"))
    tags = detect_format_tags(str(vcf_gz))
    with pytest.raises(WGSExtractError, match="Multi-sample VCF"):
        list(query_vcf_records(str(vcf_gz), None, tags))


@needs_htslib
def test_consensus_hfasta_multisample_vcf_warns_when_selected_sample_female(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    contig_len = 1000
    x_seq = "ACGT" * (contig_len // 4)
    y_seq = "TGCA" * (contig_len // 4)
    ref = _write_ref(tmp_path / "xy.fa", {"chrX": x_seq, "chrY": y_seq})
    monkeypatch.setitem(
        sex_inference._NONPAR,
        (contig_len, contig_len),
        ((0, contig_len), (0, contig_len)),
    )

    header = (
        "##fileformat=VCFv4.2\n"
        f"##contig=<ID=chrX,length={contig_len}>\n"
        f"##contig=<ID=chrY,length={contig_len}>\n"
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
        '##FORMAT=<ID=DP,Number=1,Type=Integer,Description="Depth">\n'
        '##FORMAT=<ID=GQ,Number=1,Type=Integer,Description="Genotype quality">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tMaleA\tFemaleB\n"
    )
    records: list[str] = []
    # 40 chrX sites across all 4 windows: MaleA hemizygous alt (1/1), FemaleB het (0/1).
    for pos in range(10, 990, 24):
        ref_b = x_seq[pos - 1]
        alt_b = "C" if ref_b != "C" else "G"
        records.append(
            f"chrX\t{pos}\t.\t{ref_b}\t{alt_b}\t60\tPASS\t.\tGT:DP:GQ\t1/1:35:60\t0/1:35:60\n"
        )
    # 32 chrY sites across all 4 windows: MaleA called alt (1/1), FemaleB missing (./.).
    for pos in range(10, 970, 30):
        ref_b = y_seq[pos - 1]
        alt_b = "A" if ref_b != "A" else "T"
        records.append(
            f"chrY\t{pos}\t.\t{ref_b}\t{alt_b}\t60\tPASS\t.\tGT:DP:GQ\t1/1:35:60\t./.:0:0\n"
        )
    plain = tmp_path / "cohort.vcf"
    plain.write_text(header + "".join(records), encoding="utf-8", newline="\n")
    cohort_vcf = Path(bgzip_index(plain, tmp_path / "cohort.vcf.gz"))

    res_female = api.consensus.hfasta(
        ConsensusHfastaParams(
            input=cohort_vcf,
            target="y",
            ref=ref,
            sample="FemaleB",
            outdir=tmp_path / "female_out",
        )
    )
    assert res_female.exit_code == 0
    female_warnings = [w for w in res_female.warnings if w.code == "sample_female"]
    assert len(female_warnings) == 1
    assert "FemaleB" in female_warnings[0].message
    assert ".wgse_hfasta_" not in female_warnings[0].message

    res_male = api.consensus.hfasta(
        ConsensusHfastaParams(
            input=cohort_vcf,
            target="y",
            ref=ref,
            sample="MaleA",
            outdir=tmp_path / "male_out",
        )
    )
    assert res_male.exit_code == 0
    assert not any(w.code == "sample_female" for w in res_male.warnings)


@needs_htslib
def test_hfasta_publication_outputs_orders_sidecars_before_primary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    staged = tmp_path / "staged" / "sample_chrM.hfna.gz"
    dest = tmp_path / "out" / "sample_chrM.hfna.gz"
    compressed_map = hfasta_cmd._hfasta_publication_outputs(staged, dest, compress=True)
    assert list(compressed_map.values()) == [
        Path(f"{dest}.fai"),
        Path(f"{dest}.gzi"),
        dest,
    ]
    plain_staged = tmp_path / "staged" / "sample_chrM.hfna"
    plain_dest = tmp_path / "out" / "sample_chrM.hfna"
    plain_map = hfasta_cmd._hfasta_publication_outputs(
        plain_staged, plain_dest, compress=False
    )
    assert list(plain_map.values()) == [Path(f"{plain_dest}.fai"), plain_dest]

    # Verify live run_hfasta passes sidecars first and primary FASTA last to publish_output_set.
    chrm_ref = "GATCACAGGTCTATCACCCT"
    ref = _write_ref(tmp_path / "mt.fa", {"chrM": chrm_ref})
    gvcf = _write_gvcf(
        tmp_path / "s.g.vcf.gz",
        "chrM\t1\t.\tG\t<NON_REF>\t50\tPASS\tEND=20\tGT:MIN_DP:GQ\t0/0:30:50\n",
        {"chrM": len(chrm_ref)},
    )
    published_orders: list[list[Path]] = []
    real_publish = publish_output_set

    def spy_publish(outputs: dict[Path, Path], **kwargs: object) -> None:
        published_orders.append(list(outputs.values()))
        real_publish(outputs, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(hfasta_cmd, "publish_output_set", spy_publish)
    out_dir = tmp_path / "live_out"
    res = api.consensus.hfasta(
        ConsensusHfastaParams(input=gvcf, target="mt", ref=ref, outdir=out_dir)
    )
    assert res.exit_code == 0
    expected_out = out_dir / "s_chrM.cfa.gz"
    assert published_orders == [
        [Path(f"{expected_out}.fai"), Path(f"{expected_out}.gzi"), expected_out]
    ]


@needs_htslib
def test_consensus_hfasta_refuses_replacement_suffix_index_overwrite_without_mkdir(
    tmp_path: Path,
) -> None:
    chry_ref = (
        "GATCACAGGTCTATCACCCTATTAACCACTCACGGGAGCTCTCCATGCATTTGGTATTTTCGTCTGGGGG"
        "GTGTGCACGCGATAGCATTGCGAGACGCTGGAGCCGGAGCACCCTATGTCGCAGTATCTGTCTTTGATTC"
    )
    ref = _write_ref(tmp_path / "hs38_y.fa", {"chrY": chry_ref})
    bam = _write_bam(
        tmp_path / "sample.bam", "chrY", chry_ref, chry_ref, f"{len(chry_ref)}M"
    )
    # Move appended .bam.bai to replacement-suffix sample.bai.
    sample_bai = tmp_path / "sample.bai"
    Path(f"{bam}.bai").rename(sample_bai)
    orig_bai_bytes = sample_bai.read_bytes()

    # Build a CRAM with replacement-suffix sample.crai.
    cram = tmp_path / "sample.cram"
    run_command(
        ["samtools", "view", "-C", "-T", str(ref), "-o", str(cram), str(bam)],
        capture_output=True,
    )
    sample_crai = tmp_path / "sample.crai"
    run_command(
        ["samtools", "index", str(cram), str(sample_crai)],
        capture_output=True,
    )
    orig_crai_bytes = sample_crai.read_bytes()

    # Direct run_hfasta with a nonexistent outdir must reject before mkdir.
    never_created_dir = tmp_path / "never_created_outdir"
    with pytest.raises(WGSExtractError, match="overwrite"):
        hfasta_cmd.run_hfasta(
            ConsensusHfastaParams(
                input=bam,
                target="y",
                ref=ref,
                outdir=never_created_dir,
                output=sample_bai,
            )
        )
    assert sample_bai.read_bytes() == orig_bai_bytes
    assert not never_created_dir.exists()

    res_bam = api.consensus.hfasta(
        ConsensusHfastaParams(
            input=bam,
            target="y",
            ref=ref,
            output=sample_bai,
        ),
        check=False,
    )
    assert res_bam.exit_code != 0
    assert res_bam.error is not None
    assert "overwrite" in res_bam.error.message.lower()
    assert sample_bai.read_bytes() == orig_bai_bytes

    res_cram = api.consensus.hfasta(
        ConsensusHfastaParams(
            input=cram,
            target="y",
            ref=ref,
            output=sample_crai,
        ),
        check=False,
    )
    assert res_cram.exit_code != 0
    assert res_cram.error is not None
    assert "overwrite" in res_cram.error.message.lower()
    assert sample_crai.read_bytes() == orig_crai_bytes


@needs_htslib
def test_consensus_hfasta_multisample_alignment_isolates_mpileup_from_high_depth_cohort(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    chry_ref = (
        "GATCACAGGTCTATCACCCTATTAACCACTCACGGGAGCTCTCCATGCATTTGGTATTTTCGTCTGGGGG"
        "GTGTGCACGCGATAGCATTGCGAGACGCTGGAGCCGGAGCACCCTATGTCGCAGTATCTGTCTTTGATTC"
    )  # 140 bp
    ref = _write_ref(tmp_path / "hs38_y.fa", {"chrY": chry_ref})
    # SampleA: pos 11 C->A and 3bp deletion at pos 31..33 (30M3D107M).
    seq_a = chry_ref[:10] + "A" + chry_ref[11:30] + chry_ref[33:]
    qual_a = "I" * len(seq_a)
    cigar_a = "30M3D107M"
    qual_b = "I" * len(chry_ref)
    cigar_b = f"{len(chry_ref)}M"

    # Solo BAM with only SampleA.
    solo_sam = tmp_path / "solo.sam"
    solo_lines = [
        "@HD\tVN:1.6\tSO:coordinate",
        f"@SQ\tSN:chrY\tLN:{len(chry_ref)}",
        "@RG\tID:rgA\tSM:SampleA",
    ]
    for idx in range(12):
        flag = 0 if idx % 2 == 0 else 16
        solo_lines.append(
            f"ra{idx}\t{flag}\tchrY\t1\t60\t{cigar_a}\t*\t0\t0\t{seq_a}\t{qual_a}\tRG:Z:rgA"
        )
    solo_sam.write_text("\n".join(solo_lines) + "\n", encoding="ascii", newline="\n")
    solo_bam = tmp_path / "solo.bam"
    run_command(
        ["samtools", "view", "-b", "-o", str(solo_bam), str(solo_sam)],
        capture_output=True,
    )
    run_command(["samtools", "index", str(solo_bam)], capture_output=True)

    # Cohort BAM: 300 reads of SampleB (exceeds bcftools mpileup default -d 250 cap)
    # placed before SampleA's 12 reads at the same coordinate.
    cohort_sam = tmp_path / "high_depth_cohort.sam"
    cohort_lines = [
        "@HD\tVN:1.6\tSO:coordinate",
        f"@SQ\tSN:chrY\tLN:{len(chry_ref)}",
        "@RG\tID:rgB\tSM:SampleB",
        "@RG\tID:rgA\tSM:SampleA",
    ]
    for idx in range(300):
        flag = 0 if idx % 2 == 0 else 16
        cohort_lines.append(
            f"rb{idx:03d}\t{flag}\tchrY\t1\t60\t{cigar_b}\t*\t0\t0\t{chry_ref}\t{qual_b}\tRG:Z:rgB"
        )
    for idx in range(12):
        flag = 0 if idx % 2 == 0 else 16
        cohort_lines.append(
            f"ra{idx:02d}\t{flag}\tchrY\t1\t60\t{cigar_a}\t*\t0\t0\t{seq_a}\t{qual_a}\tRG:Z:rgA"
        )
    cohort_sam.write_text(
        "\n".join(cohort_lines) + "\n", encoding="ascii", newline="\n"
    )
    cohort_bam = tmp_path / "high_depth_cohort.bam"
    run_command(
        ["samtools", "view", "-b", "-o", str(cohort_bam), str(cohort_sam)],
        capture_output=True,
    )
    run_command(["samtools", "index", str(cohort_bam)], capture_output=True)

    solo_dir = tmp_path / "solo_out"
    res_solo = api.consensus.hfasta(
        ConsensusHfastaParams(
            input=solo_bam, target="y", ref=ref, sample="SampleA", outdir=solo_dir
        )
    )
    assert res_solo.exit_code == 0

    mpileup_sample_filters: list[list[str]] = []
    real_run_pipeline = run_pipeline

    def spy_pipeline(commands: list[list[str]], **kwargs: object) -> object:
        mpileup_cmd = commands[0]
        if "--samples-file" in mpileup_cmd:
            idx = mpileup_cmd.index("--samples-file")
            sample_file = Path(mpileup_cmd[idx + 1])
            mpileup_sample_filters.append(
                sample_file.read_text(encoding="utf-8").splitlines()
            )
        else:
            mpileup_sample_filters.append([])
        return real_run_pipeline(commands, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(hfasta_cmd, "run_pipeline", spy_pipeline)
    cohort_dir = tmp_path / "cohort_out"
    res_cohort = api.consensus.hfasta(
        ConsensusHfastaParams(
            input=cohort_bam, target="y", ref=ref, sample="SampleA", outdir=cohort_dir
        )
    )
    assert res_cohort.exit_code == 0
    assert mpileup_sample_filters == [["SampleA"]]

    with (
        ConsensusFastaReader(solo_dir / "solo_chrY.cfa.gz") as r_solo,
        ConsensusFastaReader(cohort_dir / "high_depth_cohort_chrY.cfa.gz") as r_cohort,
    ):
        s_solo = r_solo.fetch_region("chrY", 1, len(chry_ref), include_insertions=True)
        s_cohort = r_cohort.fetch_region(
            "chrY", 1, len(chry_ref), include_insertions=True
        )
        assert s_cohort.sequence == s_solo.sequence
        assert s_cohort.insertions == s_solo.insertions
        assert s_cohort.sequence[10] == "A"
        assert s_cohort.sequence[30:33] == "---"
        assert res_cohort.metrics["called_bases"] == res_solo.metrics["called_bases"]
        assert (
            res_cohort.metrics["called_del_bases"]
            == res_solo.metrics["called_del_bases"]
        )


@pytest.mark.parametrize("compress", [False, True], ids=["plain", "gzip"])
@pytest.mark.parametrize(
    ("insertion", "expected_invalid_count"),
    [("RY", 2), ("BD", 2), ("AN", 1), ("A-", 1), ("ac", 2), ("A?", 1), ("AC", 0)],
)
def test_hfasta_inspect_checks_strict_insertion_alphabet(
    tmp_path: Path, compress: bool, insertion: str, expected_invalid_count: int
) -> None:
    text = (
        f">chrM [LN=4] [format={HAPLOID_FASTA_FORMAT_VERSION}] [assembly_type=haploid]\n"
        "AcGT\n"
        f">chrM_2 [LN=2] [anchor=chrM:2]\n{insertion[0]}\n{insertion[1]}\n"
    )
    hfna = tmp_path / ("sample.hfna.gz" if compress else "sample.hfna")
    if compress:
        hfna.write_bytes(gzip.compress(text.encode("ascii"), mtime=0))
    else:
        hfna.write_text(text, encoding="ascii")

    result = api.inspect.inspect(InspectParams(input=hfna, detailed=True, html=False))

    assert result.exit_code == 0
    assert result.details is not None
    issues = result.details["integrity_issues"]
    if expected_invalid_count == 0:
        assert issues == []
    else:
        assert issues == [
            f"Insertion contig 'chrM_2' has {expected_invalid_count:,} character(s) "
            f"other than uppercase ACGT in a {HAPLOID_FASTA_FORMAT_VERSION} file."
        ]
    assert result.details["insertion_contig_count"] == 1


@pytest.mark.parametrize(
    ("suffix", "assembly_type"), [("dfna", "diploid"), ("hfna", "haploid")]
)
def test_hfasta_inspect_preserves_legacy_diploid_insertion_encoding(
    tmp_path: Path, suffix: str, assembly_type: str
) -> None:
    fasta = tmp_path / f"sample.{suffix}"
    fasta.write_text(
        ">chrM [LN=4] [format=wgse-diploid-fasta/1] "
        f"[assembly_type={assembly_type}]\nAcGT\n"
        ">chrM_2 [LN=2] [anchor=chrM:2]\nRY\n",
        encoding="ascii",
    )

    result = api.inspect.inspect(InspectParams(input=fasta, detailed=True, html=False))

    assert result.exit_code == 0
    assert result.details is not None
    assert result.details["integrity_issues"] == []


def test_query_abort_kills_sigterm_ignoring_child(tmp_path, monkeypatch):
    import os
    import subprocess
    import sys
    import threading

    from wgsextract_cli.core.raw import _io
    from wgsextract_cli.core.utils import WGSExtractError

    if os.name == "nt":
        pytest.skip("POSIX signal behavior")
    finished = threading.Event()
    watchdog_fired = threading.Event()
    children = []
    threads = []

    def launch(command, **kwargs):
        proc = subprocess.Popen(
            [
                sys.executable,
                "-c",
                "import signal,sys; signal.signal(signal.SIGTERM, signal.SIG_IGN); print('1\\t1\\t1\\tA\\tG\\tPASS\\t0/0,1/1,\\t.\\t.\\t.', flush=True); sys.stdin.read()",
            ],
            stdin=subprocess.PIPE,
            **kwargs,
        )
        children.append(proc)

        def watchdog():
            if not finished.wait(5):
                watchdog_fired.set()
                proc.kill()

        thread = threading.Thread(target=watchdog)
        thread.start()
        threads.append(thread)
        return proc

    monkeypatch.setattr(_io, "popen", launch)
    try:
        with pytest.raises(WGSExtractError, match="Multi-sample"):
            list(query_vcf_records(str(tmp_path / "input.vcf"), None, set()))
        assert not watchdog_fired.is_set()
        assert children[0].poll() is not None
    finally:
        finished.set()
        for thread in threads:
            thread.join()
        for proc in children:
            if proc.poll() is None:
                proc.kill()
            proc.wait()
            if proc.stdin:
                proc.stdin.close()


def test_y_par_mask_intervals_and_unknown_ref_refusal() -> None:
    from wgsextract_cli.core.par_regions import (
        PAR_REGIONS,
        non_par_x_intervals_0based,
        y_par_mask_intervals_0based,
    )
    from wgsextract_cli.core.raw.gvcf_to_hfasta import _resolve_chry_par_masks

    # GRCh38 exact chrY length resolves both PAR1 and PAR2.
    hg38 = PAR_REGIONS["GRCh38"]
    assert y_par_mask_intervals_0based(hg38.y_length) == [
        (hg38.y_par1[0] - 1, hg38.y_par1[1]),
        (hg38.y_par2[0] - 1, hg38.y_par2[1]),
    ]

    # T2T-CHM13v2.0 unmasked chrY still gets PAR1 and PAR2 masked.
    t2t = PAR_REGIONS["T2T-CHM13v2.0"]
    assert y_par_mask_intervals_0based(t2t.y_length) == [
        (t2t.y_par1[0] - 1, t2t.y_par1[1]),
        (t2t.y_par2[0] - 1, t2t.y_par2[1]),
    ]

    # Human-scale chrY with unknown build is refused so PARs are never left unmasked.
    with pytest.raises(WGSExtractError, match="Cannot mask chrY PAR1/PAR2"):
        _resolve_chry_par_masks(55_000_000)

    # chrX non-PAR intervals exclude PAR1 and PAR2 for GRCh38 and T2T.
    assert non_par_x_intervals_0based(hg38.x_length) == [
        (0, hg38.x_par1[0] - 1),
        (hg38.x_par1[1], hg38.x_par2[0] - 1),
        (hg38.x_par2[1], hg38.x_length),
    ]
    assert non_par_x_intervals_0based(t2t.x_length) == [
        (t2t.x_par1[1], t2t.x_par2[0] - 1),
    ]


@needs_htslib
def test_chry_par_regions_masked_in_gvcf_and_cfasta_hfasta(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """chrY PAR1/PAR2 are always masked to N and insertions inside them dropped,
    even when the reference FASTA is unmasked (e.g. T2T-CHM13v2.0)."""
    from wgsextract_cli.core import par_regions

    # Patch PAR resolution on a compact 30 bp synthetic chrY: PAR1=[1..6], PAR2=[25..30].
    monkeypatch.setattr(
        par_regions,
        "y_par_mask_intervals_0based",
        lambda y_length, **_kw: [(0, 6), (24, 30)],
    )
    chry_ref = "ACGTACGTACGTACGTACGTACGTACGTAC"  # 30 bp, completely unmasked
    ref = _write_ref(tmp_path / "t2t_unmasked_y.fa", {"chrY": chry_ref})
    body = (
        "chrY\t1\t.\tA\t<NON_REF>\t50\tPASS\tEND=30\tGT:MIN_DP:GQ\t0/0:40:60\n"
        "chrY\t3\t.\tG\tGGG\t50\tPASS\t.\tGT:DP:GQ\t1:40:60\n"
        "chrY\t15\t.\tG\tT\t50\tPASS\t.\tGT:DP:GQ\t1:40:60\n"
        "chrY\t16\t.\tT\tTAA\t50\tPASS\t.\tGT:DP:GQ\t1:40:60\n"
        "chrY\t27\t.\tG\tA\t50\tPASS\t.\tGT:DP:GQ\t1:40:60\n"
    )
    gvcf = _write_gvcf(tmp_path / "t2t_male.g.vcf.gz", body, {"chrY": len(chry_ref)})

    out = io.StringIO()
    stats = gvcf_to_haploid_fasta(
        str(gvcf), str(ref), out, target="y", reference_code="T2Tv20"
    )
    cfa = tmp_path / "t2t_y.cfa"
    cfa.write_text(out.getvalue(), encoding="ascii", newline="\n")
    run_command(["samtools", "faidx", str(cfa)], capture_output=True)
    with ConsensusFastaReader(cfa) as reader:
        sliced = reader.fetch_region("chrY", 1, 30, include_insertions=True)
        # PAR1 (1..6) and PAR2 (25..30) must be all N; non-PAR (7..24) preserved!
        assert sliced.sequence[:6] == "NNNNNN"
        assert sliced.sequence[24:] == "NNNNNN"
        assert sliced.sequence[14] == "T"  # pos 15 SNV
        assert sliced.sequence[15] == "t"  # pos 16 insertion anchor
        assert 3 not in sliced.insertions  # insertion inside PAR1 dropped
        assert 16 in sliced.insertions and sliced.insertions[16].seq == "AA"
    assert stats.insertion_contigs == 1

    # Also verify cfasta_to_haploid_fasta masks PAR1/PAR2 even if source cFASTA had calls there.
    src_cfa = tmp_path / "unmasked_src.cfa"
    src_cfa.write_text(
        ">chrY [LN=30] [format=wgse-consensus-fasta/1] [reference=T2Tv20]\n"
        "ACgTACGTACGTACTtACGTACGTACGTAC\n"
        ">chrY_3 [LN=2] [anchor=chrY:3]\nGG\n"
        ">chrY_16 [LN=2] [anchor=chrY:16]\nAA\n",
        encoding="ascii",
        newline="\n",
    )
    run_command(["samtools", "faidx", str(src_cfa)], capture_output=True)
    out2 = io.StringIO()
    cfasta_to_haploid_fasta(src_cfa, out2, target="y", reference_code="T2Tv20")
    cfa2 = tmp_path / "t2t_y_from_cfa.cfa"
    cfa2.write_text(out2.getvalue(), encoding="ascii", newline="\n")
    run_command(["samtools", "faidx", str(cfa2)], capture_output=True)
    with ConsensusFastaReader(cfa2) as reader2:
        sliced2 = reader2.fetch_region("chrY", 1, 30, include_insertions=True)
        assert sliced2.sequence[:6] == "NNNNNN"
        assert sliced2.sequence[24:] == "NNNNNN"
        assert 3 not in sliced2.insertions
        assert 16 in sliced2.insertions and sliced2.insertions[16].seq == "AA"


@needs_htslib
def test_cfasta_ploidy_rules_y_mt_haploid_y_par_masked_x_par_diploid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In gvcf_to_consensus_fasta:
    - chrM and chrY are always haploid (het calls masked to N).
    - chrY PAR1/PAR2 are always masked to N.
    - chrX PAR1/PAR2 are always diploid (for both male and female).
    - chrX non-PAR is haploid for male samples, diploid for female samples.
    """
    from wgsextract_cli.core import par_regions
    from wgsextract_cli.core.raw import gvcf_to_fasta as cfa_mod
    from wgsextract_cli.core.raw.gvcf_to_fasta import gvcf_to_consensus_fasta

    # Synthetic PAR intervals on 20 bp chrX/chrY: PAR1=[1..4], non-PAR=[5..16], PAR2=[17..20].
    monkeypatch.setattr(
        par_regions,
        "y_par_mask_intervals_0based",
        lambda y_length, **_kw: [(0, 4), (16, 20)],
    )
    monkeypatch.setattr(
        cfa_mod,
        "non_par_x_intervals_0based",
        lambda x_length, **_kw: [(4, 16)],
    )

    seq20 = "ACGTACGTACGTACGTACGT"
    ref = _write_ref(
        tmp_path / "ref.fa",
        {"chrX": seq20, "chrY": seq20, "chrM": seq20},
    )
    body = (
        # chrX: het in PAR1 (pos 2 C->T), het in non-PAR (pos 10 C->T), het in PAR2 (pos 18 C->T)
        "chrX\t1\t.\tA\t<NON_REF>\t50\tPASS\tEND=20\tGT:MIN_DP:GQ\t0/0:40:60\n"
        "chrX\t2\t.\tC\tT\t50\tPASS\t.\tGT:DP:GQ\t0/1:40:60\n"
        "chrX\t10\t.\tC\tT\t50\tPASS\t.\tGT:DP:GQ\t0/1:40:60\n"
        "chrX\t18\t.\tC\tT\t50\tPASS\t.\tGT:DP:GQ\t0/1:40:60\n"
        # chrY: hom call in PAR1 (pos 2), het in non-PAR (pos 10), hom alt in non-PAR (pos 11)
        "chrY\t1\t.\tA\t<NON_REF>\t50\tPASS\tEND=20\tGT:MIN_DP:GQ\t0/0:40:60\n"
        "chrY\t2\t.\tC\tT\t50\tPASS\t.\tGT:DP:GQ\t1:40:60\n"
        "chrY\t10\t.\tC\tT\t50\tPASS\t.\tGT:DP:GQ\t0/1:40:60\n"
        "chrY\t11\t.\tG\tA\t50\tPASS\t.\tGT:DP:GQ\t1:40:60\n"
        # chrM: het call at pos 6 C->T, hom alt at pos 7 G->A
        "chrM\t1\t.\tA\t<NON_REF>\t50\tPASS\tEND=20\tGT:MIN_DP:GQ\t0/0:40:60\n"
        "chrM\t6\t.\tC\tT\t50\tPASS\t.\tGT:DP:GQ\t0/1:40:60\n"
        "chrM\t7\t.\tG\tA\t50\tPASS\t.\tGT:DP:GQ\t1:40:60\n"
    )
    gvcf = _write_gvcf(
        tmp_path / "sample.g.vcf.gz", body, {"chrX": 20, "chrY": 20, "chrM": 20}
    )

    # Male sample: chrX PAR1 & PAR2 stay diploid ('Y'), non-PAR chrX het masked to 'N';
    # chrY PAR1 & PAR2 masked to 'N', chrY & chrM het masked to 'N'.
    male_buf = io.StringIO()
    gvcf_to_consensus_fasta(str(gvcf), str(ref), male_buf, sample_sex="Male")
    male_cfa = tmp_path / "male.cfa"
    male_cfa.write_text(male_buf.getvalue(), encoding="ascii", newline="\n")
    run_command(["samtools", "faidx", str(male_cfa)], capture_output=True)
    with ConsensusFastaReader(male_cfa) as reader:
        x_seq = reader.fetch_region("chrX", 1, 20).sequence
        assert x_seq[1] == "Y"  # PAR1 diploid
        assert x_seq[9] == "N"  # Male non-PAR het masked (haploid)
        assert x_seq[17] == "Y"  # PAR2 diploid

        y_seq = reader.fetch_region("chrY", 1, 20).sequence
        assert y_seq[:4] == "NNNN"  # Y PAR1 masked
        assert y_seq[16:] == "NNNN"  # Y PAR2 masked
        assert y_seq[9] == "N"  # Y het masked (haploid)
        assert y_seq[10] == "A"  # Y hom/haploid alt preserved

        m_seq = reader.fetch_region("chrM", 1, 20).sequence
        assert m_seq[5] == "N"  # chrM het masked (haploid)
        assert m_seq[6] == "A"  # chrM hom/haploid alt preserved

    # Female sample: chrX is diploid everywhere (PAR1, non-PAR, PAR2); chrM still haploid.
    fem_buf = io.StringIO()
    gvcf_to_consensus_fasta(str(gvcf), str(ref), fem_buf, sample_sex="Female")
    fem_cfa = tmp_path / "female.cfa"
    fem_cfa.write_text(fem_buf.getvalue(), encoding="ascii", newline="\n")
    run_command(["samtools", "faidx", str(fem_cfa)], capture_output=True)
    with ConsensusFastaReader(fem_cfa) as reader:
        x_seq = reader.fetch_region("chrX", 1, 20).sequence
        assert x_seq[1] == "Y"  # PAR1 diploid
        assert x_seq[9] == "Y"  # Female non-PAR diploid
        assert x_seq[17] == "Y"  # PAR2 diploid

        m_seq = reader.fetch_region("chrM", 1, 20).sequence
        assert m_seq[5] == "N"  # chrM always haploid


@needs_htslib
def test_cfasta_het_symbolic_del_crossing_male_chrx_par_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A heterozygous symbolic <DEL> crossing the male chrX PAR1/non-PAR boundary
    must keep PAR1 bases diploid (B/D/H/V) and mask non-PAR bases to 'N'."""
    from wgsextract_cli.core.raw import gvcf_to_fasta as cfa_mod
    from wgsextract_cli.core.raw.gvcf_to_fasta import gvcf_to_consensus_fasta

    # PAR1=[1..4] (0-based 0..4), non-PAR=[5..10] (0-based 4..10).
    monkeypatch.setattr(
        cfa_mod,
        "non_par_x_intervals_0based",
        lambda x_length, **_kw: [(4, 10)],
    )
    ref = _write_ref(tmp_path / "x.fa", {"chrX": "ACGTACGTAC"})
    # Het <DEL> spanning pos 2..7 (0-based 1..7): pos 2 anchor C, pos 3..4 in PAR1 (G->H, T->V),
    # pos 5..7 in male non-PAR -> must be masked to 'N', not diploid B/D/H/V.
    body = (
        "chrX\t1\t.\tA\t<NON_REF>\t50\tPASS\tEND=10\tGT:MIN_DP:GQ\t0/0:40:60\n"
        "chrX\t2\t.\tC\t<DEL>\t50\tPASS\tEND=7\tGT:DP:GQ\t0/1:40:60\n"
    )
    gvcf = _write_gvcf(tmp_path / "x_del.g.vcf.gz", body, {"chrX": 10})
    out = io.StringIO()
    gvcf_to_consensus_fasta(str(gvcf), str(ref), out, sample_sex="Male")
    cfa = tmp_path / "x_del.cfa"
    cfa.write_text(out.getvalue(), encoding="ascii", newline="\n")
    run_command(["samtools", "faidx", str(cfa)], capture_output=True)
    with ConsensusFastaReader(cfa) as reader:
        seq = reader.fetch_region("chrX", 1, 10).sequence
        assert seq[0] == "A"
        assert seq[1] == "C"  # pos 2 anchor in PAR1
        assert seq[2] == "H"  # pos 3 (G/-) in PAR1 stays diploid
        assert seq[3] == "V"  # pos 4 (T/-) in PAR1 stays diploid
        assert seq[4:7] == "NNN"  # pos 5..7 in male non-PAR masked to N
        assert seq[7:] == "TAC"


@needs_htslib
def test_cfasta_haploid_overlap_and_boundary_n_par_mask_reapplication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify haploid het masking handles overlapping deletions/ref-blocks and
    reapplies chrY PAR masks after boundary-N insertion fill."""
    from wgsextract_cli.core import par_regions
    from wgsextract_cli.core.raw.gvcf_to_fasta import gvcf_to_consensus_fasta

    # chrY PAR2 starts at pos 7 (0-based 6..10); pos 6 is reference N immediately before PAR2.
    monkeypatch.setattr(
        par_regions,
        "y_par_mask_intervals_0based",
        lambda y_length, **_kw: [(6, 10)],
    )
    ref = _write_ref(
        tmp_path / "edge.fa",
        {"chrY": "ACGTANACGT", "chrM": "ACGTACGTAC"},
    )
    body = (
        # chrY: insertion anchored on ref N at pos 6 right before PAR2 (pos 7..10)
        "chrY\t1\t.\tA\t<NON_REF>\t50\tPASS\tEND=5\tGT:MIN_DP:GQ\t0/0:40:60\n"
        "chrY\t6\t.\tN\tNGGGG\t50\tPASS\t.\tGT:DP:GQ\t1:40:60\n"
        # chrM: hom deletion pos 2..5, overlapping het SNV at pos 4 -> pos 4 must be N;
        # het deletion pos 7..9 followed by overlapping ref block pos 8..10 -> pos 7..9 stay N.
        "chrM\t1\t.\tA\t<NON_REF>\t50\tPASS\tEND=10\tGT:MIN_DP:GQ\t0/0:40:60\n"
        "chrM\t2\t.\tCGTA\tC\t50\tPASS\t.\tGT:DP:GQ\t1:40:60\n"
        "chrM\t4\t.\tT\tA\t50\tPASS\t.\tGT:DP:GQ\t0/1:40:60\n"
        "chrM\t7\t.\tGTA\tG\t50\tPASS\t.\tGT:DP:GQ\t0/1:40:60\n"
        "chrM\t8\t.\tT\t<NON_REF>\t50\tPASS\tEND=10\tGT:MIN_DP:GQ\t0/0:40:60\n"
    )
    gvcf = _write_gvcf(tmp_path / "edge.g.vcf.gz", body, {"chrY": 10, "chrM": 10})
    out = io.StringIO()
    gvcf_to_consensus_fasta(str(gvcf), str(ref), out, sample_sex="Male")
    cfa = tmp_path / "edge.cfa"
    cfa.write_text(out.getvalue(), encoding="ascii", newline="\n")
    run_command(["samtools", "faidx", str(cfa)], capture_output=True)
    with ConsensusFastaReader(cfa) as reader:
        y_reg = reader.fetch_region("chrY", 1, 10, include_insertions=True)
        # PAR2 (pos 7..10) must stay all N and carry no insertion anchors inside PAR2.
        assert y_reg.sequence[6:10] == "NNNN"
        assert not any(pos1 >= 7 for pos1 in y_reg.insertions)

        m_seq = reader.fetch_region("chrM", 1, 10).sequence
        assert m_seq[3] == "N"  # pos 4 het SNV over hom deletion masked to N
        assert m_seq[6:9] == "NNN"  # pos 7..9 het deletion stays N despite ref block
        assert m_seq[9] == "C"  # pos 10 ref block preserved


@needs_htslib
def test_cfasta_haploid_het_drops_earlier_insertion_and_guards_boundary_n_ploidy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify earlier insertions cannot undo a haploid-het mask, and diploid
    boundary-N fill stops before entering a male chrX non-PAR haploid interval."""
    from wgsextract_cli.core.raw import gvcf_to_fasta as cfa_mod
    from wgsextract_cli.core.raw.gvcf_to_fasta import gvcf_to_consensus_fasta

    # chrX: PAR1=[1..4] (0-based 0..4), non-PAR=[5..10] (0-based 4..10).
    monkeypatch.setattr(
        cfa_mod,
        "non_par_x_intervals_0based",
        lambda x_length, **_kw: [(4, 10)],
    )
    ref = _write_ref(
        tmp_path / "edge2.fa",
        {"chrM": "ACGT", "chrX": "ACGNNNNTAC"},
    )
    body = (
        # chrM: hom ins at pos 2 followed by het SNV at pos 2 -> must remain ANGT with no insertion.
        "chrM\t1\t.\tA\t<NON_REF>\t50\tPASS\tEND=4\tGT:MIN_DP:GQ\t0/0:40:60\n"
        "chrM\t2\t.\tC\tCT\t50\tPASS\t.\tGT:DP:GQ\t1:40:60\n"
        "chrM\t2\t.\tC\tT\t50\tPASS\t.\tGT:DP:GQ\t0/1:40:60\n"
        # chrX: het insertion N->NAAA anchored at pos 4 (PAR1) right before non-PAR Ns at pos 5..7.
        "chrX\t1\t.\tA\t<NON_REF>\t50\tPASS\tEND=3\tGT:MIN_DP:GQ\t0/0:40:60\n"
        "chrX\t4\t.\tN\tNAAA\t50\tPASS\t.\tGT:DP:GQ\t0/1:40:60\n"
        "chrX\t8\t.\tT\t<NON_REF>\t50\tPASS\tEND=10\tGT:MIN_DP:GQ\t0/0:40:60\n"
    )
    gvcf = _write_gvcf(tmp_path / "edge2.g.vcf.gz", body, {"chrM": 4, "chrX": 10})
    out = io.StringIO()
    gvcf_to_consensus_fasta(str(gvcf), str(ref), out, sample_sex="Male")
    cfa = tmp_path / "edge2.cfa"
    cfa.write_text(out.getvalue(), encoding="ascii", newline="\n")
    run_command(["samtools", "faidx", str(cfa)], capture_output=True)
    with ConsensusFastaReader(cfa) as reader:
        m_reg = reader.fetch_region("chrM", 1, 4, include_insertions=True)
        assert m_reg.sequence == "ANGT"
        assert m_reg.insertions == {}

        x_reg = reader.fetch_region("chrX", 1, 10, include_insertions=True)
        # Pos 4 (in PAR1) may be filled with 'b' (anchoring remaining 'BB'),
        # while pos 5..7 (in male non-PAR) must remain 'NNN' (no diploid B codes).
        assert x_reg.sequence[4:7] == "NNN"
        assert 4 in x_reg.insertions and x_reg.insertions[4].seq == "BB"
