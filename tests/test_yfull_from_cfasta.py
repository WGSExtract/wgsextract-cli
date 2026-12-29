"""Tests for y_mt_from_cfasta: haploid Y + Mito cFASTA export for yFull."""

from __future__ import annotations

from pathlib import Path

from tests.htslib_helpers import needs_tools
from wgsextract_cli.commands.reads._yfull import y_mt_from_cfasta, y_mt_from_gvcf
from wgsextract_cli.core.raw.reader import ConsensusFastaReader
from wgsextract_cli.core.results import current_result


def _write_indexed_cfa(path: Path, text: str) -> Path:
    from wgsextract_cli.core.utils import run_command

    path.write_text(text, encoding="utf-8")
    run_command(["samtools", "faidx", str(path)], capture_output=True)
    return path


@needs_tools("samtools", "bgzip")
def test_y_mt_from_cfasta_male_writes_haploid_y_and_mt_cfasta(tmp_path: Path) -> None:
    src = _write_indexed_cfa(
        tmp_path / "male.cfa",
        ">chr1 [LN=6] [M5=0000] [format=wgse-consensus-fasta/1] [sample=S1]\n"
        "ACGTAC\n"
        ">chrY [LN=6] [M5=1111]\n"
        "ACrBV-\n"
        ">chrM [LN=5] [M5=2222]\n"
        "GgTY=\n"
        ">chrY_3 [LN=2] [anchor=chrY:3]\n"
        "VV\n"
        ">chrM_2 [LN=2] [anchor=chrM:2]\n"
        "GG\n"
        ">chrM_5 [LN=1] [anchor=chrM:5]\n"
        "B\n",
    )
    outdir = tmp_path / "out"
    y_mt_from_cfasta(str(src), str(outdir))

    out_cfa = outdir / "male_Y_MT.cfa.gz"
    assert out_cfa.is_file()
    assert Path(f"{out_cfa}.fai").is_file()
    assert Path(f"{out_cfa}.gzi").is_file()

    with ConsensusFastaReader(out_cfa) as reader:
        assert set(reader.main_contigs) == {"chrY", "chrM"}
        assert reader.metadata.get("ploidy") == "haploid"
        y_reg = reader.fetch_region("chrY", 1, 6)
        assert y_reg.sequence == "ACaAT-"
        assert 3 in y_reg.insertions
        assert y_reg.insertions[3].seq == "TT"

        m_reg = reader.fetch_region("chrM", 1, 5)
        assert m_reg.sequence == "GgTC="
        assert 2 in m_reg.insertions and m_reg.insertions[2].seq == "GG"
        assert 5 in m_reg.insertions and m_reg.insertions[5].seq == "A"


@needs_tools("samtools", "bgzip")
def test_y_mt_from_cfasta_female_omits_all_n_y(tmp_path: Path) -> None:
    src = _write_indexed_cfa(
        tmp_path / "female.cfa",
        ">chr1 [LN=4] [M5=0000] [format=wgse-consensus-fasta/1]\n"
        "ACGT\n"
        ">chrY [LN=4] [M5=1111]\n"
        "NNNN\n"
        ">chrM [LN=4] [M5=2222]\n"
        "ACRT\n",
    )
    outdir = tmp_path / "out"
    y_mt_from_cfasta(str(src), str(outdir))

    out_cfa = outdir / "female_MT.cfa.gz"
    assert out_cfa.is_file()
    assert not (outdir / "female_Y_MT.cfa.gz").is_file()
    with ConsensusFastaReader(out_cfa) as reader:
        assert list(reader.main_contigs) == ["chrM"]
        assert reader.fetch_region("chrM", 1, 4).sequence == "ACAT"
    _ = current_result()


@needs_tools("samtools", "bgzip", "bcftools", "tabix")
def test_y_mt_from_gvcf_fills_uncalled_with_n_and_preserves_coordinates(
    tmp_path: Path,
) -> None:
    from wgsextract_cli.core.utils import run_command

    ref = tmp_path / "ref.fa"
    ref.write_text(
        ">chr1\nACGTACGT\n>chrY\nACGTACGT\n>chrM\nTTTTGGGG\n",
        encoding="utf-8",
    )
    run_command(["samtools", "faidx", str(ref)], capture_output=True)

    gvcf = tmp_path / "male.g.vcf"
    gvcf.write_text(
        "##fileformat=VCFv4.2\n"
        '##INFO=<ID=END,Number=1,Type=Integer,Description="End">\n'
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
        "##contig=<ID=chr1,length=8>\n"
        "##contig=<ID=chrY,length=8>\n"
        "##contig=<ID=chrM,length=8>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS1\n"
        "chr1\t1\t.\tA\tG\t50\tPASS\t.\tGT\t0/1\n"
        "chrY\t2\t.\tC\tT\t50\tPASS\t.\tGT\t1/1\n"
        "chrY\t5\t.\tA\tATT\t50\tPASS\t.\tGT\t1/1\n"
        "chrM\t1\t.\tT\t<NON_REF>\t.\tPASS\tEND=3\tGT\t0/0\n"
        "chrM\t4\t.\tT\tC\t50\tPASS\t.\tGT\t1/1\n",
        encoding="utf-8",
    )
    outdir = tmp_path / "out"
    y_mt_from_gvcf(str(gvcf), str(outdir), ref=ref)

    out_cfa = outdir / "male_Y_MT.cfa.gz"
    assert out_cfa.is_file()
    assert Path(f"{out_cfa}.fai").is_file()
    assert Path(f"{out_cfa}.gzi").is_file()

    with ConsensusFastaReader(out_cfa) as reader:
        assert set(reader.main_contigs) == {"chrY", "chrM"}
        assert reader.metadata.get("uncalled") == "N"
        assert reader.metadata.get("ploidy") == "haploid"
        y_reg = reader.fetch_region("chrY", 1, 8)
        # Positions 1,3,4,6,7,8 were uncalled -> must be 'N', never ref!
        assert y_reg.sequence == "NTNNaNNN"
        assert 5 in y_reg.insertions
        assert y_reg.insertions[5].seq == "TT"

        m_reg = reader.fetch_region("chrM", 1, 8)
        # Positions 1-3 ref-block T, pos 4 alt C, pos 5-8 uncalled -> NNNN
        assert m_reg.sequence == "TTTCNNNN"


@needs_tools("samtools", "bgzip")
def test_unindexed_ln_header_does_not_hide_y_mt(tmp_path):
    src = tmp_path / "sample.cfa"
    src.write_text(
        ">chr1 [LN=4] [format=wgse-consensus-fasta/1]\nAAAA\n>chrY [LN=4]\nACGT\n>chrM [LN=4]\nTGCA\n"
    )
    out = tmp_path / "out"
    y_mt_from_cfasta(str(src), str(out))
    with ConsensusFastaReader(out / "sample_Y_MT.cfa.gz") as reader:
        assert set(reader.main_contigs) == {"chrY", "chrM"}


@needs_tools("samtools", "bgzip")
def test_y_mt_from_cfasta_masks_y_par_and_drops_par_insertions(
    tmp_path: Path, monkeypatch
) -> None:
    from wgsextract_cli.core import par_regions

    monkeypatch.setattr(
        par_regions,
        "y_par_mask_intervals_0based",
        lambda y_length, **_kw: [(0, 2), (6, 8)],
    )
    src = _write_indexed_cfa(
        tmp_path / "male_par.cfa",
        ">chrY [LN=8] [M5=1111] [format=wgse-consensus-fasta/1]\n"
        "AcGTaCGT\n"
        ">chrM [LN=4] [M5=2222]\n"
        "ACGT\n"
        ">chrY_2 [LN=2] [anchor=chrY:2]\n"
        "GG\n"
        ">chrY_5 [LN=2] [anchor=chrY:5]\n"
        "TT\n",
    )
    outdir = tmp_path / "out_par"
    y_mt_from_cfasta(str(src), str(outdir))

    out_cfa = outdir / "male_par_Y_MT.cfa.gz"
    assert out_cfa.is_file()
    with ConsensusFastaReader(out_cfa) as reader:
        y_reg = reader.fetch_region("chrY", 1, 8, include_insertions=True)
        assert y_reg.sequence == "NNGTaCNN"
        assert 2 not in y_reg.insertions
        assert 5 in y_reg.insertions and y_reg.insertions[5].seq == "TT"
