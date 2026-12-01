"""Tests for ``wgsextract raw to-fasta`` and ``raw from-fasta`` (.dfna format)."""

from __future__ import annotations

import gzip
import hashlib
from pathlib import Path

import pytest

from tests.htslib_helpers import bgzip_index, needs_htslib, run_wgsextract
from wgsextract_cli import api
from wgsextract_cli.commands.vcf.consensus import is_gvcf
from wgsextract_cli.core.raw.diploid_codes import (
    decode_diploid_base,
    encode_diploid_pair,
    encode_insertion_pair,
    parse_fasta_header,
)
from wgsextract_cli.core.utils import run_command

pytestmark = needs_htslib


def _write_ref(path: Path, contigs: dict[str, str]) -> Path:
    path.write_text(
        "".join(f">{name}\n{seq}\n" for name, seq in contigs.items()),
        encoding="ascii",
        newline="\n",
    )
    run_command(["samtools", "faidx", str(path)], capture_output=True)
    return path


def _write_gvcf(
    path: Path,
    body: str,
    contigs: dict[str, int],
    *,
    samples: tuple[str, ...] = ("NA12878",),
    extra_header: str = "",
) -> Path:
    header = (
        "##fileformat=VCFv4.2\n"
        "##GVCFBlock0-99=minGQ=0(inclusive),maxGQ=99(exclusive)\n"
        + extra_header
        + "".join(f"##contig=<ID={c},length={n}>\n" for c, n in contigs.items())
        + '##FILTER=<ID=FAIL,Description="Failed QC">\n'
        '##INFO=<ID=END,Number=1,Type=Integer,Description="Block end">\n'
        '##INFO=<ID=SVTYPE,Number=1,Type=String,Description="SV type">\n'
        '##ALT=<ID=NON_REF,Description="Any non-reference allele">\n'
        '##ALT=<ID=DEL,Description="Deletion">\n'
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
        '##FORMAT=<ID=DP,Number=1,Type=Integer,Description="Depth">\n'
        '##FORMAT=<ID=MIN_DP,Number=1,Type=Integer,Description="Min block depth">\n'
        '##FORMAT=<ID=GQ,Number=1,Type=Integer,Description="Genotype quality">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO"
        + ("".join(f"\t{s}" for s in ("FORMAT", *samples)) if samples else "")
        + "\n"
    )
    plain = path.with_suffix("")
    plain.write_text(header + body, encoding="ascii", newline="\n")
    return Path(bgzip_index(plain, path))


def _read_dfna(path: Path) -> tuple[list[tuple[str, dict[str, str]]], dict[str, str]]:
    """Read a .dfna or .dfna.gz file into ordered headers and {name: seq}."""
    opener = gzip.open if path.name.endswith(".gz") else open
    headers: list[tuple[str, dict[str, str]]] = []
    seqs: dict[str, str] = {}
    name = ""
    chunks: list[str] = []
    with opener(path, "rt", encoding="ascii") as handle:
        for line in handle:
            if line.startswith(">"):
                if name:
                    seqs[name] = "".join(chunks)
                parsed = parse_fasta_header(line)
                name = parsed.name
                headers.append((parsed.name, parsed.modifiers))
                chunks = []
            else:
                chunks.append(line.strip())
        if name:
            seqs[name] = "".join(chunks)
    return headers, seqs


def _rec(
    pos: int,
    ref: str,
    alt: str,
    gt: str,
    *,
    chrom: str = "chr1",
    flt: str = "PASS",
    info: str = ".",
    fmt: str = "GT:DP:GQ",
    sample_val: str | None = None,
) -> str:
    val = sample_val if sample_val is not None else f"{gt}:30:40"
    return f"{chrom}\t{pos}\t.\t{ref}\t{alt}\t50\t{flt}\t{info}\t{fmt}\t{val}\n"


@pytest.mark.parametrize(
    ("a1", "a2", "expected"),
    [
        ("A", "A", "A"),
        ("C", "C", "C"),
        ("G", "G", "G"),
        ("T", "T", "T"),
        ("A", "G", "R"),
        ("C", "T", "Y"),
        ("C", "G", "S"),
        ("A", "T", "W"),
        ("G", "T", "K"),
        ("A", "C", "M"),
        ("-", "A", "B"),
        ("-", "C", "D"),
        ("-", "G", "H"),
        ("-", "T", "V"),
        ("-", "-", "-"),
        (".", ".", "."),
        ("A", ".", "."),
        ("N", "A", "."),
    ],
)
def test_diploid_code_scientific_contract(a1: str, a2: str, expected: str) -> None:
    """Every IUPAC diploid & BDHV het-deletion code encodes and decodes symmetrically."""
    assert encode_diploid_pair(a1, a2) == expected
    assert encode_diploid_pair(a2, a1) == expected
    if expected not in (".", "N"):
        d1, d2 = decode_diploid_base(expected)
        assert encode_diploid_pair(d1, d2) == expected


def test_gvcf_to_dfna_encodes_all_variant_classes_and_headers(tmp_path: Path) -> None:
    """Verify SNVs, het/hom deletions, spanning '*', insertions, ref-N, and headers."""
    # Positions 1..30:
    # 1-5: ACGTA, 6-10: CGTAC, 11-15: NNNAC, 16-20: GTACG, 21-25: TACGT, 26-30: ACGTA
    ref_seq = "ACGTACGTACNNNACGTACGTACGTACGTA"
    ref = _write_ref(tmp_path / "hs38_mini.fa", {"chr1": ref_seq})

    body = "".join(
        [
            _rec(
                1,
                "A",
                "<NON_REF>",
                "0/0",
                info="END=2",
                fmt="GT:MIN_DP:GQ",
                sample_val="0/0:30:40",
            ),
            _rec(3, "G", "A,<NON_REF>", "0/1"),  # het SNV G/A -> R
            _rec(4, "T", "C,<NON_REF>", "1/1"),  # hom alt T->C
            _rec(5, "A", "C,G,<NON_REF>", "1/2"),  # multiallelic C/G -> S
            _rec(6, "CG", "C,<NON_REF>", "0/1"),  # het del G at 7 -> C, H (-G)
            _rec(8, "TA", "T,<NON_REF>", "1/1"),  # hom del A at 9 -> T, -
            _rec(10, "C", "CTT,<NON_REF>", "0/1"),  # het ins after 10 -> c + chr1_10=VV
            # pos 11 is ref N and absent -> must remain uppercase 'N'
            _rec(12, "N", "A,<NON_REF>", "1/1"),  # called base over ref N -> A
            _rec(13, "N", "<NON_REF>", "./."),  # missing over ref N -> N
            _rec(14, "A", "AGG,<NON_REF>", "1/1"),  # hom ins after 14 -> a + chr1_14=GG
            _rec(
                15,
                "C",
                "<NON_REF>",
                "0/0",
                info="END=17",
                fmt="GT:MIN_DP:GQ",
                sample_val="0/0:25:40",
            ),
            _rec(18, "A", "<NON_REF>", "./."),  # missing non-N -> '.'
            # pos 19-20 absent non-N -> '..'
            _rec(
                21, "TA", "T,TAA,<NON_REF>", "1/2"
            ),  # compound het del+ins -> t + chr1_21=B, pos22=B
            _rec(23, "CG", "TA,<NON_REF>", "0/1"),  # het MNV -> Y, R
            _rec(
                25, "T", "TGG,TC,<NON_REF>", "1/2"
            ),  # compound unequal ins -> t + chr1_25=SH
            _rec(
                26,
                "A",
                "<NON_REF>",
                "0/0",
                info="END=30",
                fmt="GT:MIN_DP:GQ",
                sample_val="0/0:30:40",
            ),
        ]
    )
    gvcf = _write_gvcf(tmp_path / "sample.g.vcf.gz", body, {"chr1": len(ref_seq)})
    outdir = tmp_path / "out"

    run_wgsextract(
        "raw",
        "to-fasta",
        "--input",
        str(gvcf),
        "--ref",
        str(ref),
        "--outdir",
        str(outdir),
    )

    dfna = outdir / "sample.dfna.gz"
    assert dfna.is_file()
    assert Path(f"{dfna}.fai").is_file()
    assert Path(f"{dfna}.gzi").is_file()

    headers, seqs = _read_dfna(dfna)
    # Reference contig comes first; insertion contigs follow in ascending anchor order.
    assert [name for name, _ in headers] == [
        "chr1",
        "chr1_10",
        "chr1_14",
        "chr1_22",
        "chr1_25",
    ]

    chr1_mods = headers[0][1]
    assert chr1_mods["LN"] == "30"
    assert chr1_mods["M5"] == hashlib.md5(ref_seq.encode("ascii")).hexdigest()
    assert chr1_mods["name"] == "NA12878"
    assert chr1_mods["reference"] == "hs38_mini"
    assert chr1_mods["assembly_type"] == "diploid"
    assert chr1_mods["organism"] == "Homo sapiens"

    # Main sequence preserves exact 30 bp reference coordinate length.
    assert len(seqs["chr1"]) == 30
    expected_main = (
        "AC"  # 1-2: ref block AC
        "RCS"  # 3-5: R (G/A), C (T->C), S (C/G)
        "CH"  # 6-7: het del G -> C, H (-G)
        "T-"  # 8-9: hom del A -> T, -
        "c"  # 10: het ins CTT -> lowercase c
        "NAN"  # 11-13: ref-N absent (N), ref-N called (A), ref-N missing (N)
        "a"  # 14: hom ins AGG -> lowercase a
        "CGT"  # 15-17: ref block CGT
        "..."  # 18-20: missing (.) + absent (..)
        "Tb"  # 21-22: compound het TA->T,TAA -> T, b (-A + ins B after 22)
        "YR"  # 23-24: het MNV CG->TA
        "t"  # 25: compound ins TGG,TC -> lowercase t
        "ACGTA"  # 26-30: ref block ACGTA
    )
    assert seqs["chr1"] == expected_main
    assert seqs["chr1_10"] == "VV"  # -T, -T
    assert seqs["chr1_14"] == "GG"  # G/G, G/G
    assert seqs["chr1_22"] == "B"  # -A
    assert seqs["chr1_25"] == "SH"  # (G/C=S, G/-=H)

    # samtools faidx must randomly access both main and insertion contigs.
    fetched = run_command(
        ["samtools", "faidx", str(dfna), "chr1_25"], capture_output=True
    ).stdout
    assert fetched.splitlines()[-1] == "SH"


def test_spanning_deletion_star_and_symbolic_del_and_mask_ref_n(tmp_path: Path) -> None:
    """Spanning '*' SNV on opposite haplotype becomes BDHV instead of being dropped."""
    ref_seq = "ACGTANNCGT"
    ref = _write_ref(tmp_path / "ref.fa", {"chr1": ref_seq})
    body = "".join(
        [
            _rec(1, "A", "<NON_REF>", "0/0", info="END=2"),
            _rec(3, "GT", "G,<NON_REF>", "0/1"),  # het del T at pos 4
            _rec(4, "T", "*,C,<NON_REF>", "1/2"),  # spanning del + C at pos 4 -> D (-C)
            _rec(5, "A", "<NON_REF>", "0/."),  # partial missing -> '.'
            _rec(
                6, "N", "G,<NON_REF>", "1/1"
            ),  # called over ref N -> 'n' with --mask-ref-n
            # pos 7 is ref N absent -> 'N'
            _rec(
                8, "C", "<DEL>", "0/1", info="SVTYPE=DEL;END=10"
            ),  # het SV del 9-10 -> C, H, V
        ]
    )
    gvcf = _write_gvcf(tmp_path / "span.g.vcf.gz", body, {"chr1": len(ref_seq)})
    outdir = tmp_path / "out"

    run_wgsextract(
        "raw",
        "to-fasta",
        "--input",
        str(gvcf),
        "--ref",
        str(ref),
        "--outdir",
        str(outdir),
        "--mask-ref-n",
        "--no-compress",
    )

    dfna = outdir / "span.dfna"
    assert dfna.is_file()
    assert Path(f"{dfna}.fai").is_file()
    _, seqs = _read_dfna(dfna)
    assert seqs["chr1"] == "ACGD.nNCHV"


def test_bidirectional_roundtrip_gvcf_dfna_gvcf_dfna(tmp_path: Path) -> None:
    """gVCF -> .dfna.gz -> gVCF -> .dfna.gz is lossless across all diploid codes."""
    ref_contigs = {
        "chr1": "ACGTACGTACNNNACGTACGTACGTACGTA" * 3,  # 90 bp
        "chr2": "GCTAGCTAGCTAGCTAGCTAGCTAGCTAGC",  # 30 bp
        "chrM": "TTAACCGGAATTCCGGAATT",  # 20 bp
    }
    ref = _write_ref(tmp_path / "ref.fa", ref_contigs)
    body = "".join(
        [
            # chr1
            _rec(1, "A", "<NON_REF>", "0/0", info="END=2"),
            _rec(3, "G", "A,<NON_REF>", "0/1"),
            _rec(4, "T", "C,<NON_REF>", "1/1"),
            _rec(5, "A", "C,G,<NON_REF>", "1/2"),
            _rec(6, "CG", "C,<NON_REF>", "0/1"),
            _rec(8, "TA", "T,<NON_REF>", "1/1"),
            _rec(10, "C", "CTT,<NON_REF>", "0/1"),
            _rec(12, "N", "A,<NON_REF>", "1/1"),
            _rec(14, "A", "AGG,<NON_REF>", "1/1"),
            _rec(15, "C", "<NON_REF>", "0/0", info="END=17"),
            _rec(21, "TA", "T,TAA,<NON_REF>", "1/2"),
            _rec(23, "CG", "TA,<NON_REF>", "0/1"),
            _rec(25, "T", "TGG,TC,<NON_REF>", "1/2"),
            _rec(26, "A", "<NON_REF>", "0/0", info="END=40"),
            _rec(50, "G", "GAAA,<NON_REF>", "0/1"),
            _rec(51, "T", "<NON_REF>", "0/0", info="END=60"),
            _rec(61, "A", "G,<NON_REF>", "0/1"),
            _rec(62, "C", "<NON_REF>", "0/0", info="END=90"),
            # chr2: multi-base het deletion + leading insertion at pos 1 + delins
            _rec(1, "G", "TTG,<NON_REF>", "1/1", chrom="chr2"),
            _rec(2, "C", "<NON_REF>", "0/0", chrom="chr2", info="END=5"),
            _rec(6, "CTAG", "C,<NON_REF>", "0/1", chrom="chr2"),
            _rec(10, "C", "<NON_REF>", "0/0", chrom="chr2", info="END=14"),
            _rec(15, "TA", "TTTT,<NON_REF>", "1/1", chrom="chr2"),
            _rec(17, "C", "<NON_REF>", "0/0", chrom="chr2", info="END=30"),
            # chrM: haploid calls
            _rec(
                1,
                "T",
                "<NON_REF>",
                "0",
                chrom="chrM",
                info="END=4",
                sample_val="0:50:99",
            ),
            _rec(5, "C", "T,<NON_REF>", "1", chrom="chrM", sample_val="1:50:99"),
            _rec(6, "CG", "C,<NON_REF>", "1", chrom="chrM", sample_val="1:50:99"),
            _rec(8, "G", "GAA,<NON_REF>", "1", chrom="chrM", sample_val="1:50:99"),
            _rec(
                9,
                "A",
                "<NON_REF>",
                "0",
                chrom="chrM",
                info="END=20",
                sample_val="0:50:99",
            ),
        ]
    )
    gvcf1 = _write_gvcf(
        tmp_path / "sample.g.vcf.gz",
        body,
        {k: len(v) for k, v in ref_contigs.items()},
    )
    out1 = tmp_path / "step1"
    out2 = tmp_path / "step2"
    out3 = tmp_path / "step3"

    # Step 1: gVCF -> .dfna.gz via Python API
    res1 = api.raw.to_fasta(api.RawToFastaParams(input=gvcf1, ref=ref, outdir=out1))
    dfna1 = out1 / "sample.dfna.gz"
    assert res1.outputs[0].path == str(dfna1)
    assert res1.metrics["contigs_written"] == 3
    assert res1.metrics["insertion_contigs"] == 8

    # Step 2: .dfna.gz -> gVCF via Python API (with haploid chrM)
    res2 = api.raw.from_fasta(
        api.RawFromFastaParams(
            input=dfna1, ref=ref, outdir=out2, haploid_contigs="chrM"
        )
    )
    gvcf2 = out2 / "sample.g.vcf.gz"
    assert res2.outputs[0].path == str(gvcf2)
    assert Path(f"{gvcf2}.tbi").is_file()
    assert is_gvcf(str(gvcf2))

    # Verify chrM emitted haploid GTs in the reconstructed gVCF.
    chrm_gts = run_command(
        ["bcftools", "query", "-r", "chrM", "-f", "[%GT]\n", str(gvcf2)],
        capture_output=True,
    ).stdout.splitlines()
    assert chrm_gts and all("/" not in gt and "|" not in gt for gt in chrm_gts)

    # Step 3: reconstructed gVCF -> .dfna.gz again
    api.raw.to_fasta(api.RawToFastaParams(input=gvcf2, ref=ref, outdir=out3))
    dfna2 = out3 / "sample.dfna.gz"

    h1, s1 = _read_dfna(dfna1)
    h2, s2 = _read_dfna(dfna2)
    assert [n for n, _ in h1] == [n for n, _ in h2]
    assert s1 == s2


def test_quality_filters_bed_mask_and_region_slice(tmp_path: Path) -> None:
    """--min-dp, --min-gq, FILTER, --mask BED, and --region behave predictably."""
    ref_seq = "ACGTACGTACGTACGTACGT"
    ref = _write_ref(tmp_path / "ref.fa", {"chr1": ref_seq})
    body = "".join(
        [
            _rec(
                1,
                "A",
                "<NON_REF>",
                "0/0",
                info="END=5",
                fmt="GT:MIN_DP:GQ",
                sample_val="0/0:20:30",
            ),
            _rec(
                6,
                "C",
                "<NON_REF>",
                "0/0",
                info="END=8",
                fmt="GT:MIN_DP:GQ",
                sample_val="0/0:4:30",
            ),  # low MIN_DP
            _rec(9, "A", "G,<NON_REF>", "0/1", sample_val="0/1:25:10"),  # low GQ
            _rec(
                10, "C", "T,<NON_REF>", "1/1", flt="FAIL", sample_val="1/1:30:40"
            ),  # filtered
            _rec(
                11, "G", "GAA,<NON_REF>", "1/1", sample_val="1/1:30:40"
            ),  # masked by BED
            _rec(12, "T", "A,<NON_REF>", "0/1", sample_val="0/1:30:40"),  # passing W
            _rec(
                13,
                "A",
                "<NON_REF>",
                "0/0",
                info="END=20",
                fmt="GT:MIN_DP:GQ",
                sample_val="0/0:20:30",
            ),
        ]
    )
    gvcf = _write_gvcf(tmp_path / "qc.g.vcf.gz", body, {"chr1": len(ref_seq)})
    mask_bed = tmp_path / "mask.bed"
    mask_bed.write_text("chr1\t10\t11\n", encoding="ascii")  # 0-based [10, 11) = pos 11
    outdir = tmp_path / "out"

    run_wgsextract(
        "raw",
        "to-fasta",
        "--input",
        str(gvcf),
        "--ref",
        str(ref),
        "--outdir",
        str(outdir),
        "--min-dp",
        "10",
        "--min-gq",
        "20",
        "--mask",
        str(mask_bed),
        "--region",
        "chr1:5-15",
    )

    dfna = outdir / "qc.dfna.gz"
    headers, seqs = _read_dfna(dfna)
    # Masked insertion at pos 11 was dropped -> no insertion contigs.
    assert [n for n, _ in headers] == ["chr1:5-15"]
    # Pos 5=A, 6-8=...(low DP), 9=.(low GQ), 10=.(FAIL), 11=.(BED mask), 12=W, 13-15=ACG
    assert seqs["chr1:5-15"] == "A......WACG"

    # Regional round-trip back to gVCF preserves pos 5, 12, 13-15.
    out_gvcf = tmp_path / "out_gvcf"
    run_wgsextract(
        "raw",
        "from-fasta",
        "--input",
        str(dfna),
        "--ref",
        str(ref),
        "--outdir",
        str(out_gvcf),
        "--emit-nocall-blocks",
    )
    gvcf_back = out_gvcf / "qc.g.vcf.gz"
    rows = run_command(
        ["bcftools", "query", "-f", "%POS\t%END\t%REF\t%ALT\t[%GT]\n", str(gvcf_back)],
        capture_output=True,
    ).stdout.splitlines()
    assert rows == [
        "5\t5\tA\t<NON_REF>\t0/0",
        "6\t11\tC\t<NON_REF>\t./.",
        "12\t12\tT\tA,<NON_REF>\t0/1",
        "13\t15\tA\t<NON_REF>\t0/0",
    ]


def test_from_fasta_rejects_md5_mismatch_length_mismatch_and_microarray_codes(
    tmp_path: Path,
) -> None:
    """Validation refuses wrong reference builds, shifted lengths, and I/E/L codes."""
    ref1 = _write_ref(tmp_path / "ref1.fa", {"chr1": "ACGTACGTAC"})
    ref2 = _write_ref(tmp_path / "ref2.fa", {"chr1": "TTTTTTTTTT"})

    bad_m5 = tmp_path / "bad_m5.dfna"
    m5_ref1 = hashlib.md5(b"ACGTACGTAC").hexdigest()
    bad_m5.write_text(f">chr1 [LN=10] [M5={m5_ref1}]\nACGTACGTAC\n", encoding="ascii")
    with pytest.raises(api.CommandFailed, match="MD5 mismatch"):
        api.raw.from_fasta(
            api.RawFromFastaParams(input=bad_m5, ref=ref2, outdir=tmp_path / "o1")
        )

    bad_len = tmp_path / "bad_len.dfna"
    bad_len.write_text(">chr1\nACGTACGTACG\n", encoding="ascii")
    with pytest.raises(api.CommandFailed, match="Length mismatch"):
        api.raw.from_fasta(
            api.RawFromFastaParams(input=bad_len, ref=ref1, outdir=tmp_path / "o2")
        )

    micro_code = tmp_path / "micro.dfna"
    micro_code.write_text(">chr1\nACGTICGTAC\n", encoding="ascii")
    with pytest.raises(api.CommandFailed, match="Microarray shorthand"):
        api.raw.from_fasta(
            api.RawFromFastaParams(input=micro_code, ref=ref1, outdir=tmp_path / "o3")
        )


def test_variant_only_vcf_and_contig_renaming(tmp_path: Path) -> None:
    """Variant-only VCF defaults to --uncalled ref and maps 1/MT to chr1/chrM."""
    ref = _write_ref(
        tmp_path / "ref.fa",
        {"chr1": "ACGTACGTAC", "chrM": "TTAACCGGTT"},
    )
    plain = tmp_path / "vars.vcf"
    plain.write_text(
        "##fileformat=VCFv4.2\n"
        "##contig=<ID=1,length=10>\n"
        "##contig=<ID=MT,length=10>\n"
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS1\n"
        "1\t3\t.\tG\tA\t50\tPASS\t.\tGT\t0/1\n"
        "MT\t5\t.\tC\tT\t50\tPASS\t.\tGT\t1\n",
        encoding="ascii",
    )
    vcf = Path(bgzip_index(plain, tmp_path / "vars.vcf.gz"))
    outdir = tmp_path / "out"

    api.raw.to_fasta(api.RawToFastaParams(input=vcf, ref=ref, outdir=outdir))
    _, seqs = _read_dfna(outdir / "vars.dfna.gz")
    assert seqs == {"chr1": "ACRTACGTAC", "chrM": "TTAATCGGTT"}


def test_encode_insertion_pair_handles_compound_unequal_lengths() -> None:
    """Helper produces canonical diploid IUPAC/BDHV codes for compound insertions."""
    assert encode_insertion_pair("", "TT") == "VV"
    assert encode_insertion_pair("GG", "GG") == "GG"
    assert encode_insertion_pair("GG", "T") == "KH"
    assert encode_insertion_pair("T", "GG") == "KH"
