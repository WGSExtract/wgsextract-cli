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
from wgsextract_cli.main import main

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
    assert res.metrics["het_unphased"] == 2
    assert res.metrics["mendelian_violations"] == 1
    assert not (tmp_path / "duo_out/kid_phase.html").exists()

    mat_seqs = _read_hfna(tmp_path / "duo_out/kid_maternal.hfna")
    pat_seqs = _read_hfna(tmp_path / "duo_out/kid_paternal.hfna")
    assert mat_seqs["chr1"] == "AANGN"
    assert pat_seqs["chr1"] == "AGNCN"


@pytest.mark.parametrize("compress", [True, False])
def test_raw_phase_indexes_outputs_under_parent_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, compress: bool
) -> None:
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    kid = _write_dfna(work / "kid.dfna", {"chr1": "AR"}, sample="KID", compress=False)
    mom = _write_dfna(work / "mom.dfna", {"chr1": "AA"}, sample="MOM", compress=False)

    main(
        [
            "raw", "phase", "--input", str(kid), "--mother", str(mom),
            "--outdir", "../results", "--no-html", "--threads", "1",
            "--compress" if compress else "--no-compress",
        ]
    )  # fmt: skip

    suffix = ".hfna.gz" if compress else ".hfna"
    for label, sequence in (("maternal", "AA"), ("paternal", "AG")):
        fasta = tmp_path / "results" / f"kid_{label}{suffix}"
        assert _read_hfna(fasta) == {"chr1": sequence}
        assert Path(f"{fasta}.fai").read_text(encoding="utf-8").startswith("chr1\t2\t")
        if compress:
            assert Path(f"{fasta}.gzi").is_file()


def test_raw_phase_requires_at_least_one_parent(tmp_path: Path):
    """raw phase rejects invocations with neither --mother nor --father."""
    kid = _write_dfna(
        tmp_path / "kid.dfna", {"chr1": "ACGT"}, sample="KID", compress=False
    )
    with pytest.raises(Exception, match="at least one parent"):
        api.RawPhaseParams(input=kid)


def test_raw_phase_review_regressions(tmp_path: Path):
    """Regressions for anchor_alleles composite phasing, missing parent ins, uniparental het, build/length validation."""
    from wgsextract_cli.api._runtime import CommandFailed
    from wgsextract_cli.core.raw.diploid_codes import parse_fasta_header

    # 1. [anchor_alleles=AG,C] phased cleanly by composite alleles (even on M=AG/C vs F=C).
    # Also test parent lowercase with missing insertion contig stays unknown (not phased!),
    # impossible hom insertion triggers Mendelian violation, and compound-het unphased preserves [alleles=...].
    mom_raw = tmp_path / "mom_reg.dfna"
    dad_raw = tmp_path / "dad_reg.dfna"
    kid_raw = tmp_path / "kid_reg.dfna"

    # pos 1: kid has 'm' with [anchor_alleles=AG,C]; mom has 'm' with [anchor_alleles=AG,C]; dad has 'M' (no ins) -> mat='a'+G, pat='C'!
    # pos 2: kid has 'a' het 'TT' ('VV'); mom has lowercase 'a' WITHOUT insertion contig (unknown); dad has 'VV' (TT/None) -> stays unphased (ins_unphased += 1)!
    # pos 3: kid has 'a' hom insertion 'GG'; mom has 'A' (no ins); dad has 'A' -> impossible hom ins -> mendelian_violations += 1!
    # pos 4: kid has 'a' compound het insertion [alleles=AT,GC]; both parents ambiguous 'a' with [alleles=AT,GC] -> unphased, preserves [alleles=AT,GC]!
    mom_raw.write_text(
        f">chr1 [format={DIPLOID_FASTA_FORMAT_VERSION}] [assembly_type=diploid] [name=MOM[bad]] [reference=GRCh38] [LN=10]\n"
        "maAaAAAAAA\n"
        ">chrM [LN=6]\nAAAAAA\n"
        ">chr1_1 [anchor=chr1:1] [anchor_alleles=AG,C] [LN=1]\nH\n"
        ">chr1_4 [anchor=chr1:4] [alleles=AT,GC] [LN=2]\nRY\n",
        encoding="utf-8",
    )
    dad_raw.write_text(
        f">chr1 [format={DIPLOID_FASTA_FORMAT_VERSION}] [assembly_type=diploid] [name=DAD] [reference=hg38] [LN=10]\n"
        "MaAaAAAAAA\n"
        ">chrM [LN=6]\nCCCCCC\n"
        ">chr1_2 [anchor=chr1:2] [LN=2]\nVV\n"
        ">chr1_4 [anchor=chr1:4] [alleles=AT,GC] [LN=2]\nRY\n",
        encoding="utf-8",
    )
    kid_raw.write_text(
        f">chr1 [format={DIPLOID_FASTA_FORMAT_VERSION}] [assembly_type=diploid] [name=KID[x]] [reference=GRCh38] [LN=10]\n"
        "maaaAAAAAA\n"
        ">chrM [LN=6]\nARAAAT\n"
        ">chr1_1 [anchor=chr1:1] [anchor_alleles=AG,C] [LN=1]\nH\n"
        ">chr1_2 [anchor=chr1:2] [LN=2]\nVV\n"
        ">chr1_3 [anchor=chr1:3] [LN=2]\nGG\n"
        ">chr1_4 [anchor=chr1:4] [alleles=AT,GC] [LN=2]\nRY\n",
        encoding="utf-8",
    )

    res = api.raw.phase(
        api.RawPhaseParams(
            input=kid_raw,
            mother=mom_raw,
            father=dad_raw,
            compress=False,
            outdir=tmp_path / "reg_out",
        )
    )
    mat_seqs = _read_hfna(tmp_path / "reg_out/kid_reg_maternal.hfna")
    pat_seqs = _read_hfna(tmp_path / "reg_out/kid_reg_paternal.hfna")
    # pos 1 composite phased: mat='a' + chr1_1='G', pat='C' (no chr1_1)
    assert mat_seqs["chr1"][0] == "a" and pat_seqs["chr1"][0] == "C"
    assert mat_seqs["chr1_1"] == "G" and "chr1_1" not in pat_seqs
    # pos 2 parent missing ins contig -> unphased (both keep VV insertion)
    assert res.metrics["ins_unphased"] >= 2
    assert res.metrics["mendelian_violations"] >= 1
    # pos 4 preserves [alleles=AT,GC] in header
    hdr_lines = [
        ln
        for ln in (tmp_path / "reg_out/kid_reg_maternal.hfna")
        .read_text(encoding="utf-8")
        .splitlines()
        if ln.startswith(">chr1_4")
    ]
    assert (
        hdr_lines and parse_fasta_header(hdr_lines[0]).modifiers["alleles"] == "AT,GC"
    )
    # chrM pos 2 het 'R' was NOT counted as homozygous, stayed unphased IUPAC 'R'
    assert mat_seqs["chrM"] == "ARAAAT" and pat_seqs["chrM"] == "NNNNNN"
    chrm_row = next(c for c in res.details["contigs"] if c["contig"] == "chrM")
    assert chrm_row["het_total"] == 1 and chrm_row["homozygous"] == 5

    # Header modifiers sanitized (no nested [brackets] breaking parser)
    first_hdr = (
        (tmp_path / "reg_out/kid_reg_maternal.hfna")
        .read_text(encoding="utf-8")
        .splitlines()[0]
    )
    parsed_hdr = parse_fasta_header(first_hdr)
    assert "[" not in parsed_hdr.modifiers["proband"]

    # 2. Mother vs father build mismatch caught even when proband build is unknown; length mismatch caught upfront.
    no_build_kid = _write_dfna(
        tmp_path / "nb_kid.dfna",
        {"chr1": "AAAA"},
        sample="NB",
        reference="",
        compress=False,
    )
    m37 = _write_dfna(
        tmp_path / "m37.dfna",
        {"chr1": "AAAA"},
        sample="M",
        reference="GRCh37",
        compress=False,
    )
    f38 = _write_dfna(
        tmp_path / "f38.dfna",
        {"chr1": "AAAA"},
        sample="F",
        reference="GRCh38",
        compress=False,
    )
    with pytest.raises(CommandFailed, match="Build mismatch"):
        api.raw.phase(
            api.RawPhaseParams(
                input=no_build_kid,
                mother=m37,
                father=f38,
                compress=False,
                outdir=tmp_path / "err1",
            )
        )
    short_m = _write_dfna(
        tmp_path / "short_m.dfna",
        {"chr1": "AAA"},
        sample="SM",
        reference="GRCh38",
        compress=False,
    )
    with pytest.raises(CommandFailed, match="length mismatch"):
        api.raw.phase(
            api.RawPhaseParams(
                input=kid_raw, mother=short_m, compress=False, outdir=tmp_path / "err2"
            )
        )

    # 3. Mixed indexed proband + unindexed parent preserves parent insertions.
    idx_kid = _write_dfna(
        tmp_path / "idx_kid.dfna.gz",
        {"chr1": "AAaAA"},
        sample="IKID",
        insertions=[("chr1", 3, "VV")],
        compress=True,
    )
    unidx_mom = _write_dfna(
        tmp_path / "unidx_mom.dfna",
        {"chr1": "AAaAA"},
        sample="UMOM",
        insertions=[("chr1", 3, "VV")],
        compress=False,
    )
    unidx_dad = _write_dfna(
        tmp_path / "unidx_dad.dfna",
        {"chr1": "AAAAA"},
        sample="UDAD",
        compress=False,
    )
    res_mix = api.raw.phase(
        api.RawPhaseParams(
            input=idx_kid,
            mother=unidx_mom,
            father=unidx_dad,
            compress=False,
            outdir=tmp_path / "mix_out",
        )
    )
    assert res_mix.metrics["ins_phased"] == 1
    mix_mat = _read_hfna(tmp_path / "mix_out/idx_kid_maternal.hfna")
    mix_pat = _read_hfna(tmp_path / "mix_out/idx_kid_paternal.hfna")
    assert mix_mat["chr1_3"] == "TT" and "chr1_3" not in mix_pat

    # 4. --region preserves coordinate slice in output header & insertion anchor stays in bounds.
    region_kid = _write_dfna(
        tmp_path / "reg_slice_kid.dfna.gz",
        {"chr1": "AAAAaAAAAA"},
        sample="RKID",
        insertions=[("chr1", 5, "VV")],
        compress=True,
    )
    region_mom = _write_dfna(
        tmp_path / "reg_slice_mom.dfna.gz",
        {"chr1": "AAAAaAAAAA"},
        sample="RMOM",
        insertions=[("chr1", 5, "VV")],
        compress=True,
    )
    region_dad = _write_dfna(
        tmp_path / "reg_slice_dad.dfna.gz",
        {"chr1": "AAAAAAAAAA"},
        sample="RDAD",
        compress=True,
    )
    api.raw.phase(
        api.RawPhaseParams(
            input=region_kid,
            mother=region_mom,
            father=region_dad,
            region="chr1:3-8",
            compress=False,
            outdir=tmp_path / "region_out",
        )
    )
    reg_mat = _read_hfna(tmp_path / "region_out/reg_slice_kid_maternal.hfna")
    assert "chr1:3-8" in reg_mat and len(reg_mat["chr1:3-8"]) == 6
    assert reg_mat["chr1:3-8"][2] == "a" and reg_mat["chr1_5"] == "TT"

    # 5. De novo [anchor_alleles=AG,C] on phased het anchor stays valid in iupac & n modes.
    dn_mom = tmp_path / "dn_mom.dfna"
    dn_dad = tmp_path / "dn_dad.dfna"
    dn_kid = tmp_path / "dn_kid.dfna"
    dn_mom.write_text(
        f">chr1 [format={DIPLOID_FASTA_FORMAT_VERSION}] [assembly_type=diploid] [name=DM] [reference=GRCh38] [LN=4]\nCAAA\n",
        encoding="utf-8",
    )
    dn_dad.write_text(
        f">chr1 [format={DIPLOID_FASTA_FORMAT_VERSION}] [assembly_type=diploid] [name=DF] [reference=GRCh38] [LN=4]\nAAAA\n",
        encoding="utf-8",
    )
    dn_kid.write_text(
        f">chr1 [format={DIPLOID_FASTA_FORMAT_VERSION}] [assembly_type=diploid] [name=DK] [reference=GRCh38] [LN=4]\nmAAA\n"
        ">chr1_1 [anchor=chr1:1] [anchor_alleles=AG,C] [LN=1]\nH\n",
        encoding="utf-8",
    )
    res_iupac = api.raw.phase(
        api.RawPhaseParams(
            input=dn_kid,
            mother=dn_mom,
            father=dn_dad,
            unphased="iupac",
            compress=False,
            outdir=tmp_path / "dn_iupac",
        )
    )
    assert (
        res_iupac.metrics["het_phased"] == 0 and res_iupac.metrics["het_unphased"] == 1
    )
    assert res_iupac.metrics["mendelian_violations"] == 1
    dn_mat = _read_hfna(tmp_path / "dn_iupac/dn_kid_maternal.hfna")
    dn_pat = _read_hfna(tmp_path / "dn_iupac/dn_kid_paternal.hfna")
    assert dn_mat["chr1"][0] == "m" and dn_pat["chr1"][0] == "m"
    with DiploidFastaReader(tmp_path / "dn_iupac/dn_kid_maternal.hfna") as r:
        ins = r.fetch_insertion("chr1", 1)
        assert ins is not None and ins.anchor_alleles == ("AG", "C")

    res_n = api.raw.phase(
        api.RawPhaseParams(
            input=dn_kid,
            mother=dn_mom,
            father=dn_dad,
            unphased="n",
            compress=False,
            outdir=tmp_path / "dn_n",
        )
    )
    assert res_n.metrics["het_phased"] == 0 and res_n.metrics["het_unphased"] == 1
    dn_n_mat = _read_hfna(tmp_path / "dn_n/dn_kid_maternal.hfna")
    dn_n_pat = _read_hfna(tmp_path / "dn_n/dn_kid_paternal.hfna")
    assert dn_n_mat["chr1"][0] == "N" and "chr1_1" not in dn_n_mat
    assert dn_n_pat["chr1"][0] == "N" and "chr1_1" not in dn_n_pat
