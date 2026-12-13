"""Tests for consensus FASTA extraction in ``core.raw.dfasta_evidence``."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.htslib_helpers import needs_htslib
from wgsextract_cli.core.fasta_index import build_fasta_indexes
from wgsextract_cli.core.raw._io import InsertionContig
from wgsextract_cli.core.raw.dfasta_evidence import (
    _apply_consensus_insertions,
    extract_dfasta_consensus_fasta,
)
from wgsextract_cli.core.raw.diploid_codes import (
    DIPLOID_FASTA_FORMAT_VERSION,
    encode_insertion_pair,
)
from wgsextract_cli.core.utils import run_command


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


def _write_consensus_test_dfna(path: Path) -> Path:
    """Write a plain ``.dfna`` with het, compound-het, and homozygous insertions."""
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
        f">chr1 [format={DIPLOID_FASTA_FORMAT_VERSION}] "
        f"[assembly_type=diploid] [name=SAMPLE1] [reference=GRCh38] [LN={len(seq)}]\n"
    )
    path.write_text(header + seq + "\n" + "".join(ins_lines), encoding="utf-8")
    return path


def _read_single_fasta(path: Path) -> tuple[str, str]:
    lines = path.read_text(encoding="utf-8").splitlines()
    return lines[0], "".join(lines[1:])


def test_extract_dfasta_consensus_fasta_skips_het_and_compound_het_insertions(
    tmp_path: Path,
) -> None:
    """Unindexed .dfna consensus extraction emits only homozygous insertions."""
    dfna = _write_consensus_test_dfna(tmp_path / "sample.dfna")
    out_fa = tmp_path / "consensus.fa"

    extracted = extract_dfasta_consensus_fasta(dfna, ["chr1"], out_fa)

    assert extracted == ["chr1"]
    header, seq = _read_single_fasta(out_fa)
    assert header == ">chr1"
    # Only the homozygous "AT" insertion after position 10 ('c') is emitted.
    assert seq == "ACGTACGTACATGT"


@needs_htslib
def test_extract_dfasta_consensus_fasta_indexed_skips_het_insertions(
    tmp_path: Path,
) -> None:
    """Indexed .dfna.gz consensus extraction emits only homozygous insertions."""
    plain = _write_consensus_test_dfna(tmp_path / "sample.dfna")
    dfna_gz = tmp_path / "sample.dfna.gz"
    with dfna_gz.open("wb") as dest:
        run_command(["bgzip", "-c", str(plain)], stdout=dest)
    plain.unlink()
    build_fasta_indexes(dfna_gz)

    out_fa = tmp_path / "consensus.fa"
    extracted = extract_dfasta_consensus_fasta(dfna_gz, ["chr1"], out_fa)

    assert extracted == ["chr1"]
    header, seq = _read_single_fasta(out_fa)
    assert header == ">chr1"
    assert seq == "ACGTACGTACATGT"
