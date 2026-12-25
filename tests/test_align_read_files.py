"""align --r1 with a BAM, CRAM or SAM of the reads (#447)."""

import os
import random
import shlex
import shutil
import sys
from pathlib import Path

import pytest

from tests._vcf_cli_helpers import cached_lazy_parser, fast_run_wgsextract
from tests.htslib_helpers import needs_tools, sam_to_bam, write_fasta
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from wgsextract_cli.api._specs.call_variants import VcfDeepvariantParams
from wgsextract_cli.cli.parser import parse_args
from wgsextract_cli.commands.alignment.read_groups import read_group_descriptions
from wgsextract_cli.commands.call import deepvariant
from wgsextract_cli.core.alignment.metadata import get_bam_header
from wgsextract_cli.core.config import settings
from wgsextract_cli.core.dependencies import clear_tool_caches
from wgsextract_cli.core.genome_library import apply_genome_selection
from wgsextract_cli.core.utils import UsageError, WGSExtractError, run_command

pytestmark = pytest.mark.usefixtures("reuse_tool_versions")

TAGS = "\tMM:Z:C+m,0,1;\tML:B:C,255,128"


def _copy_bam(src: str | Path, dst: Path) -> str:
    """Copy a BAM and its .bam.bai sidecar into a test directory."""
    src_path = Path(src)
    shutil.copy2(src_path, dst)
    bai = Path(f"{src_path}.bai")
    if bai.exists():
        shutil.copy2(bai, Path(f"{dst}.bai"))
    return str(dst)


def _revcomp(seq: str) -> str:
    return seq.translate(str.maketrans("ACGT", "TGCA"))[::-1]


def _view(path, *opts):
    out = run_command(["samtools", "view", *opts, str(path)], capture_output=True)
    return [line.split("\t") for line in out.stdout.splitlines()]


def _header(path) -> str:
    return get_bam_header(str(path))


@pytest.fixture(scope="module")
def genome(tmp_path_factory: pytest.TempPathFactory):
    root = tmp_path_factory.mktemp("align-read-files-genome")
    rng = random.Random(447)
    seq = "".join(rng.choice("ACGT") for _ in range(8000))
    return seq, write_fasta(root / "ref.fa", {"chr1": seq})


@pytest.fixture(scope="module")
def bwa_ref(tmp_path_factory: pytest.TempPathFactory, genome):
    _, ref = genome
    root = tmp_path_factory.mktemp("align-read-files-bwa-ref")
    dst = root / "ref.fa"
    for path in ref.parent.glob("ref.fa*"):
        shutil.copy2(path, root / path.name)
    return dst


def _hifi_bam(tmp_path, seq, name="hifi.bam", read_group="@RG\tID:r\tPL:PACBIO\tSM:s"):
    reads = {"m1/1/ccs": seq[500:2500], "m1/2/ccs": _revcomp(seq[4000:6000])}
    records = [
        f"{name}\t4\t*\t0\t0\t*\t*\t0\t0\t{read}\t{'I' * len(read)}{TAGS}"
        for name, read in reads.items()
    ]
    # A secondary and a supplementary copy of the first read: each read is
    # aligned once, from its primary record.
    copy = records[0].split("\t")
    records += ["\t".join([copy[0], flag, *copy[2:]]) for flag in ("260", "2052")]
    bam = sam_to_bam([read_group, *records], tmp_path / name)
    return bam, reads


@pytest.fixture(scope="module")
def shared_hifi_bam(tmp_path_factory: pytest.TempPathFactory, genome):
    seq, _ = genome
    return _hifi_bam(tmp_path_factory.mktemp("align-read-files-hifi"), seq)


@pytest.fixture(scope="module")
def short_read_bam(tmp_path_factory: pytest.TempPathFactory, genome):
    seq, _ = genome
    records = []
    for i, start in enumerate((1000, 3000, 5000)):
        r1, r2 = seq[start : start + 100], _revcomp(seq[start + 200 : start + 300])
        records += [
            f"p{i}\t77\t*\t0\t0\t*\t*\t0\t0\t{r1}\t{'I' * 100}",
            f"p{i}\t141\t*\t0\t0\t*\t*\t0\t0\t{r2}\t{'I' * 100}",
        ]
    root = tmp_path_factory.mktemp("align-read-files-short")
    return sam_to_bam(["@RG\tID:r\tPL:ILLUMINA\tSM:s", *records], root / "s.bam")


@pytest.fixture(scope="module")
def fake_pbmm2_bin(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """pbmm2 is an optional PacBio tool: this one maps with the real minimap2
    and, like pbmm2, reads only BAM, FASTQ and FASTA."""
    bindir = tmp_path_factory.mktemp("fake-pbmm2-bin")
    samtools = shlex.quote(shutil.which("samtools") or "samtools")
    minimap2 = shlex.quote(shutil.which("minimap2") or "minimap2")
    script = bindir / "pbmm2"
    script.write_text(
        f"""#!/bin/sh
set -eu
if [ "$#" -eq 1 ] && [ "$1" = "--version" ]; then
    echo "pbmm2 1.13.0"
    exit 0
fi
if [ "$#" -lt 4 ] || [ "$1" != "align" ]; then
    echo "pbmm2: unexpected args: $*" >&2
    exit 2
fi
ref="$2"
reads="$3"
out="$4"
case "$ref" in
    ""|-*)
        echo "pbmm2: invalid ref operand: $ref" >&2
        exit 2
        ;;
esac
case "$reads" in
    ""|-*)
        echo "pbmm2: invalid reads operand: $reads" >&2
        exit 2
        ;;
esac
case "$out" in
    ""|-*)
        echo "pbmm2: invalid out operand: $out" >&2
        exit 2
        ;;
esac
shift 4
median_filter=0
unmapped=0
rg='@RG\\tID:default'
while [ $# -gt 0 ]; do
    case "$1" in
        --sort)
            shift
            ;;
        --preset|--sample|--rg|-j)
            if [ $# -lt 2 ]; then
                echo "pbmm2: missing value for $1" >&2
                exit 2
            fi
            case "$2" in
                ""|-*)
                    echo "pbmm2: invalid value for $1: $2" >&2
                    exit 2
                    ;;
            esac
            if [ "$1" = --rg ]; then rg="$2"; fi
            shift 2
            ;;
        --median-filter)
            median_filter=1
            shift
            ;;
        --unmapped)
            unmapped=1
            shift
            ;;
        *)
            echo "pbmm2: unknown flag: $1" >&2
            exit 2
            ;;
    esac
done
case "$reads" in
    *.cram|*.CRAM|*.sam|*.SAM)
        echo "pbmm2: unsupported input file type: $reads" >&2
        exit 1
        ;;
    *.fq|*.FQ|*.fastq|*.FASTQ)
        if [ "$median_filter" -eq 1 ]; then
            if [ "$unmapped" -eq 1 ]; then
                head -n 4 "$reads" | {minimap2} -ax map-hifi -t 1 "$ref" - | {samtools} sort -o "$out" -
            else
                head -n 4 "$reads" | {minimap2} -ax map-hifi -t 1 "$ref" - | {samtools} view -u -F 4 - | {samtools} sort -o "$out" -
            fi
        else
            if [ "$unmapped" -eq 1 ]; then
                {minimap2} -ax map-hifi -R "$rg" -t 1 "$ref" "$reads" | {samtools} sort -o "$out" -
            else
                {minimap2} -ax map-hifi -t 1 "$ref" "$reads" | {samtools} view -u -F 4 - | {samtools} sort -o "$out" -
            fi
        fi
        ;;
    *)
        if [ "$unmapped" -eq 1 ]; then
            {samtools} fastq "$reads" | {minimap2} -ax map-hifi -t 1 "$ref" - | {samtools} sort -o "$out" -
        else
            {samtools} fastq "$reads" | {minimap2} -ax map-hifi -t 1 "$ref" - | {samtools} view -u -F 4 - | {samtools} sort -o "$out" -
        fi
        ;;
esac
""",
        encoding="utf-8",
        newline="\n",
    )
    script.chmod(0o755)
    return bindir


def _use_fake_pbmm2(fake_pbmm2_bin: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PATH", f"{fake_pbmm2_bin}{os.pathsep}{os.environ['PATH']}")
    clear_tool_caches()


@needs_tools("samtools", "minimap2")
@pytest.mark.parametrize("platform", ["hifi", "clr", "pacbio"])
def test_minimap2_aligns_long_reads_from_a_bam(
    tmp_path, genome, shared_hifi_bam, platform
):
    """#447: minimap2 was handed the BAM itself unless the reads were ONT and
    failed with 'failed to parse the FASTA/FASTQ record'."""
    seq, ref = genome
    shared_bam, reads = shared_hifi_bam
    bam = _copy_bam(shared_bam, tmp_path / "hifi.bam")
    out = tmp_path / "out"

    fast_run_wgsextract(
        "reads", "align", "--r1", bam, "--platform", platform, "--aligner", "minimap2",
        "--ref", str(ref), "--outdir", str(out), "--threads", "1",
        "--memory", "256M",
    )  # fmt: skip

    primary = _view(out / "hifi_aligned.bam", "-F", "0x904")
    assert sorted(r[0] for r in primary) == sorted(reads)
    assert {(r[2], r[3]) for r in primary} == {("chr1", "501"), ("chr1", "4001")}
    assert {r[9] for r in primary} == {seq[500:2500], seq[4000:6000]}
    assert all("MM:Z:C+m,0,1;" in r[11:] for r in primary)


@pytest.mark.skipif(sys.platform == "win32", reason="pbmm2 has no Windows build")
@needs_tools("samtools", "minimap2")
@pytest.mark.parametrize("platform", ["hifi", "clr"])
@pytest.mark.parametrize("record_limit", [None, 1])
def test_pbmm2_fastq_retains_unmapped_reads_and_all_subreads(
    tmp_path, genome, fake_pbmm2_bin, monkeypatch, platform, record_limit
):
    """FASTQ inputs must retain unmapped reads and avoid median filtering even
    when prefix validation samples instead of recounting."""
    from wgsextract_cli import api
    from wgsextract_cli.core import utils

    seq, ref = genome
    reads = tmp_path / "subreads.fastq"
    reads.write_text(
        f"@movie/1/0_1000\n{seq[500:1500]}\n+\n{'I' * 1000}\n"
        f"@movie/1/1000_2000\n{'N' * 1000}\n+\n{'I' * 1000}\n",
        encoding="utf-8",
    )
    _use_fake_pbmm2(fake_pbmm2_bin, monkeypatch)
    seen_cmds: list[list[str]] = []
    if record_limit is not None:
        monkeypatch.setattr(
            "wgsextract_cli.core.alignment.fastq.DEFAULT_VALIDATION_RECORDS",
            record_limit,
        )
        real_run = utils.run_command

        def spy_run(cmd, *args, **kwargs):
            seen_cmds.append([str(part) for part in cmd])
            return real_run(cmd, *args, **kwargs)

        monkeypatch.setattr("wgsextract_cli.core.utils.run_command", spy_run)
    result = api.reads.align(
        api.ReadsAlignParams(
            r1=reads, ref=ref, aligner="pbmm2", platform=platform,
            outdir=tmp_path / "out", threads=1, memory="16M",
        )
    )  # fmt: skip
    records = _view(tmp_path / "out/subreads_aligned.bam", "-F", "0x900")
    assert {record[0] for record in records} == {"movie/1/0_1000", "movie/1/1000_2000"}
    assert sum(bool(int(record[1]) & 4) for record in records) == 1
    # contract: DeepVariant tells CLR from HiFi by the read group's READTYPE.
    read_type = {"hifi": "CCS", "clr": "SUBREAD"}[platform]
    assert f"DS:READTYPE={read_type}" in _header(tmp_path / "out/subreads_aligned.bam")
    if record_limit is None:
        assert result.metrics["primary_records"] == result.metrics["input_reads"] == 2
    else:
        assert "primary_records" not in result.metrics
        assert "input_reads" not in result.metrics
        assert not any("-c" in cmd and "0x900" in cmd for cmd in seen_cmds)


@pytest.mark.skipif(sys.platform == "win32", reason="pbmm2 has no Windows build")
@needs_tools("samtools", "minimap2")
def test_pbmm2_aligns_a_pacbio_bam_without_a_platform(
    tmp_path, genome, shared_hifi_bam, fake_pbmm2_bin, monkeypatch
):
    """pbmm2 reads a PacBio BAM itself, so the short-read refusal must not
    stop 'align --r1 x.bam --aligner pbmm2' when --platform is left out."""
    _, ref = genome
    shared_bam, reads = shared_hifi_bam
    bam = _copy_bam(shared_bam, tmp_path / "hifi.bam")
    _use_fake_pbmm2(fake_pbmm2_bin, monkeypatch)
    out = tmp_path / "out"

    fast_run_wgsextract(
        "reads", "align", "--r1", bam, "--aligner", "pbmm2", "--ref", str(ref),
        "--outdir", str(out), "--threads", "1", "--memory", "256M",
    )  # fmt: skip

    primary = _view(out / "hifi_aligned.bam", "-F", "0x904")
    assert sorted(r[0] for r in primary) == sorted(reads)
    assert {(r[2], r[3]) for r in primary} == {("chr1", "501"), ("chr1", "4001")}


@needs_tools("samtools", "bwa")
@pytest.mark.parametrize(
    "aligner", [["--aligner", "minimap2", "--preset", "sr"], ["--aligner", "bwa"]]
)
def test_short_reads_in_a_bam_are_sent_to_realign(
    tmp_path, bwa_ref, short_read_bam, aligner
):
    """#447: a short-read BAM --r1 reached minimap2 or bwa as if it were FASTQ.
    align refuses it before writing anything, and the realign it names works."""
    bam = _copy_bam(short_read_bam, tmp_path / "s.bam")
    out = tmp_path / "out"
    common = ["--ref", str(bwa_ref), "--outdir", str(out), "--threads", "1",
              "--memory", "256M"]  # fmt: skip

    with pytest.raises(UsageError, match=r"wgsextract reads realign --input"):
        fast_run_wgsextract("reads", "align", "--r1", bam, *aligner, *common)
    assert not out.exists() or not any(out.iterdir())

    fast_run_wgsextract("reads", "realign", "--input", bam, *common, "--no-preflight")

    (aligned,) = out.glob("*_aligned.bam")
    mapped = _view(aligned, "-F", "0x90c")  # primary, mate mapped
    assert sorted((r[0], int(r[3])) for r in mapped) == [
        (f"p{i}", start + offset)
        for i, start in enumerate((1001, 3001, 5001))
        for offset in (0, 200)
    ]


@needs_tools("samtools", "minimap2")
@pytest.mark.parametrize(
    ("name", "read_type", "preset"),
    [("s.ccs.bam", "CCS", "map-hifi"), ("s.subreads.bam", "SUBREAD", "map-pb")],
)
def test_genome_workspace_of_pacbio_reads_aligns(
    tmp_path, genome, name, read_type, preset
):
    """#460 review: 'align --genome DIR' picks a PacBio *.ccs.bam or
    *.subreads.bam as --r1, but the platform resolved to illumina and align
    refused the BAM, pointing to realign."""
    seq, ref = genome
    rg = f"@RG\tID:r\tPL:PACBIO\tDS:READTYPE={read_type}\tSM:s"
    bam, reads = _hifi_bam(tmp_path, seq, name, rg)
    library = tmp_path / "genomes"
    (library / "sample").mkdir(parents=True)
    shutil.copy2(bam, library / "sample" / name)
    if Path(f"{bam}.bai").exists():
        shutil.copy2(f"{bam}.bai", library / "sample" / f"{name}.bai")
    settings["genome_library"] = str(library)
    out = tmp_path / "out"

    args, explicit = parse_args(
        *cached_lazy_parser(),
        [
            "--genome", "sample", "reads", "align", "--aligner", "minimap2",
            "--ref", str(ref), "--outdir", str(out), "--threads", "1",
            "--memory", "256M",
        ],
    )  # fmt: skip
    apply_genome_selection(args, explicit)
    args.func(args)

    (aligned,) = out.glob("*_aligned.bam")
    primary = _view(aligned, "-F", "0x904")
    assert sorted(r[0] for r in primary) == sorted(reads)
    assert all("MM:Z:C+m,0,1;" in r[11:] for r in primary)
    header = run_command(
        ["samtools", "view", "-H", str(aligned)], capture_output=True
    ).stdout
    # contig: subreads (CLR) map with minimap2's map-pb, HiFi with map-hifi.
    assert f"-ax {preset}" in header


@needs_tools("samtools", "minimap2")
@pytest.mark.parametrize("platform", ["hifi", "ont"])
def test_long_reads_in_fasta_keep_their_missing_qualities(tmp_path, genome, platform):
    """#460 review: FASTA long reads went through samtools import, which made
    up a quality for every base; minimap2 reading the FASTA writes QUAL '*'."""
    seq, ref = genome
    fasta = tmp_path / "reads.fa"
    fasta.write_text(
        f">r1\n{seq[500:2500]}\n>r2\n{_revcomp(seq[4000:6000])}\n", encoding="utf-8"
    )
    out = tmp_path / "out"

    fast_run_wgsextract(
        "reads", "align", "--r1", str(fasta), "--platform", platform,
        "--aligner", "minimap2", "--ref", str(ref), "--outdir", str(out),
        "--threads", "1", "--memory", "256M",
    )  # fmt: skip

    primary = _view(out / "reads_aligned.bam", "-F", "0x904")
    assert sorted((r[0], r[3]) for r in primary) == [("r1", "501"), ("r2", "4001")]
    assert {r[10] for r in primary} == {"*"}


@needs_tools("samtools", "minimap2")
def test_a_cram_of_long_reads_decodes_with_its_own_reference(
    tmp_path, genome, monkeypatch
):
    """#460 review: samtools fastq got no reference for a CRAM --r1, so
    decoding it fell back to the CRAM's UR path, then REF_PATH or the EBI
    server. align decodes it with --input-ref, or --ref when that encoded it."""
    seq, ref = genome
    ref = str(ref)
    encoding = str(write_fasta(tmp_path / "encoding.fa", {"chr1": seq}))
    # The same genome under another contig name did not encode the CRAM.
    other = str(write_fasta(tmp_path / "other.fa", {"chrA": seq}))
    records = [
        f"o1\t0\tchr1\t501\t60\t2000M\t*\t0\t0\t{seq[500:2500]}\t{'I' * 2000}{TAGS}",
    ]
    bam = sam_to_bam(["@HD\tVN:1.6\tSO:coordinate", f"@SQ\tSN:chr1\tLN:{len(seq)}",
                      "@RG\tID:r\tPL:ONT\tSM:s", *records], tmp_path / "ont.bam")  # fmt: skip
    cram = str(tmp_path / "ont.cram")
    run_command(["samtools", "view", "-C", "-T", encoding, "-o", cram, bam])
    for path in tmp_path.glob("encoding.fa*"):
        path.unlink()
    # No reference server or cache: only the FASTA align passes decodes it.
    monkeypatch.setenv("REF_PATH", str(tmp_path / "no-ref-path"))
    monkeypatch.setenv("REF_CACHE", str(tmp_path / "no-ref-cache"))
    common = ["--platform", "ont", "--aligner", "minimap2", "--threads", "1",
              "--memory", "256M"]  # fmt: skip

    with pytest.raises(UsageError, match=r"--input-ref"):
        fast_run_wgsextract("reads", "align", "--r1", cram, "--ref", other, "--outdir",
                            str(tmp_path / "refused"), *common)  # fmt: skip
    assert not (tmp_path / "refused").exists()

    for target, opts in (("chr1", ["--ref", ref]),
                         ("chrA", ["--ref", other, "--input-ref", ref])):  # fmt: skip
        out = tmp_path / target
        fast_run_wgsextract(
            "reads", "align", "--r1", cram, *opts, "--outdir", str(out), *common
        )

        primary = _view(out / "ont_aligned.bam", "-F", "0x904")
        assert [(r[0], r[2], r[3]) for r in primary] == [("o1", target, "501")]
        assert primary[0][9] == seq[500:2500]
        assert "MM:Z:C+m,0,1;" in primary[0][11:]


@pytest.mark.skipif(sys.platform == "win32", reason="pbmm2 has no Windows build")
@needs_tools("samtools", "minimap2")
@pytest.mark.parametrize("suffix", [".sam", ".cram"])
def test_pacbio_reads_pbmm2_cannot_read_align_with_minimap2(
    tmp_path, genome, shared_hifi_bam, fake_pbmm2_bin, monkeypatch, suffix
):
    """#460 re-review: --aligner auto picked pbmm2 for PacBio reads in a CRAM
    or SAM, which pbmm2 can't read. auto now takes minimap2, which decodes them
    with samtools; an explicit --aligner pbmm2 is refused before any output."""
    _, ref = genome
    shared_bam, reads = shared_hifi_bam
    bam = _copy_bam(shared_bam, tmp_path / "hifi.bam")
    path = str(tmp_path / f"hifi{suffix}")
    run_command(["samtools", "view", "-h", "-T", str(ref), "-o", path, bam]
                + (["-C"] if suffix == ".cram" else []))  # fmt: skip
    _use_fake_pbmm2(fake_pbmm2_bin, monkeypatch)
    common = ["--ref", str(ref), "--threads", "1", "--memory", "256M"]

    with pytest.raises(UsageError, match="pbmm2 reads BAM"):
        fast_run_wgsextract("reads", "align", "--r1", path, "--aligner", "pbmm2",
                            "--outdir", str(tmp_path / "refused"), *common)  # fmt: skip
    assert not (tmp_path / "refused").exists()

    fast_run_wgsextract(
        "reads", "align", "--r1", path, "--outdir", str(tmp_path / "out"), *common
    )

    primary = _view(tmp_path / "out" / "hifi_aligned.bam", "-F", "0x904")
    assert sorted(r[0] for r in primary) == sorted(reads)
    assert {(r[2], r[3]) for r in primary} == {("chr1", "501"), ("chr1", "4001")}
    assert all("MM:Z:C+m,0,1;" in r[11:] for r in primary)


@needs_tools("samtools", "minimap2")
@pytest.mark.parametrize("realigned", [False, True])
@pytest.mark.parametrize(
    ("options", "outcome"),
    [
        (("--platform", "clr"), "no model for CLR"),
        (("--platform", "pacbio", "--preset", "map-pb"), "no model for CLR"),
        (("--platform", "pacbio"), "name no READTYPE.*--pacbio"),
        (("--platform", "hifi"), "PACBIO"),
    ],
)
def test_3060_aligned_pacbio_fastq_keeps_its_read_type(
    tmp_path, genome, monkeypatch, options, outcome, realigned
):
    """CLR FASTQs aligned here got PL:PACBIO alone, so DeepVariant called
    them with its HiFi model."""
    monkeypatch.setitem(settings, "deepvariant_native", "off")
    seq, ref = genome
    reads = tmp_path / "reads.fastq"
    reads.write_text(
        f"@movie/1/0_2000\n{seq[500:2500]}\n+\n{'5' * 2000}\n", encoding="utf-8"
    )
    common = ("--ref", str(ref), "--threads", "1", "--memory", "256M")
    fast_run_wgsextract(
        "reads", "align", "--r1", str(reads), "--aligner", "minimap2", *options,
        "--outdir", str(tmp_path / "out"), *common,
    )  # fmt: skip
    bam = tmp_path / "out/reads_aligned.bam"
    if realigned:
        fast_run_wgsextract(
            "reads", "realign", "--input", str(bam), "--aligner", "minimap2",
            "--outdir", str(tmp_path / "again"), "--no-preflight", *common,
        )  # fmt: skip
        (bam,) = (tmp_path / "again").glob("*_aligned.bam")

    params = VcfDeepvariantParams(input=bam)
    if outcome == "PACBIO":
        assert deepvariant._model_type(params, str(ref)) == "PACBIO"
    else:
        with pytest.raises(WGSExtractError, match=outcome):
            deepvariant._model_type(params, str(ref))


@needs_tools("samtools")
def test_3060_merged_read_groups_keep_a_missing_read_type(tmp_path):
    """Realigning joins the descriptions into one read group, which would say
    CCS for the reads whose own group named no READTYPE."""
    group = "@RG\tPL:PACBIO\tSM:s"
    bam = sam_to_bam(
        [
            f"{group}\tID:a\tDS:READTYPE=CCS",
            f"{group}\tID:b",
            "r1\t4\t*\t0\t0\t*\t*\t0\t0\tACGT\tIIII\tRG:Z:a",
        ],
        tmp_path / "merged.bam",
    )
    assert read_group_descriptions(str(bam), None) == "READTYPE=CCS READTYPE=UNKNOWN"
