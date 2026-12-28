"""Trio genotyping from alignments: calling, the joint filters, and routing."""

import argparse
import random
import shutil
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from tests.htslib_helpers import (
    bgzip_index,
    caller_output_names,
    needs_htslib,
    sam_to_bam,
    t2t_stand_in,
    write_fasta,
)
from tests.tool_version_cache import install_tool_version_cache
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vcf_pipeline_helpers import fast_run_wgsextract
from tests.vep_pgs_helpers import atomic_fixture_cache, shared_basetemp_cache
from wgsextract_cli.commands.vcf import filter_trio
from wgsextract_cli.commands.vcf.trio_alignments import (
    is_alignment,
    joint_filter,
    joint_trio_vcf,
    split_multiallelic,
    write_isolated_denovo,
)
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.utils import WGSExtractError, run_command

pytestmark = pytest.mark.usefixtures("reuse_tool_versions")

_pysam: Any
try:
    import pysam as _pysam
except ImportError:  # pragma: no cover - Windows/minimal fallback
    _pysam = None

_THIS_FILE = Path(__file__).resolve()


def _bgzip_index(plain: Path) -> str:
    if _pysam is not None:
        dest = Path(f"{plain}.gz")
        _pysam.tabix_compress(str(plain), str(dest), force=True)
        _pysam.tabix_index(str(dest), preset="vcf", force=True)
        return str(dest)
    return bgzip_index(plain)


def _write_bam(lines: list[str], bam_path: Path, *, index: bool = True) -> str:
    if _pysam is not None:
        header_lines = [line for line in lines if line.startswith("@")]
        body_lines = [line for line in lines if not line.startswith("@")]
        header = _pysam.AlignmentHeader.from_text("\n".join(header_lines) + "\n")
        with _pysam.AlignmentFile(str(bam_path), "wb", header=header) as out:
            for line in body_lines:
                out.write(_pysam.AlignedSegment.fromstring(line, out.header))
        if index:
            _pysam.index(str(bam_path))
        return str(bam_path)
    return sam_to_bam(lines, bam_path)


def _copy_dir_files(src_dir: Path, dst_dir: Path, names: tuple[str, ...]) -> None:
    dst_dir.mkdir(parents=True, exist_ok=True)
    for name in names:
        shutil.copy2(src_dir / name, dst_dir / name)


# id, ALT, then proband / mother / father as GT:DP:AD. Haploid genotypes are a
# son's and his father's chrX outside the PARs.
SITES = [
    ("denovo", "G", "0/1:20:10,10", "0/0:20:20,0", "0/0:20:20,0"),
    ("parent_has_alt_read", "G", "0/1:20:10,10", "0/0:20:19,1", "0/0:20:20,0"),
    ("child_weak", "G", "0/1:20:15,5", "0/0:20:20,0", "0/0:20:20,0"),
    ("shallow_parent", "G", "0/1:20:10,10", "0/0:9:9,0", "0/0:20:20,0"),
    ("recessive", "G", "1/1:20:0,20", "0/1:20:10,10", "0/1:20:10,10"),
    ("comphet", "G", "0/1:20:10,10", "0/1:20:10,10", "0/0:20:20,0"),
    ("inherited_het", "G", "0/1:20:10,10", "1/1:20:0,20", "0/0:20:20,0"),
    ("hemizygous_denovo", "G", "1:20:0,20", "0/0:20:20,0", "0:20:20,0"),
    ("xlinked_recessive", "G", "1:20:0,20", "0/1:20:10,10", "0:20:20,0"),
    # Neither parent carries allele G, though both are het for something.
    ("wrong_allele", "G,T", "1/1:20:0,20,0", "0/2:20:10,0,10", "0/2:20:10,0,10"),
    # One alternate allele from each parent.
    ("two_alleles", "G,T", "1/2:20:0,10,10", "0/1:20:10,10,0", "0/2:20:10,0,10"),
]


def _joint_vcf(tmp_path: Path) -> str:
    plain = tmp_path / "joint.vcf"
    chr20_rows = []
    chrx_rows = []
    for i, (site, alt, p, m, f) in enumerate(SITES):
        if site in {"hemizygous_denovo", "xlinked_recessive"}:
            chrx_rows.append(
                f"chrX\t{5_000_000 + 100 * (i + 1)}\t{site}\tA\t{alt}\t99\tPASS\t.\t"
                f"GT:DP:AD\t{p}\t{m}\t{f}\n"
            )
        else:
            chr20_rows.append(
                f"chr20\t{100 * (i + 1)}\t{site}\tA\t{alt}\t99\tPASS\t.\t"
                f"GT:DP:AD\t{p}\t{m}\t{f}\n"
            )
    rows = chr20_rows + chrx_rows
    plain.write_text(
        "##fileformat=VCFv4.2\n"
        "##contig=<ID=chr20,length=64444167>\n"
        "##contig=<ID=chrX,length=156040895>\n"
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="g">\n'
        '##FORMAT=<ID=DP,Number=1,Type=Integer,Description="d">\n'
        '##FORMAT=<ID=AD,Number=R,Type=Integer,Description="a">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\t"
        "PROBAND\tMOTHER\tFATHER\n" + "".join(rows),
        encoding="utf-8",
    )
    return split_multiallelic(_bgzip_index(plain), str(tmp_path / "split.vcf.gz"))


@pytest.fixture(scope="module")
def _cached_joint_vcf(tmp_path_factory: pytest.TempPathFactory) -> Path:
    def build(root: Path) -> None:
        with pytest.MonkeyPatch.context() as mp:
            install_tool_version_cache(mp)
            _joint_vcf(root)

    return atomic_fixture_cache(
        shared_basetemp_cache(tmp_path_factory, "trio-alignments"),
        b"joint-vcf-v1",
        source_files=(_THIS_FILE,),
        tools=("bcftools", "tabix"),
        names=("split.vcf.gz", "split.vcf.gz.tbi"),
        build=build,
    )


@needs_htslib
@pytest.mark.parametrize(
    ("mode", "expected"),
    [
        ("denovo", ["denovo", "hemizygous_denovo"]),
        ("recessive", ["recessive", "xlinked_recessive"]),
        # Split, the two-allele child is het for each allele from one parent.
        ("comphet", ["comphet", "two_alleles", "two_alleles"]),
    ],
)
def test_joint_filters_need_real_evidence(tmp_path, _cached_joint_vcf, mode, expected):
    _copy_dir_files(_cached_joint_vcf, tmp_path, ("split.vcf.gz", "split.vcf.gz.tbi"))
    split = str(tmp_path / "split.vcf.gz")
    kept = subprocess.run(
        [get_tool_path("bcftools"), "query", "-i", joint_filter(mode, 15, vcf=split)]
        + ["-f", "%ID\n", split],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    ).stdout.split()
    assert kept == expected


def _alignment_reads(ref_seq: str, alt_reads: int) -> list[str]:
    reads = []
    for i in range(40):
        start = 950 + i  # 1-based; each read covers 1,000
        seq = list(ref_seq[start - 1 : start - 1 + 100])
        if i < alt_reads:
            seq[1000 - start] = "C"
        reads.append(
            f"r{i}\t0\tchr20\t{start}\t60\t100M\t*\t0\t0\t{''.join(seq)}\t{'I' * 100}"
            "\tRG:Z:1"
        )
    return reads


def _alignment(tmp_path: Path, name: str, ref_seq: str, alt_reads: int) -> str:
    """40 reads over position 1,000 of chr20, alt_reads of them with C there.
    Every file says SM:WGSE, as WGS Extract v4 wrote."""
    lines = [
        "@HD\tVN:1.6\tSO:coordinate",
        f"@SQ\tSN:chr20\tLN:{len(ref_seq)}",
        "@RG\tID:1\tSM:WGSE\tLB:lb\tPL:ILLUMINA",
        *_alignment_reads(ref_seq, alt_reads),
    ]
    return _write_bam(lines, tmp_path / f"{name}.bam")


_JOINT_CALLING_FILES = (
    "ref.fa",
    "ref.fa.fai",
    "child.bam",
    "child.bam.bai",
    "mother.bam",
    "mother.bam.bai",
    "father.bam",
    "father.bam.bai",
)


@pytest.fixture(scope="module")
def _cached_joint_calling_inputs(tmp_path_factory: pytest.TempPathFactory) -> Path:
    def build(root: Path) -> None:
        rng = random.Random(20)
        ref_seq = "".join(rng.choice("ACGT") for _ in range(2000))
        ref_seq = ref_seq[:999] + "A" + ref_seq[1000:]  # position 1,000 is A
        write_fasta(root / "ref.fa", {"chr20": ref_seq})
        _alignment(root, "child", ref_seq, alt_reads=20)
        _alignment(root, "mother", ref_seq, alt_reads=0)
        _alignment(root, "father", ref_seq, alt_reads=0)

    return atomic_fixture_cache(
        shared_basetemp_cache(tmp_path_factory, "trio-alignments"),
        b"joint-calling-inputs-v1",
        source_files=(_THIS_FILE,),
        tools=("samtools",),
        names=_JOINT_CALLING_FILES,
        build=build,
    )


@needs_htslib
@pytest.mark.parametrize("folder", ["plain", "with space"])
def test_joint_calling_names_each_file_and_finds_the_de_novo(
    tmp_path, _cached_joint_calling_inputs, folder
):
    tmp_path = tmp_path / folder
    _copy_dir_files(_cached_joint_calling_inputs, tmp_path, _JOINT_CALLING_FILES)
    ref = tmp_path / "ref.fa"
    alignments = [
        str(tmp_path / f"{name}.bam") for name in ("child", "mother", "father")
    ]
    out = joint_trio_vcf(
        alignments,
        ["M", "F", "M"],
        str(ref),
        ["--ploidy", "GRCh38"],
        str(tmp_path / "trio_joint.vcf.gz"),
        "chr20",
        1,
    )
    bcftools = get_tool_path("bcftools")
    if _pysam is not None:
        with _pysam.VariantFile(out) as vf:
            samples = list(vf.header.samples)
            call_rows = []
            for rec in vf:
                alts = ",".join(rec.alts) if rec.alts else "."
                gts = []
                for sample in rec.samples.values():
                    alleles = sample.get("GT")
                    sep = "|" if sample.phased else "/"
                    gts.append(
                        sep.join("." if a is None else str(a) for a in alleles)
                        if alleles
                        else "."
                    )
                call_rows.append(f"{rec.pos} {alts} {' '.join(gts)}")
            calls = "\n".join(call_rows)
    else:
        samples = subprocess.run(
            [bcftools, "query", "-l", out],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
        ).stdout.split()
        calls = subprocess.run(
            [bcftools, "query", "-f", "%POS %ALT [%GT ]\n", out],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
        ).stdout.strip()
    assert samples == ["PROBAND", "MOTHER", "FATHER"]
    assert calls == "1000 C 0/1 0/0 0/0"
    denovo = subprocess.run(
        [bcftools, "query", "-i", joint_filter("denovo", 15), "-f", "%POS\n", out],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    ).stdout.split()
    assert denovo == ["1000"]


def test_alignments_are_recognised():
    assert is_alignment("x.cram") and is_alignment("X.BAM")
    assert not is_alignment("x.vcf.gz")


def test_a_trio_mixing_vcfs_and_alignments_is_refused(tmp_path):
    files = {name: tmp_path / name for name in ("p.cram", "m.vcf.gz", "f.cram")}
    for f in files.values():
        f.write_bytes(b"")
    args = argparse.Namespace(
        proband=str(files["p.cram"]), vcf_input=None, mother=str(files["m.vcf.gz"]),
        father=str(files["f.cram"]), outdir=str(tmp_path), mode="denovo", region=None,
    )  # fmt: skip
    with (
        patch.object(filter_trio, "verify_dependencies"),
        pytest.raises(WGSExtractError, match="can't mix"),
    ):
        filter_trio.cmd_trio(args)


@needs_htslib
def test_isolated_denovo_drops_clusters(tmp_path):
    plain = tmp_path / "dn.vcf"
    positions = [1000, 50_000, 50_400, 50_800, 200_000, 900_000]
    plain.write_text(
        "##fileformat=VCFv4.2\n##contig=<ID=chr20,length=1000000>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        + "".join(f"chr20\t{p}\t.\tA\tG\t99\tPASS\t.\n" for p in positions),
        encoding="utf-8",
    )
    out = tmp_path / "isolated.vcf.gz"
    # 50,000-50,800 is a chain of candidates 400 bp apart: all clustered.
    assert write_isolated_denovo(_bgzip_index(plain), str(out)) == (3, 6)
    assert _positions(out) == ["1000", "200000", "900000"]


def _header_bam(path: Path, contigs: dict[str, int]) -> str:
    if _pysam is not None:
        header = {"SQ": [{"SN": n, "LN": ln} for n, ln in contigs.items()]}
        with _pysam.AlignmentFile(str(path), "wb", header=header):
            pass
        return str(path)
    sam = path.with_suffix(".sam")
    sam.write_text(
        "".join(f"@SQ\tSN:{n}\tLN:{ln}\n" for n, ln in contigs.items()),
        encoding="utf-8",
    )
    subprocess.run(
        [get_tool_path("samtools"), "view", "-b", "-o", str(path), str(sam)],
        check=True,
    )
    return str(path)


@needs_htslib
def test_trio_references_are_compared_on_the_called_chromosomes(tmp_path):
    child = _header_bam(tmp_path / "child.bam", {"chr20": 2000, "chrUn_decoy": 50})
    # Only an extra decoy differs: compatible.
    mother = _header_bam(tmp_path / "mother.bam", {"chr20": 2000})
    # Another build: chr20's length differs.
    father = _header_bam(tmp_path / "father.bam", {"chr20": 3000})
    args = argparse.Namespace(
        proband=child, vcf_input=None, mother=mother, father=mother,
        outdir=str(tmp_path), mode="denovo", region="chr20", ref=None,
    )  # fmt: skip
    with (
        patch.object(filter_trio, "verify_dependencies"),
        patch.object(filter_trio, "calculate_bam_md5", return_value=None),
        # Past the check, the run then needs a reference.
        pytest.raises(WGSExtractError, match="Reference genome required"),
    ):
        filter_trio.cmd_trio(args)
    args.father = father
    with (
        patch.object(filter_trio, "verify_dependencies"),
        pytest.raises(WGSExtractError, match="father's alignment father.bam isn't"),
    ):
        filter_trio.cmd_trio(args)


@needs_htslib
def test_trio_contigs_follow_every_region_listed(tmp_path):
    from wgsextract_cli.commands.vcf.trio_alignments import trio_contig_lengths

    bam = _header_bam(tmp_path / "x.bam", {"chr1": 100, "chr2": 200, "chr3": 300})
    assert trio_contig_lengths(bam, "chr1,chr2") == {"chr1": 100, "chr2": 200}
    assert trio_contig_lengths(bam, "chr1:1-50,chr3:10-20") == {
        "chr1": 100,
        "chr3": 300,
    }
    assert list(trio_contig_lengths(bam)) == ["chr1", "chr2", "chr3"]


def test_chromosomes_are_split_into_regions(monkeypatch):
    from wgsextract_cli.commands.vcf import trio_alignments

    monkeypatch.setattr(trio_alignments, "CHUNK_BP", 100)
    assert trio_alignments.trio_regions({"chr1": 250, "chr2": 100}) == [
        "chr1:1-100",
        "chr1:101-200",
        "chr1:201-250",
        "chr2:1-100",
    ]


@needs_htslib
def test_a_proband_without_variants_has_nothing_to_genotype(tmp_path):
    rng = random.Random(20)
    ref_seq = "".join(rng.choice("ACGT") for _ in range(2000))
    ref = write_fasta(tmp_path / "ref.fa", {"chr20": ref_seq})
    alignments = [
        _alignment(tmp_path, name, ref_seq, alt_reads=0)
        for name in ("child", "mother", "father")
    ]
    with pytest.raises(WGSExtractError, match="no variants in chr20"):
        joint_trio_vcf(
            alignments,
            ["M", "F", "M"],
            str(ref),
            ["--ploidy", "GRCh38"],
            str(tmp_path / "trio_joint.vcf.gz"),
            "chr20",
            1,
        )


def _sexed_trio(tmp_path: Path, proband_y_reads: int) -> tuple[str, list[str]]:
    """A synthetic chr20, chr7, chrX and chrY reference and the trio's BAMs: the
    child has a de novo C at chr20:1,000; everyone has 20 chr7 reads, and the
    child proband_y_reads chrY reads, which tell its sex: a boy's single X has
    10 reads, everyone else's two X copies 20."""
    rng = random.Random(7)
    chr20 = "".join(rng.choice("ACGT") for _ in range(2000))
    chr20 = chr20[:999] + "A" + chr20[1000:]
    contig_sequences = {
        n: "".join(rng.choice("ACGT") for _ in range(2000)) for n in "7XY"
    }
    ref = write_fasta(
        tmp_path / "ref.fa",
        {"chr20": chr20, **{f"chr{n}": seq for n, seq in contig_sequences.items()}},
    )
    header = [
        "@HD\tVN:1.6\tSO:coordinate",
        f"@SQ\tSN:chr20\tLN:{len(chr20)}",
        *(f"@SQ\tSN:chr{c}\tLN:2000" for c in "7XY"),
        "@RG\tID:1\tSM:WGSE\tLB:lb\tPL:ILLUMINA",
    ]
    bams = []
    for name in ("child", "mother", "father"):
        reads = _alignment_reads(chr20, alt_reads=20 if name == "child" else 0)
        y_reads = proband_y_reads if name == "child" else 0
        x_reads = 10 if y_reads else 20
        for contig, count in (("7", 20), ("X", x_reads), ("Y", y_reads)):
            reads += [
                f"{contig}{i}\t0\tchr{contig}\t{101 + i}\t60\t100M\t*\t0\t0\t"
                f"{contig_sequences[contig][100 + i : 200 + i]}\t{'I' * 100}\tRG:Z:1"
                for i in range(count)
            ]
        bams.append(_write_bam(header + reads, tmp_path / f"{name}.bam"))
    return str(ref), bams


_SEXED_TRIO_BAM_FILES = _JOINT_CALLING_FILES
_SEXED_TRIO_CRAM_FILES = (
    "ref.fa",
    "ref.fa.fai",
    "child.cram",
    "child.cram.crai",
    "mother.cram",
    "mother.cram.crai",
    "father.cram",
    "father.cram.crai",
)


@pytest.fixture(scope="module")
def _cached_sexed_trio(tmp_path_factory: pytest.TempPathFactory) -> Any:
    cache_root = shared_basetemp_cache(tmp_path_factory, "trio-alignments")
    entries: dict[tuple[int, bool], Path] = {}

    def copy_to(
        dst: Path, proband_y_reads: int, *, cram: bool = False
    ) -> tuple[str, list[str]]:
        key = (proband_y_reads, cram)
        files = _SEXED_TRIO_CRAM_FILES if cram else _SEXED_TRIO_BAM_FILES
        if key not in entries:

            def build(root: Path) -> None:
                ref, bams = _sexed_trio(root, proband_y_reads=proband_y_reads)
                if cram:
                    for bam in bams:
                        output = str(Path(bam).with_suffix(".cram"))
                        run_command(
                            ["samtools", "view", "-C", "-T", ref, "-o", output, bam]
                        )
                        run_command(["samtools", "index", output])

            entries[key] = atomic_fixture_cache(
                cache_root,
                f"sexed-trio-v1:{proband_y_reads}:{int(cram)}".encode(),
                source_files=(_THIS_FILE,),
                tools=("samtools",),
                names=files,
                build=build,
            )
        _copy_dir_files(entries[key], dst, files)
        ext = "cram" if cram else "bam"
        return str(dst / "ref.fa"), [
            str(dst / f"{name}.{ext}") for name in ("child", "mother", "father")
        ]

    return copy_to


class _Hg38Library:
    """The reference library of an hg38 FASTA without a ploidy file."""

    build = "hg38"
    confirmed_build = "hg38"
    ploidy_file: str | None = None

    def __init__(self, ref, *_args, **_kwargs):
        self.fasta = ref


def _positions(vcf: Path) -> list[str]:
    if _pysam is not None:
        with _pysam.VariantFile(str(vcf)) as vf:
            return [str(rec.pos) for rec in vf]
    return subprocess.run(
        [get_tool_path("bcftools"), "query", "-f", "%POS\n", str(vcf)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    ).stdout.split()


@needs_htslib
@pytest.mark.parametrize(
    ("input_option", "cram"),
    [("--proband", False), ("--input", False), ("--input", True)],
    ids=["proband-bam", "input-bam", "input-cram"],
)
def test_trio_from_alignments_declared_sex_and_isolates_the_de_novo(
    tmp_path, _cached_sexed_trio, input_option, cram
):
    ref, (child, mother, father) = _cached_sexed_trio(
        tmp_path, proband_y_reads=20, cram=cram
    )
    out = tmp_path / "out"
    with (
        patch.object(filter_trio, "ReferenceLibrary", _Hg38Library),
        patch.object(
            filter_trio, "joint_trio_vcf", wraps=filter_trio.joint_trio_vcf
        ) as joint,
    ):
        fast_run_wgsextract(
            "vcf", "trio", input_option, child, "--mother", mother, "--father",
            father, "--ref", ref, "--region", "chr20", "--mode", "all",
            "--threads", "1", "--outdir", str(out), "--proband-sex", "male",
        )  # fmt: skip

    sexes, _ref, ploidy = joint.call_args.args[1:4]
    assert sexes == ["M", "F", "M"]
    assert ploidy == ["--ploidy", "GRCh38"]
    assert _positions(out / "trio_denovo.vcf.gz") == ["1000"]
    assert _positions(out / "trio_denovo_isolated.vcf.gz") == ["1000"]
    assert _positions(out / "trio_recessive.vcf.gz") == []
    assert _positions(out / "trio_comphet.vcf.gz") == []
    assert not [name for name in caller_output_names(out) if name.startswith(".wgse")]


@needs_htslib
def test_trio_from_alignments_needs_a_sex_and_a_ploidy(tmp_path, _cached_sexed_trio):
    # chrX reads as deep as chr7's (two X copies) and no chrY ones: a girl.
    ref, (child, mother, father) = _cached_sexed_trio(tmp_path, proband_y_reads=0)
    out = tmp_path / "out"
    argv = [
        "vcf", "trio", "--proband", child, "--mother", mother, "--father", father,
        "--ref", ref, "--region", "chr20", "--threads", "1", "--outdir", str(out),
    ]  # fmt: skip
    # The bare FASTA's build is unknown, so its chrX ploidy is too.
    with pytest.raises(WGSExtractError, match="reference build: unknown"):
        fast_run_wgsextract(*argv)

    ploidy_txt = tmp_path / "ploidy.txt"
    ploidy_txt.write_text("chrX 1 2000 M 1\n* * * M 2\n* * * F 2\n", encoding="utf-8")

    class WithPloidyFile(_Hg38Library):
        ploidy_file = str(ploidy_txt)

    with (
        patch.object(filter_trio, "ReferenceLibrary", WithPloidyFile),
        patch.object(
            filter_trio, "joint_trio_vcf", wraps=filter_trio.joint_trio_vcf
        ) as joint,
    ):
        fast_run_wgsextract(*argv)
    assert joint.call_args.args[1] == ["F", "F", "M"]
    assert joint.call_args.args[3] == ["--ploidy-file", str(ploidy_txt)]
    assert _positions(out / "trio_denovo.vcf.gz") == ["1000"]

    with (
        patch.object(filter_trio, "ReferenceLibrary", _Hg38Library),
        pytest.raises(WGSExtractError, match="pass --proband-sex"),
    ):
        fast_run_wgsextract(*argv, "--region", "chrX")
    with (
        patch.object(filter_trio, "ReferenceLibrary", _Hg38Library),
        patch.object(
            filter_trio, "joint_trio_vcf", wraps=filter_trio.joint_trio_vcf
        ) as joint,
        pytest.raises(WGSExtractError, match="has no variants"),
    ):
        fast_run_wgsextract(*argv, "--region", "chrX", "--proband-sex", "male")
    assert joint.call_args.args[1] == ["M", "F", "M"]


@needs_htslib
def test_1334_t2t_trio_is_refused_not_called_with_grch38_ploidy(tmp_path):
    """#1334: a T2T trio must not borrow GRCh38's preset, whose PARs aren't
    CHM13's; it is refused with the library ploidy file that would serve it."""
    ref, (child, mother, father) = t2t_stand_in(tmp_path, "child", "mother", "father")
    out = tmp_path / "out"

    with pytest.raises(WGSExtractError, match="reference build: t2t") as refused:
        fast_run_wgsextract(
            "vcf", "trio", "--proband", child, "--mother", mother,
            "--father", father, "--ref", ref, "--outdir", str(out),
        )  # fmt: skip

    assert "ploidy_t2t.txt" in str(refused.value)
    assert not list(out.glob("trio_*.vcf.gz"))


@needs_htslib
def test_trio_from_alignments_without_candidates_writes_empty_outputs(
    tmp_path, _cached_sexed_trio
):
    ref, (child, mother, father) = _cached_sexed_trio(tmp_path, proband_y_reads=20)
    out = tmp_path / "out"
    with patch.object(filter_trio, "ReferenceLibrary", _Hg38Library):
        # 40 reads each can't meet a 50-read minimum.
        fast_run_wgsextract(
            "vcf", "trio", "--proband", child, "--mother", mother, "--father",
            father, "--ref", ref, "--region", "chr20", "--threads", "1",
            "--min-depth", "50", "--outdir", str(out),
        )  # fmt: skip
    assert _positions(out / "trio_denovo.vcf.gz") == []
    assert _positions(out / "trio_denovo_isolated.vcf.gz") == []


@needs_htslib
def test_2639_joint_filters_keep_paternal_hemizygous_x_linked_calls(tmp_path):
    """#2639: joint alignment filters gate haploid X-linked calls to non-PAR X,
    accept a son's maternal X-linked recessive regardless of father's genotype,
    and reject haploid calls on PAR X, chr1, and chrM."""
    sites = [
        # Autosome negative controls (haploid father on chr1).
        ("chr1", 100, "chr1_haploid_father_rec", "1/1:20:0,20", "0/1:20:10,10", "1:20:0,20"),
        ("chr1", 200, "chr1_haploid_father_comphet", "0/1:20:10,10", "0/0:20:20,0", "1:20:0,20"),
        # PAR1 negative controls on GRCh38 chrX.
        ("chrX", 100_000, "par1_son_dn", "1:20:0,20", "0/0:20:20,0", "0:20:20,0"),
        ("chrX", 100_100, "par1_daughter_rec", "1/1:20:0,20", "0/1:20:10,10", "1:20:0,20"),
        ("chrX", 100_200, "par1_daughter_comphet", "0/1:20:10,10", "0/0:20:20,0", "1:20:0,20"),
        # Non-PAR X positive controls and diploid hom-alt father negatives.
        ("chrX", 5_000_100, "son_dn", "1:20:0,20", "0/0:20:20,0", "0:20:20,0"),
        ("chrX", 5_000_200, "son_rec_ref_father", "1:20:0,20", "0/1:20:10,10", "0:20:20,0"),
        ("chrX", 5_000_300, "son_rec_alt_father", "1:20:0,20", "0/1:20:10,10", "1:20:0,20"),
        ("chrX", 5_000_400, "daughter_rec", "1/1:20:0,20", "0/1:20:10,10", "1:20:0,20"),
        ("chrX", 5_000_500, "daughter_comphet_pat", "0/1:20:10,10", "0/0:20:20,0", "1:20:0,20"),
        ("chrX", 5_000_600, "auto_hom_father_rec", "1/1:20:0,20", "0/1:20:10,10", "1/1:20:0,20"),
        ("chrX", 5_000_700, "auto_hom_father_het", "0/1:20:10,10", "0/0:20:20,0", "1/1:20:0,20"),
        # PAR2 negative control on GRCh38 chrX.
        ("chrX", 155_800_000, "par2_son_rec", "1:20:0,20", "0/1:20:10,10", "0:20:20,0"),
        # Mitochondrial haploid child negative controls.
        ("chrM", 100, "chrm_hemi_dn", "1:20:0,20", "0/0:20:20,0", "0/0:20:20,0"),
        ("chrM", 200, "chrm_hemi_rec", "1:20:0,20", "0/1:20:10,10", "0/0:20:20,0"),
    ]  # fmt: skip
    plain = tmp_path / "xlinked.vcf"
    plain.write_text(
        "##fileformat=VCFv4.2\n"
        "##contig=<ID=chr1,length=248956422>\n"
        "##contig=<ID=chrX,length=156040895>\n"
        "##contig=<ID=chrM,length=16569>\n"
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="g">\n'
        '##FORMAT=<ID=DP,Number=1,Type=Integer,Description="d">\n'
        '##FORMAT=<ID=AD,Number=R,Type=Integer,Description="a">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\t"
        "PROBAND\tMOTHER\tFATHER\n"
        + "".join(
            f"{chrom}\t{pos}\t{site}\tA\tG\t99\tPASS\t.\tGT:DP:AD\t{p}\t{m}\t{f}\n"
            for chrom, pos, site, p, m, f in sites
        ),
        encoding="utf-8",
    )
    split = split_multiallelic(_bgzip_index(plain), str(tmp_path / "split.vcf.gz"))
    bcftools = get_tool_path("bcftools")
    for mode, expected in (
        ("denovo", ["son_dn"]),
        ("recessive", ["son_rec_ref_father", "son_rec_alt_father", "daughter_rec"]),
        ("comphet", ["daughter_comphet_pat"]),
    ):
        kept = subprocess.run(
            [
                bcftools,
                "query",
                "-i",
                joint_filter(mode, 15, vcf=split),
                "-f",
                "%ID\n",
                split,
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
        ).stdout.split()
        assert kept == expected


@needs_htslib
def test_isolated_targets_removed_after_flush_failure(tmp_path, monkeypatch):
    import os

    from wgsextract_cli.commands.vcf import trio_alignments

    if os.name == "nt" or not Path("/dev/full").exists():
        pytest.skip("requires /dev/full")
    source = tmp_path / "candidates.vcf"
    source.write_text(
        "##fileformat=VCFv4.2\n##contig=<ID=1,length=100>\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n1\t1\t.\tA\tG\t.\tPASS\t.\n"
    )
    create = trio_alignments.tempfile.NamedTemporaryFile
    paths = []

    def disk_full(*args, **kwargs):
        target = create(*args, **kwargs)
        paths.append(Path(target.name))
        with open("/dev/full", "wb") as full:
            os.dup2(full.fileno(), target.fileno())
        return target

    monkeypatch.setattr(trio_alignments.tempfile, "NamedTemporaryFile", disk_full)
    with pytest.raises(OSError):
        write_isolated_denovo(str(source), str(tmp_path / "output.vcf.gz"))
    assert paths
    assert all(not path.exists() for path in paths)
