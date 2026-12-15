"""#388: realign single-end PacBio BAM/CRAM through minimap2."""

import gzip
import os
import random
import shutil
import sys
from pathlib import Path
from typing import Any

import pytest

from tests.cli_helpers import run_wgsextract
from tests.fake_tool_launchers import python_tool
from tests.fakes.in_process_cli import run_cli_in_process
from tests.htslib_helpers import needs_tools, sam_to_bam, write_fasta
from tests.tool_version_cache import install_tool_version_cache
from tests.vcf_pipeline_helpers import cached_lazy_parser
from tests.vep_pgs_helpers import atomic_fixture_cache, shared_basetemp_cache
from wgsextract_cli.api.reads import ReadsRealignParams, realign
from wgsextract_cli.cli import parser as cli_parser
from wgsextract_cli.core.config import settings
from wgsextract_cli.core.dependencies import clear_tool_caches, get_tool_path
from wgsextract_cli.core.utils import UsageError, WGSExtractError, run_command

COMP = str.maketrans("ACGT", "TGCA")
MODS = "MM:Z:C+m,0,1;\tML:B:C,255,128"
_PACBIO_GENOME = "".join(random.Random(388).choices("ACGT", k=8000))
_PACBIO_CACHE_DIR: Path | None = None


@pytest.fixture(autouse=True)
def _fast_pacbio_env(monkeypatch: pytest.MonkeyPatch) -> None:
    install_tool_version_cache(monkeypatch)
    cached_lazy_parser()
    orig_build_parser = cli_parser.build_parser

    def _build_parser(*, lazy: bool = False) -> tuple[Any, Any]:
        if lazy:
            return cached_lazy_parser()
        return orig_build_parser(lazy=False)

    monkeypatch.setattr(cli_parser, "build_parser", _build_parser)


def _revcomp(seq: str) -> str:
    return seq.translate(COMP)[::-1]


def _pacbio_reads(genome: str) -> dict[str, str]:
    return {
        "m/1/ccs": genome[500:2500],
        "m/2/ccs": _revcomp(genome[4000:6000]),
        "m/3/ccs": genome[6500:7500],
    }


def _build_pacbio_bam_file(
    dest: Path, genome: str, *, kind: str, read_type: str, paired: bool
) -> dict[str, str]:
    reads = _pacbio_reads(genome)
    group = f"@RG\tID:hifi\tSM:HG002\tPL:PACBIO\tDS:READTYPE={read_type}"
    flag = 0x41 if paired else 0
    if kind == "ubam":
        records = [
            f"{name}\t4\t*\t0\t0\t*\t*\t0\t0\t{seq}\t{'I' * len(seq)}"
            f"\tRG:Z:hifi\t{MODS}"
            for name, seq in reads.items()
        ]
        sam_to_bam([group, *records], dest)
        return reads
    one, _two, three = reads.values()
    records = [
        f"m/1/ccs\t{flag}\tchr1\t501\t60\t2000M\t*\t0\t0\t{one}\t{'I' * 2000}"
        f"\tRG:Z:hifi\t{MODS}",
        f"m/1/ccs\t{flag | 0x100}\tchr1\t3001\t0\t2000M\t*\t0\t0\t*\t*\tRG:Z:hifi",
        f"m/1/ccs\t{flag | 0x800}\tchr1\t4001\t9\t1000H1000M\t*\t0\t0"
        f"\t{genome[4000:5000]}\t{'I' * 1000}\tRG:Z:hifi",
        f"m/2/ccs\t16\tchr1\t4001\t60\t2000M\t*\t0\t0"
        f"\t{genome[4000:6000]}\t{'I' * 2000}\tRG:Z:hifi\t{MODS}",
        f"m/3/ccs\t4\t*\t0\t0\t*\t*\t0\t0\t{three}\t{'I' * 1000}\tRG:Z:hifi\t{MODS}",
    ]
    bam = sam_to_bam(
        ["@HD\tVN:1.6\tSO:coordinate", "@SQ\tSN:chr1\tLN:8000", group, *records],
        dest,
    )
    run_command(["samtools", "index", bam])
    return reads


@pytest.fixture(scope="session", autouse=True)
def _pacbio_template_cache(tmp_path_factory: pytest.TempPathFactory) -> None:
    global _PACBIO_CACHE_DIR
    samtools = get_tool_path("samtools")
    if not samtools:
        _PACBIO_CACHE_DIR = None
        return

    def build(root: Path) -> None:
        write_fasta(root / "ref.fa", {"chr1": _PACBIO_GENOME})
        _build_pacbio_bam_file(
            root / "hifi_aligned.bam",
            _PACBIO_GENOME,
            kind="aligned",
            read_type="CCS",
            paired=False,
        )
        _build_pacbio_bam_file(
            root / "hifi_ubam.bam",
            _PACBIO_GENOME,
            kind="ubam",
            read_type="CCS",
            paired=False,
        )
        _build_pacbio_bam_file(
            root / "hifi_subread.bam",
            _PACBIO_GENOME,
            kind="aligned",
            read_type="SUBREAD",
            paired=False,
        )
        _build_pacbio_bam_file(
            root / "hifi_paired.bam",
            _PACBIO_GENOME,
            kind="aligned",
            read_type="CCS",
            paired=True,
        )

    _PACBIO_CACHE_DIR = atomic_fixture_cache(
        shared_basetemp_cache(tmp_path_factory, "pacbio-realign"),
        b"v1:388:8000",
        source_files=[Path(__file__)],
        tools=[samtools],
        names=(
            "ref.fa",
            "ref.fa.fai",
            "hifi_aligned.bam",
            "hifi_aligned.bam.bai",
            "hifi_ubam.bam",
            "hifi_subread.bam",
            "hifi_subread.bam.bai",
            "hifi_paired.bam",
            "hifi_paired.bam.bai",
        ),
        build=build,
    )


@pytest.fixture
def genome_ref(tmp_path):
    if _PACBIO_CACHE_DIR is not None:
        ref = tmp_path / "ref.fa"
        shutil.copy2(_PACBIO_CACHE_DIR / "ref.fa", ref)
        shutil.copy2(_PACBIO_CACHE_DIR / "ref.fa.fai", tmp_path / "ref.fa.fai")
        return _PACBIO_GENOME, ref
    return _PACBIO_GENOME, write_fasta(tmp_path / "ref.fa", {"chr1": _PACBIO_GENOME})


def _pacbio_bam(tmp_path, genome, *, kind="aligned", read_type="CCS", paired=False):
    """Three HiFi reads with MM/ML tags. Aligned input also has a secondary and
    a supplementary record of m/1/ccs and an unmapped read; ubam is basecaller
    output (all unmapped, unsorted, no @SQ)."""
    reads = _pacbio_reads(genome)
    cache_key = (
        ("hifi_ubam.bam", False)
        if kind == "ubam" and read_type == "CCS" and not paired
        else ("hifi_aligned.bam", True)
        if kind in {"aligned", "cram"} and read_type == "CCS" and not paired
        else ("hifi_subread.bam", True)
        if kind == "aligned" and read_type == "SUBREAD" and not paired
        else ("hifi_paired.bam", True)
        if kind == "aligned" and read_type == "CCS" and paired
        else None
    )
    bam_path = tmp_path / "hifi.bam"
    if _PACBIO_CACHE_DIR is not None and genome == _PACBIO_GENOME and cache_key:
        src_name, has_index = cache_key
        shutil.copy2(_PACBIO_CACHE_DIR / src_name, bam_path)
        if kind == "cram":
            cram = tmp_path / "hifi.cram"
            ref = tmp_path / "ref.fa"
            run_command(["samtools", "view", "-C", "-T", ref, "-o", cram, bam_path])
            run_command(["samtools", "index", cram])
            os.unlink(bam_path)
            return str(cram), reads
        if has_index:
            shutil.copy2(
                _PACBIO_CACHE_DIR / f"{src_name}.bai", tmp_path / "hifi.bam.bai"
            )
        return str(bam_path), reads

    _build_pacbio_bam_file(
        bam_path,
        genome,
        kind="aligned" if kind == "cram" else kind,
        read_type=read_type,
        paired=paired,
    )
    if kind == "cram":
        cram = tmp_path / "hifi.cram"
        ref = tmp_path / "ref.fa"
        run_command(["samtools", "view", "-C", "-T", ref, "-o", cram, bam_path])
        run_command(["samtools", "index", cram])
        os.unlink(bam_path)
        Path(f"{bam_path}.bai").unlink(missing_ok=True)
        return str(cram), reads
    return str(bam_path), reads


def _realign(source, ref, out, *extra):
    run_wgsextract(
        "reads", "realign", "--input", str(source), "--ref", str(ref), "--outdir", str(out),
        "--threads", "1", "--memory", "256M", "--no-preflight", *extra,
    )  # fmt: skip


def _records(bam):
    sam = run_command(["samtools", "view", bam], capture_output=True).stdout
    return [line.split("\t") for line in sam.splitlines()]


def _header(bam):
    return run_command(["samtools", "view", "-H", bam], capture_output=True).stdout


@needs_tools("samtools", "bonefish")
def test_1651_bonefish_realign_writes_indexed_cram_with_modification_tags(
    tmp_path, genome_ref
):
    genome, ref = genome_ref
    source, reads = _pacbio_bam(tmp_path, genome, kind="cram")
    out = tmp_path / "out"
    result = realign(
        ReadsRealignParams(
            input=Path(source),
            ref=ref,
            outdir=out,
            aligner="bonefish",
            output_profile="calling",
            threads=1,
            memory="256M",
            no_preflight=True,
        )
    )

    aligned = out / "hifi_aligned.cram"
    assert (out / "hifi_aligned.cram.crai").is_file()
    decoded = run_command(
        ["samtools", "view", "-T", ref, "-F", "0x900", aligned], capture_output=True
    ).stdout
    records = [line.split("\t") for line in decoded.splitlines()]
    assert sorted(r[0] for r in records) == sorted(reads)
    assert [int(r[3]) for r in records] == [501, 4001, 6501]
    for record in records:
        seq = _revcomp(record[9]) if int(record[1]) & 16 else record[9]
        assert seq == reads[record[0]]
        assert set(MODS.split("\t")) <= set(record[11:])
    assert "\tPL:PACBIO\tDS:READTYPE=CCS" in _header(aligned)
    assert result.certification == "Experimental"
    assert result.metrics["aligner"] == "bonefish"


@pytest.mark.skipif(sys.platform == "win32", reason="bonefish requires WSL on Windows")
@needs_tools("samtools")
def test_1651_bonefish_refuses_version_with_partial_record_tag_bug(
    tmp_path, genome_ref, monkeypatch
):
    genome, ref = genome_ref
    source, _ = _pacbio_bam(tmp_path, genome, kind="ubam")
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    python_tool(
        fake_bin,
        "bonefish",
        "import sys\nassert sys.argv[1:] == ['--version']\nprint('bonefish 0.5.0')\n",
    )
    monkeypatch.setenv("PATH", f"{fake_bin}{os.pathsep}{os.environ['PATH']}")
    clear_tool_caches()
    try:
        with pytest.raises(UsageError, match="0.5.2.*modification tags"):
            _realign(source, ref, tmp_path / "out", "--aligner", "bonefish")
    finally:
        clear_tool_caches()


@needs_tools("samtools", "bonefish")
def test_1651_bonefish_realign_supplied_fastq_keys_resume_on_inferred_reference(
    tmp_path, genome_ref, monkeypatch
):
    genome, _ = genome_ref
    library = tmp_path / "library"
    monkeypatch.setitem(settings, "reference_library", str(library))
    reads = tmp_path / "common.fastq"
    seq = genome[500:2500]
    reads.write_text(f"@read1\n{seq}\n+\n{'I' * len(seq)}\n", encoding="utf-8")
    out = tmp_path / "out"
    for contig in ("first", "second"):
        write_fasta(library / "genomes" / f"{contig}.fa", {contig: genome})
        source = sam_to_bam(
            [
                f"@SQ\tSN:{contig}\tLN:{len(genome)}",
                f"read1\t0\t{contig}\t501\t60\t2000M\t*\t0\t0\t{seq}\t{'I' * len(seq)}",
            ],
            tmp_path / f"{contig}.bam",
        )
        run_wgsextract(
            "reads", "realign", "--input", source, "--outdir", str(out), "--r1",
            str(reads), "--aligner", "bonefish", "--platform", "hifi",
            "--threads", "1", "--memory", "256M", "--no-preflight",
        )  # fmt: skip
        assert _records(out / "common_aligned.bam")[0][2] == contig


@needs_tools("samtools", "minimap2", "bgzip")
@pytest.mark.parametrize("kind", ["aligned", "ubam", "cram"])
@pytest.mark.parametrize("keep_fastq", [False, True], ids=["stream", "fastq"])
def test_single_end_pacbio_realigns_each_read_once_with_its_tags(
    tmp_path, genome_ref, kind, keep_fastq
):
    """#388: realign refused single-end PacBio reads ('bam unalign --se' then
    'align'). Now each read is realigned once, never again from its secondary
    or supplementary records, and keeps its MM/ML tags."""
    genome, ref = genome_ref
    source, reads = _pacbio_bam(tmp_path, genome, kind=kind)
    out = tmp_path / "out"
    _realign(source, ref, out, *(["--keep-fastq"] if keep_fastq else []))

    aligned = out / "hifi_aligned.bam"
    primary = [r for r in _records(aligned) if not int(r[1]) & 0x900]
    assert sorted(r[0] for r in primary) == sorted(reads)
    by_name = {r[0]: r for r in primary}
    for name, seq in reads.items():
        record = by_name[name]
        stored = _revcomp(record[9]) if int(record[1]) & 16 else record[9]
        assert stored == seq
        assert "MM:Z:C+m,0,1;" in record[11:] and "ML:B:C,255,128" in record[11:]
    assert by_name["m/1/ccs"][2:4] == ["chr1", "501"]
    assert by_name["m/2/ccs"][2:4] == ["chr1", "4001"]
    assert by_name["m/3/ccs"][2:4] == ["chr1", "6501"]
    header = _header(aligned)
    assert "\tPL:PACBIO" in header
    # contract: HiFi reads map with minimap2's HiFi preset, keeping tags (-y).
    assert "-ax map-hifi" in header and " -y " in header
    assert (out / "hifi_aligned.bam.bai").is_file()

    fastq = out / "hifi.fastq.gz"
    assert fastq.is_file() == keep_fastq
    if keep_fastq:
        with gzip.open(fastq, "rt", encoding="utf-8") as handle:
            names = [line.split()[0] for line in handle if line.startswith("@m/")]
        assert sorted(names) == sorted(f"@{name}" for name in reads)


@needs_tools("samtools", "minimap2")
def test_pacbio_subreads_map_with_the_clr_preset(tmp_path, genome_ref):
    genome, ref = genome_ref
    source, _ = _pacbio_bam(tmp_path, genome, read_type="SUBREAD")
    _realign(source, ref, tmp_path / "out")
    # contract: CLR subreads need minimap2's map-pb, not the HiFi preset.
    assert "-ax map-pb" in _header(tmp_path / "out" / "hifi_aligned.bam")


@needs_tools("samtools", "minimap2")
def test_pacbio_realign_stays_on_minimap2_when_pbmm2_is_installed(
    tmp_path, genome_ref, monkeypatch
):
    genome, ref = genome_ref
    source, _ = _pacbio_bam(tmp_path, genome)
    bindir = tmp_path / "bin"
    python_tool(bindir, "pbmm2", "import sys; sys.exit('pbmm2 ran')")
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    clear_tool_caches()
    _realign(source, ref, tmp_path / "out")
    assert "\tID:minimap2\t" in _header(tmp_path / "out" / "hifi_aligned.bam")
    with pytest.raises(UsageError, match="align --r1 <BAM> --aligner pbmm2"):
        _realign(source, ref, tmp_path / "out2", "--aligner", "pbmm2")


@needs_tools("samtools", "minimap2", "bgzip")
def test_pacbio_movie_named_input_keeps_its_fastq_and_resumes(tmp_path, genome_ref):
    """PR #457 review: movie.ccs.bam with --keep-fastq made minimap2 write
    movie.ccs_aligned.bam while realign expected movie_aligned.bam and failed;
    a later --dry-run then wrote a FASTQ manifest."""
    genome, ref = genome_ref
    source, reads = _pacbio_bam(tmp_path, genome)
    movie = tmp_path / "movie.ccs.bam"
    os.rename(source, movie)
    os.rename(f"{source}.bai", f"{movie}.bai")
    out = tmp_path / "out"
    _realign(movie, ref, out, "--keep-fastq")
    primary = [r for r in _records(out / "movie_aligned.bam") if not int(r[1]) & 0x900]
    assert sorted(r[0] for r in primary) == sorted(reads)
    assert (out / "movie.fastq.gz").is_file()
    assert not list(out.glob("movie.ccs*"))

    before = sorted(p.name for p in out.iterdir())
    rc, _, _ = run_cli_in_process(
        ["reads", "realign", "--input", str(movie), "--ref", str(ref), "--outdir", str(out),
         "--keep-fastq", "--dry-run", "--config", str(tmp_path / "config.toml")]
    )  # fmt: skip
    assert rc == 0
    assert sorted(p.name for p in out.iterdir()) == before


@needs_tools("samtools")
def test_partly_paired_pacbio_input_is_still_refused(tmp_path, genome_ref):
    """Only input whose sampled reads are all single-end takes the long-read
    path; a mix would lose its pairing there, and short-read extraction would
    drop the single-end reads."""
    genome, ref = genome_ref
    source, _ = _pacbio_bam(tmp_path, genome, paired=True)
    records = _records(source)
    assert any(int(r[1]) & 0xC0 == 0 for r in records if not int(r[1]) & 0x900)
    with pytest.raises(WGSExtractError, match="--platform for ONT, PacBio"):
        _realign(source, ref, tmp_path / "out")


@needs_tools("samtools", "minimap2", "bgzip")
def test_ont_realign_can_keep_its_tagged_fastq(tmp_path, genome_ref):
    """ONT realign refused --keep-fastq; the retained FASTQ now carries MM/ML."""
    genome, ref = genome_ref
    uuid = "a18d071b-8bb9-42fe-b929-1f24cfe1d052"
    seq = genome[500:2500]
    source = sam_to_bam(
        [
            "@RG\tID:r\tPL:ONT\tSM:HG002",
            f"{uuid}\t4\t*\t0\t0\t*\t*\t0\t0\t{seq}\t{'I' * 2000}\tRG:Z:r\t{MODS}",
        ],
        tmp_path / "ont.bam",
    )
    _realign(source, ref, tmp_path / "out", "--keep-fastq")
    with gzip.open(tmp_path / "out" / "ont.fastq.gz", "rt", encoding="utf-8") as handle:
        assert "MM:Z:C+m,0,1;" in handle.readline()
    [record] = _records(tmp_path / "out" / "ont_aligned.bam")
    assert record[2:4] == ["chr1", "501"] and "MM:Z:C+m,0,1;" in record[11:]
    with pytest.raises(UsageError, match="pbmm2 aligns PacBio reads only"):
        _realign(source, ref, tmp_path / "out2", "--aligner", "pbmm2")


@needs_tools("samtools", "minimap2")
def test_align_maps_a_pacbio_unaligned_bam_with_minimap2(tmp_path, genome_ref):
    """minimap2 can't read BAM; align --r1 <HiFi uBAM> used to hand it one."""
    genome, ref = genome_ref
    source, reads = _pacbio_bam(tmp_path, genome, kind="ubam")
    run_wgsextract(
        "reads", "align", "--r1", source, "--ref", str(ref), "--platform", "hifi",
        "--aligner", "minimap2", "--outdir", str(tmp_path / "out"),
        "--threads", "1", "--memory", "256M",
    )  # fmt: skip
    primary = [
        r
        for r in _records(tmp_path / "out" / "hifi_aligned.bam")
        if not int(r[1]) & 0x900
    ]
    assert sorted(r[0] for r in primary) == sorted(reads)
    assert all("ML:B:C,255,128" in r[11:] for r in primary)


@needs_tools("samtools", "minimap2", "bgzip")
@pytest.mark.parametrize("first", [[], ["--keep-fastq"]], ids=["streamed", "kept"])
def test_finished_pacbio_realign_is_not_redone_by_a_keep_fastq_rerun(
    tmp_path, genome_ref, first
):
    """PR #457 review: rerunning a finished long-read realign with --keep-fastq
    extracted the reads again and realigned, replacing a valid BAM (hours on a
    genome)."""
    genome, ref = genome_ref
    source, _ = _pacbio_bam(tmp_path, genome)
    out = tmp_path / "out"
    _realign(source, ref, out, *first)
    aligned = out / "hifi_aligned.bam"
    finished = {p.name: p.stat().st_mtime_ns for p in out.iterdir()}

    _realign(source, ref, out, "--keep-fastq")
    assert {p.name: p.stat().st_mtime_ns for p in out.iterdir()} == finished
    assert aligned.stat().st_mtime_ns == finished[aligned.name]

    # --force-extract asks for the FASTQ, and so a new alignment from it.
    _realign(source, ref, out, "--keep-fastq", "--force-extract")
    assert (out / "hifi.fastq.gz").is_file()
    assert aligned.stat().st_mtime_ns != finished[aligned.name]
