"""Tests for Stage 7 of #2324: ``wgsextract raw phase`` (trio/duo Mendelian phasing)."""

from __future__ import annotations

import gzip
from pathlib import Path

import pytest

from tests.htslib_helpers import needs_htslib
from wgsextract_cli import api
from wgsextract_cli.core.fasta_index import build_fasta_indexes
from wgsextract_cli.core.raw.diploid_codes import DIPLOID_FASTA_FORMAT_VERSION
from wgsextract_cli.core.raw.reader import DiploidFastaReader
from wgsextract_cli.core.utils import run_command

pytestmark = needs_htslib


def _write_dfna(
    path: Path,
    contigs: dict[str, str],
    *,
    sample: str,
    reference: str = "GRCh38",
    insertions: list[tuple[str, int, str]] | None = None,
    compress: bool = True,
) -> Path:
    plain = path.with_suffix("") if compress and path.name.endswith(".gz") else path
    with plain.open("w", encoding="utf-8", newline="\n") as fh:
        for idx, (name, seq) in enumerate(contigs.items()):
            tags = [f"[LN={len(seq)}]"]
            if idx == 0:
                tags = [
                    f"[format={DIPLOID_FASTA_FORMAT_VERSION}]",
                    "[assembly_type=diploid]",
                    f"[name={sample}]",
                    f"[reference={reference}]",
                    *tags,
                ]
            fh.write(f">{name} {' '.join(tags)}\n")
            for start in range(0, len(seq), 80):
                fh.write(seq[start : start + 80] + "\n")
        for chrom, pos1, ins_seq in insertions or ():
            fh.write(
                f">{chrom}_{pos1} [anchor={chrom}:{pos1}] [LN={len(ins_seq)}]\n{ins_seq}\n"
            )
    if compress:
        with path.open("wb") as dest:
            run_command(["bgzip", "-c", str(plain)], stdout=dest)
        plain.unlink()
        build_fasta_indexes(path)
        return path
    build_fasta_indexes(plain)
    return plain


def _read_hfna(path: Path) -> dict[str, str]:
    opener = gzip.open if path.name.endswith(".gz") else open
    seqs: dict[str, list[str]] = {}
    cur: str | None = None
    with opener(path, "rt", encoding="utf-8") as fh:
        for line in fh:
            if line.startswith(">"):
                cur = line[1:].strip().split()[0]
                seqs[cur] = []
            elif cur is not None:
                seqs[cur].append(line.strip())
    return {k: "".join(v) for k, v in seqs.items()}


def test_raw_phase_full_trio_autosome_indels_and_sex_chromosomes(tmp_path: Path):
    """Full trio phases SNVs, het deletions, het insertions, chrM, chrY, and male chrX."""
    # chr1 length 20:
    # pos 1: hom A (M=A, F=A) -> mat=A, pat=A
    # pos 2: het R (A/G), M=A/A, F=G/G -> mat=A, pat=G (phased)
    # pos 3: het Y (C/T), M=T/T, F=C/T -> mat=T, pat=C (phased)
    # pos 4: het S (C/G), M=S, F=S -> double-het unphased (keeps 'S' in iupac mode)
    # pos 5: het B (-/A), M=A/A, F=-/- -> mat=A, pat=- (phased het deletion!)
    # pos 6: hom A, M=G/G, F=A/A -> Mendelian violation (mat=A, pat=A, viol+=1)
    # pos 7: unread N -> mat=N, pat=N
    # pos 8: lowercase 'a' het insertion (mat has TT, pat has none) -> mat='a'+chr1_8='TT', pat='A'
    # pos 9: lowercase 'c' hom insertion (both parents have GG) -> both 'c'+chr1_9='GG'
    # pos 10..20: hom A
    mom_c1 = list("A" * 20)
    dad_c1 = list("A" * 20)
    kid_c1 = list("A" * 20)

    mom_c1[1], dad_c1[1], kid_c1[1] = "A", "G", "R"
    mom_c1[2], dad_c1[2], kid_c1[2] = "T", "Y", "Y"
    mom_c1[3], dad_c1[3], kid_c1[3] = "S", "S", "S"
    mom_c1[4], dad_c1[4], kid_c1[4] = "A", "-", "B"
    mom_c1[5], dad_c1[5], kid_c1[5] = "G", "A", "A"
    kid_c1[6] = "N"
    mom_c1[7], dad_c1[7], kid_c1[7] = "a", "A", "a"
    mom_c1[8], dad_c1[8], kid_c1[8] = "c", "c", "c"

    # Sex chromosomes + mtDNA (proband is Male because chrY has 100% called bases):
    # chrX (length 40 -> nonpar is None so entire chrX treated as maternal_only for male!)
    # chrY (length 40 -> paternal_only: mat='N'*40, pat=kid_y)
    # chrM (length 40 -> maternal_only: mat=kid_mt, pat='N'*40)
    mom = _write_dfna(
        tmp_path / "mom.dfna.gz",
        {"chr1": "".join(mom_c1), "chrX": "C" * 40, "chrY": "N" * 40, "chrM": "T" * 40},
        sample="MOM",
        insertions=[("chr1", 8, "TT"), ("chr1", 9, "GG")],
    )
    dad = _write_dfna(
        tmp_path / "dad.dfna.gz",
        {"chr1": "".join(dad_c1), "chrX": "G" * 40, "chrY": "G" * 40, "chrM": "A" * 40},
        sample="DAD",
        insertions=[("chr1", 9, "GG")],
    )
    # Child has het insertion at chr1:8 encoded with BDHV code 'VV' (het 'TT' vs '')
    # and hom insertion at chr1:9 ('GG').
    kid = _write_dfna(
        tmp_path / "kid.dfna.gz",
        {"chr1": "".join(kid_c1), "chrX": "C" * 40, "chrY": "G" * 40, "chrM": "T" * 40},
        sample="KID",
        insertions=[("chr1", 8, "VV"), ("chr1", 9, "GG")],
    )

    res = api.raw.phase(
        api.RawPhaseParams(
            input=kid,
            mother=mom,
            father=dad,
            outdir=tmp_path / "out",
        )
    )
    assert res.metrics["het_total"] == 4
    assert res.metrics["het_phased"] == 3
    assert res.metrics["het_unphased"] == 1
    assert res.metrics["mendelian_violations"] == 1
    assert res.metrics["ins_phased"] == 1

    mat_path = tmp_path / "out/kid_maternal.hfna.gz"
    pat_path = tmp_path / "out/kid_paternal.hfna.gz"
    assert (
        mat_path.is_file()
        and Path(f"{mat_path}.fai").is_file()
        and Path(f"{mat_path}.gzi").is_file()
    )
    assert (
        pat_path.is_file()
        and Path(f"{pat_path}.fai").is_file()
        and Path(f"{pat_path}.gzi").is_file()
    )
    assert (tmp_path / "out/kid_phase.tsv").is_file()
    assert (tmp_path / "out/kid_phase.html").is_file()

    mat_seqs = _read_hfna(mat_path)
    pat_seqs = _read_hfna(pat_path)

    # Verify phased chr1 bases
    assert mat_seqs["chr1"][:9] == "AATSAANac"
    assert pat_seqs["chr1"][:9] == "AGCS-ANA" + "c"
    # Verify phased insertion contigs: maternal has chr1_8='TT' and chr1_9='GG', paternal has ONLY chr1_9='GG'!
    assert mat_seqs["chr1_8"] == "TT"
    assert "chr1_8" not in pat_seqs
    assert mat_seqs["chr1_9"] == "GG"
    assert pat_seqs["chr1_9"] == "GG"

    # Verify sex & mtDNA uniparental inheritance (male proband -> chrX maternal, chrY paternal, chrM maternal)
    assert mat_seqs["chrX"] == "C" * 40 and pat_seqs["chrX"] == "N" * 40
    assert mat_seqs["chrY"] == "N" * 40 and pat_seqs["chrY"] == "G" * 40
    assert mat_seqs["chrM"] == "T" * 40 and pat_seqs["chrM"] == "N" * 40

    # Verify haploid metadata headers via DiploidFastaReader
    with DiploidFastaReader(mat_path) as r:
        assert r.metadata["assembly_type"] == "haploid"
        assert r.metadata["haplotype"] == "maternal"
        assert r.metadata["proband"] == "KID"
        assert r.metadata["mother"] == "MOM"
        assert r.metadata["father"] == "DAD"


def test_raw_phase_duo_mother_only_and_unphased_n_masking(tmp_path: Path):
    """Duo phasing (mother-only) resolves het sites where mother is hom and masks double-het with --unphased n."""
    mom = _write_dfna(
        tmp_path / "mom.dfna",
        {"chr1": "AARGC"},
        sample="MOM",
        compress=False,
    )
    kid = _write_dfna(
        tmp_path / "kid.dfna",
        {"chr1": "ARRSK"},
        sample="KID",
        compress=False,
    )
    # pos 1: A vs A -> hom A/A
    # pos 2: R (A/G), mom=A/A -> mat=A, pat=G (phased!)
    # pos 3: R (A/G), mom=R (A/G), no dad -> unphased -> 'N' with --unphased n!
    # pos 4: S (C/G), mom=G/G -> mat=G, pat=C (phased!)
    # pos 5: K (G/T), mom=C/C -> Mendelian violation -> 'N' with --unphased n!
    res = api.raw.phase(
        api.RawPhaseParams(
            input=kid,
            mother=mom,
            unphased="n",
            compress=False,
            html=False,
            outdir=tmp_path / "duo_out",
        )
    )
    assert res.metrics["het_phased"] == 2
    assert res.metrics["het_unphased"] == 1
    assert res.metrics["mendelian_violations"] == 1
    assert not (tmp_path / "duo_out/kid_phase.html").exists()

    mat_seqs = _read_hfna(tmp_path / "duo_out/kid_maternal.hfna")
    pat_seqs = _read_hfna(tmp_path / "duo_out/kid_paternal.hfna")
    assert mat_seqs["chr1"] == "AANGN"
    assert pat_seqs["chr1"] == "AGNCN"


def test_raw_phase_requires_at_least_one_parent(tmp_path: Path):
    """raw phase rejects invocations with neither --mother nor --father."""
    kid = _write_dfna(
        tmp_path / "kid.dfna", {"chr1": "ACGT"}, sample="KID", compress=False
    )
    with pytest.raises(Exception, match="at least one parent"):
        api.RawPhaseParams(input=kid)
