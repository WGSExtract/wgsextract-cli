"""Tests for consensus FASTA extraction in ``core.raw.cfasta_evidence``."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.htslib_helpers import needs_htslib
from wgsextract_cli.core.fasta_index import build_fasta_indexes
from wgsextract_cli.core.raw._io import InsertionContig
from wgsextract_cli.core.raw.cfasta_evidence import (
    _apply_consensus_insertions,
    extract_cfasta_consensus_fasta,
)
from wgsextract_cli.core.raw.consensus_codes import (
    CONSENSUS_FASTA_FORMAT_VERSION,
    encode_insertion_pair,
)
from wgsextract_cli.core.utils import WGSExtractError, run_command


@pytest.mark.parametrize(
    ("alleles", "expected"),
    [
        (("G", ""), "ACGT"),
        (("", "AT"), "ACGT"),
        (("A", "AT"), "ACGT"),
        (("AG", "GA"), "ACGT"),
        (("AT", "AT"), "ACATGT"),
        (("at", "AT"), "ACATGT"),
        (("", ""), "ACGT"),
    ],
)
def test_apply_consensus_insertions_explicit_alleles(
    alleles: tuple[str, str], expected: str
) -> None:
    """Explicit allele pairs emit an insertion only when homozygous."""
    encoded = encode_insertion_pair(*alleles)
    ins = InsertionContig(seq=encoded, alleles=alleles)
    assert _apply_consensus_insertions("AcGT", {2: ins}) == expected


@pytest.mark.parametrize(
    ("allele1", "allele2", "expected"),
    [
        ("G", "", "ACGT"),
        ("", "AT", "ACGT"),
        ("A", "AT", "ACGT"),
        ("AT", "GT", "ACGT"),
        ("AT", "AT", "ACATGT"),
    ],
)
def test_apply_consensus_insertions_decoded_seq(
    allele1: str, allele2: str, expected: str
) -> None:
    """Encoded insertion contigs emit an insertion only when homozygous."""
    encoded = encode_insertion_pair(allele1, allele2)
    ins = InsertionContig(seq=encoded)
    assert _apply_consensus_insertions("AcGT", {2: ins}) == expected


def test_deleted_anchor_emits_only_its_homozygous_insertion() -> None:
    assert _apply_consensus_insertions("A=C", {2: InsertionContig(seq="T")}) == "ATC"


def _write_consensus_test_cfa(path: Path) -> Path:
    """Write a plain ``.cfa`` with het, compound-het, and homozygous insertions."""
    # Anchor positions (1-based):
    #   2 ('c'): het ("G", "") -> encoded "H"
    #   4 ('t'): het ("", "AT") -> encoded "BV"
    #   6 ('c'): compound-het ("A", "AT") -> encoded "AV"
    #   8 ('t'): equal-length compound-het ("AG", "GA") -> encoded "RR" + [alleles=AG,GA]
    #  10 ('c'): homozygous ("AT", "AT") -> encoded "AT"
    seq = "AcGtAcGtAcGT"
    ins_lines = [
        f">chr1_2 [anchor=chr1:2] [LN=1]\n{encode_insertion_pair('G', '')}\n",
        f">chr1_4 [anchor=chr1:4] [LN=2]\n{encode_insertion_pair('', 'AT')}\n",
        f">chr1_6 [anchor=chr1:6] [LN=2]\n{encode_insertion_pair('A', 'AT')}\n",
        f">chr1_8 [anchor=chr1:8] [LN=2] [alleles=AG,GA]\n"
        f"{encode_insertion_pair('AG', 'GA')}\n",
        f">chr1_10 [anchor=chr1:10] [LN=2]\n{encode_insertion_pair('AT', 'AT')}\n",
    ]
    header = (
        f">chr1 [format={CONSENSUS_FASTA_FORMAT_VERSION}] "
        f"[assembly_type=diploid] [name=SAMPLE1] [reference=GRCh38] [LN={len(seq)}]\n"
    )
    path.write_text(header + seq + "\n" + "".join(ins_lines), encoding="utf-8")
    return path


def _read_single_fasta(path: Path) -> tuple[str, str]:
    lines = path.read_text(encoding="utf-8").splitlines()
    return lines[0], "".join(lines[1:])


def test_extract_cfasta_consensus_fasta_skips_het_and_compound_het_insertions(
    tmp_path: Path,
) -> None:
    """Unindexed .cfa consensus extraction emits only homozygous insertions."""
    cfa = _write_consensus_test_cfa(tmp_path / "sample.cfa")
    out_fa = tmp_path / "consensus.fa"

    extracted = extract_cfasta_consensus_fasta(cfa, ["chr1"], out_fa)

    assert extracted == ["chr1"]
    header, seq = _read_single_fasta(out_fa)
    assert header == ">chr1"
    # Only the homozygous "AT" insertion after position 10 ('c') is emitted.
    assert seq == "ACGTACGTACATGT"


def test_missing_consensus_contig_preserves_previous_fasta(tmp_path: Path) -> None:
    cfa = _write_consensus_test_cfa(tmp_path / "sample.cfa")
    output = tmp_path / "mt.fa"
    output.write_bytes(b">MT\nATC\n")
    with pytest.raises(WGSExtractError, match="none of the requested contigs"):
        extract_cfasta_consensus_fasta(cfa, ["MT"], output)
    assert output.read_bytes() == b">MT\nATC\n"


@needs_htslib
def test_extract_cfasta_consensus_fasta_indexed_skips_het_insertions(
    tmp_path: Path,
) -> None:
    """Indexed .cfa.gz consensus extraction emits only homozygous insertions."""
    plain = _write_consensus_test_cfa(tmp_path / "sample.cfa")
    cfa_gz = tmp_path / "sample.cfa.gz"
    with cfa_gz.open("wb") as dest:
        run_command(["bgzip", "-c", str(plain)], stdout=dest)
    plain.unlink()
    build_fasta_indexes(cfa_gz)

    out_fa = tmp_path / "consensus.fa"
    extracted = extract_cfasta_consensus_fasta(cfa_gz, ["chr1"], out_fa)

    assert extracted == ["chr1"]
    header, seq = _read_single_fasta(out_fa)
    assert header == ">chr1"
    assert seq == "ACGTACGTACATGT"
