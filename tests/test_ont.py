import gzip
import json
import logging
import os
import random
import re
import shutil
from pathlib import Path
from typing import Any

import pytest

from tests.cli_helpers import run_wgsextract
from tests.disk_volumes import GIB, Volumes
from tests.fake_tool_launchers import python_tool
from tests.fakes.in_process_cli import run_cli_in_process
from tests.htslib_helpers import needs_tools, sam_to_bam, write_fasta
from tests.tool_version_cache import install_tool_version_cache
from tests.vcf_pipeline_helpers import cached_lazy_parser
from tests.vep_pgs_helpers import atomic_fixture_cache, shared_basetemp_cache
from wgsextract_cli.cli import parser as cli_parser
from wgsextract_cli.commands import align
from wgsextract_cli.commands.align import AlignJob
from wgsextract_cli.commands.info.metrics import determine_sequencer
from wgsextract_cli.core import results
from wgsextract_cli.core.alignment import memory as alignment_memory
from wgsextract_cli.core.alignment import sequencing as sequencing
from wgsextract_cli.core.config import settings
from wgsextract_cli.core.dependencies import clear_tool_caches, get_tool_path
from wgsextract_cli.core.utils import WGSExtractError, run_command

UUID = "a18d071b-8bb9-42fe-b929-1f24cfe1d052"
_BWA_INDEX_SUFFIXES = (".amb", ".ann", ".bwt", ".pac", ".sa")


@pytest.fixture(autouse=True)
def _fast_ont_env(monkeypatch: pytest.MonkeyPatch) -> None:
    install_tool_version_cache(monkeypatch)
    cached_lazy_parser()
    orig_build_parser = cli_parser.build_parser

    def _build_parser(*, lazy: bool = False) -> tuple[Any, Any]:
        if lazy:
            return cached_lazy_parser()
        return orig_build_parser(lazy=False)

    monkeypatch.setattr(cli_parser, "build_parser", _build_parser)


@pytest.mark.parametrize(
    ("header", "qname", "expected"),
    [
        ("@RG\tID:r\tPL:ONT\n", "renamed", "ont"),
        ("", UUID, "ont"),
        ("@RG\tID:r\tPL:ILLUMINA\n", UUID, "illumina"),
        ("@RG\tID:r\tPL:PACBIO\n", "", "pacbio"),
        ("@RG\tID:r\tPL:ULTIMA\n", "", "ultima"),
        ("@RG\tID:a\tPL:ONT\n@RG\tID:b\tPL:ILLUMINA\n", UUID, None),
        ("", "renamed", None),
    ],
)
def test_platform_metadata(header, qname, expected):
    assert sequencing.platform_from_metadata(header, qname) == expected


def test_info_recognizes_ont_read_groups_without_uuid():
    assert determine_sequencer("renamed", "@RG\tID:r\tPL:ONT\n") == "Oxford Nanopore"
    assert sequencing.platform_from_metadata(sequencer="Oxford Nanopore") == "ont"


@pytest.mark.parametrize("compressed", [False, True])
def test_fastq_detection_and_cache_invalidation(tmp_path, compressed):
    path = tmp_path / ("reads.fq.gz" if compressed else "reads.fq")
    opener = gzip.open if compressed else open
    with opener(path, "wt", encoding="utf-8") as handle:
        handle.write(f"@{UUID} runid=abc\nACGT\n+\nIIII\n")
    assert sequencing.input_platform(path) == "ont"
    args = AlignJob(platform=align.resolve_platform(None, str(path)))
    assert align.select_aligner(args) == "minimap2"
    assert align._minimap2_preset(args) == "map-ont"
    assert align.resolve_platform("illumina", str(path)) == "illumina"
    with opener(path, "wt", encoding="utf-8") as handle:
        handle.write("@renamed\nACGT\n+\nIIII\n")
    assert sequencing.input_platform(path) is None


def test_ont_gpu_refuses_to_drop_modification_tags():
    with pytest.raises(WGSExtractError, match="MM/ML"):
        align.select_aligner(AlignJob(platform="ont", gpu=True))


@pytest.fixture(scope="session")
def _genome_ref_cache(
    tmp_path_factory: pytest.TempPathFactory,
) -> tuple[str, Path, bool]:
    genome = "".join(random.Random(3).choices("ACGT", k=3000))
    samtools = get_tool_path("samtools")
    bwa = get_tool_path("bwa")
    if not samtools:
        return genome, shared_basetemp_cache(tmp_path_factory, "ont-genome-ref"), False
    seq = genome[500:2500]
    tools: list[str] = [samtools]
    names: list[str] = ["ref.fa", "ref.fa.fai", "ont.bam", "ont_norg.bam"]
    if bwa:
        tools.append(bwa)
        names.extend(f"ref.fa{suffix}" for suffix in _BWA_INDEX_SUFFIXES)

    def build(root: Path) -> None:
        ref = write_fasta(root / "ref.fa", {"chr1": genome})
        if bwa:
            run_command([bwa, "index", str(ref)])
        sam_to_bam(
            [
                "@RG\tID:r\tPL:ONT\tSM:s",
                f"{UUID}\t4\t*\t0\t0\t*\t*\t0\t0\t{seq}\t{'I' * len(seq)}",
            ],
            root / "ont.bam",
        )
        sam_to_bam(
            [f"{UUID}\t4\t*\t0\t0\t*\t*\t0\t0\t{seq}\t{'I' * len(seq)}"],
            root / "ont_norg.bam",
        )

    cached = atomic_fixture_cache(
        shared_basetemp_cache(tmp_path_factory, "ont-genome-ref"),
        f"v1:{UUID}:3000:{bool(bwa)}".encode(),
        source_files=[Path(__file__)],
        tools=tools,
        names=tuple(names),
        build=build,
    )
    return genome, cached, True


@pytest.fixture
def genome_ref(tmp_path: Path, _genome_ref_cache: tuple[str, Path, bool]):
    genome, cached, ready = _genome_ref_cache
    if not ready:
        return genome, write_fasta(tmp_path / "ref.fa", {"chr1": genome})
    ref = tmp_path / "ref.fa"
    shutil.copy2(cached / "ref.fa", ref)
    shutil.copy2(cached / "ref.fa.fai", tmp_path / "ref.fa.fai")
    for suffix in _BWA_INDEX_SUFFIXES:
        src = cached / f"ref.fa{suffix}"
        if src.is_file():
            shutil.copy2(src, tmp_path / f"ref.fa{suffix}")
    return genome, ref


def _copy_ont_bam(
    tmp_path: Path, _genome_ref_cache: tuple[str, Path, bool], *, with_rg: bool = True
) -> str:
    genome, cached, ready = _genome_ref_cache
    dest = tmp_path / "ont.bam"
    if ready:
        src = cached / ("ont.bam" if with_rg else "ont_norg.bam")
        shutil.copy2(src, dest)
        return str(dest)
    seq = genome[500:2500]
    lines = [f"{UUID}\t4\t*\t0\t0\t*\t*\t0\t0\t{seq}\t{'I' * len(seq)}"]
    if with_rg:
        lines.insert(0, "@RG\tID:r\tPL:ONT\tSM:s")
    return sam_to_bam(lines, dest)


def _onto(genome: str, qname: str) -> str:
    """An unmapped SAM record of a 100 bp read from genome[1000:1100]."""
    return f"{qname}\t4\t*\t0\t0\t*\t*\t0\t0\t{genome[1000:1100]}\t{'I' * 100}"


@needs_tools("bwa", "samtools")
@pytest.mark.parametrize(
    ("suffix", "qname", "header", "detected"),
    [
        (".fq", "608478_2-3317701967", "", "ultima"),
        (".fq", "E100000001L1C001R001000001", "", "dnbseq"),
        (".bam", "renamed", "@RG\tID:r\tPL:PACBIO", "pacbio"),
        (".bam", "renamed", "@RG\tID:r\tPL:DNBSEQ", "dnbseq"),
        (".bam", "608478_2-3317701967", "", "ultima"),
        (".sam", "renamed", "@RG\tID:r\tPL:ULTIMA", "ultima"),
    ],
)
def test_other_platforms_keep_illumina_alignment_defaults(
    tmp_path, monkeypatch, genome_ref, suffix, qname, header, detected
):
    """Only ONT (and an Ultima read group on a BAM/CRAM) changes the defaults;
    other detected platforms are reported, and align as before, with BWA."""
    genome, ref = genome_ref
    reads = tmp_path / f"reads{suffix}"
    mate = genome[1200:1300].translate(str.maketrans("ACGT", "TGCA"))[::-1]
    if suffix == ".fq":
        reads.write_text(
            f"@{qname}\n{genome[1000:1100]}\n+\n{'I' * 100}\n", encoding="utf-8"
        )
        expected = [["chr1", "1001"]]
    else:
        lines = [*([header] if header else []), _onto(genome, qname)]
        if suffix == ".bam":
            first = lines[-1].split("\t")
            first[1] = "77"
            second = [qname, "141", *first[2:9], mate, "I" * 100]
            sam_to_bam([*lines[:-1], "\t".join(first), "\t".join(second)], reads)
            expected = [["chr1", "1001"], ["chr1", "1201"]]
        else:
            reads.write_text("".join(f"{line}\n" for line in lines), encoding="utf-8")
    assert sequencing.input_platform(reads) == detected
    assert align.resolve_platform(None, str(reads)) == "illumina"
    if suffix == ".sam":
        return  # align --r1 takes FASTQ and realign --input a BAM or CRAM
    # Having pbmm2 installed must not turn reporting into an automatic switch.
    bindir = tmp_path / "bin"
    python_tool(bindir, "pbmm2", "import sys; sys.exit('pbmm2 ran')")
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    clear_tool_caches()

    run_wgsextract(
        "reads",
        *(["align", "--r1"] if suffix == ".fq" else ["realign", "--input"]),
        str(reads), "--ref", str(ref), "--outdir", str(tmp_path / "out"),
        "--threads", "1", "--memory", "256M",
    )  # fmt: skip

    aligned = tmp_path / "out" / "reads_aligned.bam"
    head = run_command(["samtools", "view", "-H", aligned], capture_output=True)
    groups = [line for line in head.stdout.splitlines() if line.startswith("@RG")]
    assert len(groups) == 1 and "\tPL:ILLUMINA" in groups[0]
    assert "\tID:bwa\t" in head.stdout
    body = run_command(["samtools", "view", aligned], capture_output=True).stdout
    assert [line.split("\t")[2:4] for line in body.splitlines()] == expected


@needs_tools("samtools")
def test_undecodable_cram_never_falls_back_to_short_read_defaults(
    tmp_path, monkeypatch, genome_ref
):
    """A CRAM whose read groups don't name the platform needs its decoding
    FASTA to read the first name; without it, ONT can't be ruled out."""
    genome, _ = genome_ref
    monkeypatch.setenv("REF_PATH", str(tmp_path / "no-ref-cache"))
    monkeypatch.setenv("REF_CACHE", str(tmp_path / "no-ref-cache"))
    (tmp_path / "enc").mkdir()
    encoded_with = write_fasta(tmp_path / "enc" / "original.fa", {"chr1": genome})
    mapped = _onto(genome, UUID).split("\t")
    mapped[1:6] = ["0", "chr1", "1001", "60", "100M"]
    bam = sam_to_bam(
        ["@SQ\tSN:chr1\tLN:3000", "\t".join(mapped)], tmp_path / "mapped.bam"
    )
    cram = tmp_path / "reads.cram"
    run_command(["samtools", "view", "-C", "-T", encoded_with, "-o", cram, bam])
    moved = tmp_path / "moved"
    shutil.move(encoded_with.parent, moved)
    missing = str(encoded_with)

    # Reporting-only callers (variant calling) keep treating this as unknown.
    assert sequencing.input_platform(cram, missing) is None
    with pytest.raises(WGSExtractError, match="CRAM read names.*paired short-read"):
        align.resolve_platform(None, str(cram), missing)
    # realign's --input-ref decodes it.
    decoding = str(moved / "original.fa")
    assert align.resolve_platform(None, str(cram), decoding) == "ont"


@needs_tools("samtools")
def test_platform_follows_an_input_replaced_in_place(tmp_path):
    def write(platform: str) -> None:
        sam_to_bam(
            [
                f"@RG\tID:r\tPL:{platform}",
                "renamed\t4\t*\t0\t0\t*\t*\t0\t0\tACGT\tIIII",
            ],
            tmp_path / "reads.bam",
        )

    write("ONT")
    bam = tmp_path / "reads.bam"
    assert sequencing.input_platform(bam) == "ont"
    assert sequencing.input_platform(bam) == "ont"
    write("ILLUMINA")
    assert sequencing.input_platform(bam) == "illumina"


@needs_tools("samtools", "minimap2")
@pytest.mark.parametrize("skip_preflight", [False, True])
def test_ont_realign_honors_disk_space_preflight(
    tmp_path, monkeypatch, genome_ref, _genome_ref_cache, skip_preflight
):
    _, ref = genome_ref
    bam = _copy_ont_bam(tmp_path, _genome_ref_cache, with_rg=True)
    out = tmp_path / "out"
    out.mkdir()
    volumes = Volumes(monkeypatch)
    volumes.free[out] = 1
    volumes.sizes[Path(bam).absolute()] = 4 * GIB
    argv = ["reads", "realign", "--input", bam, "--ref", str(ref), "--outdir", str(out),
            "--threads", "1", "--memory", "256M"]  # fmt: skip

    if skip_preflight:
        run_wgsextract(*argv, "--no-preflight")
        assert (out / "ont_aligned.bam").is_file()
    else:
        with pytest.raises(
            WGSExtractError,
            match=f"realign run's requirement: .* GiB disk on {re.escape(str(out))},",
        ):
            run_wgsextract(*argv)
        assert not (out / "ont_aligned.bam").exists()


@needs_tools("samtools", "minimap2")
def test_ont_realign_reports_ample_disk_space_without_a_warning(
    tmp_path, genome_ref, _genome_ref_cache, caplog
):
    """Issue #549: long-read realigns warned "~N GB free space required"
    with room to spare; only a shortfall is worth a warning."""
    _, ref = genome_ref
    bam = _copy_ont_bam(tmp_path, _genome_ref_cache, with_rg=True)
    caplog.set_level(logging.INFO)
    run_wgsextract("reads", "realign", "--input", bam, "--ref", str(ref), "--outdir",
                   str(tmp_path / "out"), "--threads", "1", "--memory", "256M")  # fmt: skip
    disk = [r for r in caplog.records if "Host requirement" in r.getMessage()]
    assert disk and all(r.levelno < logging.WARNING for r in disk)


def _main_json(_capsys, *argv: str) -> tuple[int, dict, str]:
    """Run the CLI with --json: its exit status, result document and log."""
    code, out, err = run_cli_in_process([*argv, "--json"])
    return code, json.loads(out), err


@needs_tools("samtools", "minimap2")
def test_realign_states_its_host_requirement_and_refuses_what_this_computer_lacks(
    tmp_path, monkeypatch, genome_ref, _genome_ref_cache, ram, capsys
):
    """#690: the whole-genome ONT realign of #431 found its disk and RAM
    needs by running into them. realign now states them in one line before
    it starts and refuses a computer without them, unless --no-preflight."""
    _, ref = genome_ref
    bam = _copy_ont_bam(tmp_path, _genome_ref_cache, with_rg=True)
    out = tmp_path / "out"
    out.mkdir()
    volumes = Volumes(monkeypatch)
    volumes.free[out] = 50
    # As big as a whole genome's reads.
    volumes.sizes[Path(bam).absolute()] = 100 * GIB
    argv = ["reads", "realign", "--input", bam, "--ref", str(ref), "--outdir", str(out),
            "--threads", "4", "--memory", "256M"]  # fmt: skip

    code, result, log = _main_json(capsys, *argv)
    assert code == 1 and result["status"] == "failed"
    assert "host_requirement" in [w["code"] for w in result["warnings"]]
    need = result["details"]["host_requirement"]
    (disk,) = need["disk"]
    assert disk["paths"] == [str(out)]
    assert disk["needed_bytes"] > disk["free_bytes"] == 50 * GIB
    assert need["approximate_hours"] > 1 and need["threads"] == 4
    assert re.search(
        rf"this realign run needs ~\d+ GiB disk on {re.escape(str(out))}, "
        r"~[\d.]+ GiB RAM, ~[\d.]+ h on 4 threads",
        log,
    )
    assert "--no-preflight" in result["error"]["message"]
    assert not (out / "ont_aligned.bam").exists()

    volumes.free[out] = 10_000
    ram(GIB)
    code, result, _ = _main_json(capsys, *argv)
    assert code == 1
    assert "RAM, but this computer has 1.0 GiB" in result["error"]["message"]

    code, result, _ = _main_json(capsys, *argv, "--no-preflight")
    assert code == 0 and (out / "ont_aligned.bam").is_file()
    assert "host_requirement" in [w["code"] for w in result["warnings"]]


@needs_tools("samtools", "minimap2")
def test_ont_realign_warns_before_minimap2_outgrows_memory(
    tmp_path, monkeypatch, genome_ref, _genome_ref_cache
):
    """#428: minimap2 realignments were OOM-killed with no warning; now the
    preflight names settings that fit, and the run continues."""
    _, ref = genome_ref
    bam = _copy_ont_bam(tmp_path, _genome_ref_cache, with_rg=False)
    # Even a tiny input needs minimap2's thread buffers and the pipeline.
    monkeypatch.setattr(alignment_memory, "available_memory", lambda: 3 * GIB // 4)
    out = tmp_path / "out"
    result = results.CommandResult("reads realign")
    with results.collecting(result):
        run_wgsextract(
            "reads", "realign", "--input", bam, "--ref", str(ref), "--outdir", str(out),
            "--threads", "2", "--memory", "1G",
        )  # fmt: skip
    [warning] = [w for w in result.warnings if w.code == "alignment_memory"]
    assert warning.details["aligner"] == "minimap2"
    assert warning.details["estimated_gib"] > warning.details["available_gib"]
    assert (out / "ont_aligned.bam").is_file()


@needs_tools("samtools")
def test_bam_without_read_group_uses_read_name(tmp_path):
    bam = sam_to_bam(
        ["@SQ\tSN:chr1\tLN:1000", f"{UUID}\t4\t*\t0\t0\t*\t*\t0\t0\tACGT\tIIII"],
        tmp_path / "renamed.bam",
    )
    assert sequencing.input_platform(bam) == "ont"


@pytest.fixture(scope="session")
def _mod_tags_cache(tmp_path_factory: pytest.TempPathFactory) -> tuple[str, Path]:
    rng = random.Random(24)
    genome = "".join(rng.choices("ACGT", k=8000))
    samtools = get_tool_path("samtools")
    assert samtools is not None
    seqs = [
        genome[500:2500],
        genome[4000:6000].translate(str.maketrans("ACGT", "TGCA"))[::-1],
    ]
    records = [
        f"{UUID[:-1]}{i}\t4\t*\t0\t0\t*\t*\t0\t0\t{seq}\t{'I' * len(seq)}"
        "\tMM:Z:C+m,0,1;\tML:B:C,255,128\tMN:i:2000"
        for i, seq in enumerate(seqs)
    ]

    def build(root: Path) -> None:
        write_fasta(root / "ref.fa", {"chr1": genome})
        write_fasta(
            root / "masked.fa",
            {"chr1": genome[:1000] + "N" * 200 + genome[1200:]},
        )
        bam = sam_to_bam(
            ["@SQ\tSN:chr1\tLN:8000", "@RG\tID:r\tPL:ONT\tSM:HG002", *records],
            root / "ont.bam",
        )
        (root / "ont.fq").write_text(
            "".join(
                f"@{UUID[:-1]}{i} runid=abc ch=5\tMM:Z:C+m,0,1;"
                f"\tML:B:C,255,128\tMN:i:2000\n{seq}\n+\n{'I' * len(seq)}\n"
                for i, seq in enumerate(seqs)
            ),
            encoding="utf-8",
        )
        mapped = []
        for i, record in enumerate(records):
            fields = record.split("\t")
            fields[1:6] = [
                str(16 if i else 0),
                "chr1",
                str(4001 if i else 501),
                "60",
                "2000M",
            ]
            fields[9] = genome[4000:6000] if i else genome[500:2500]
            mapped.append("\t".join(fields))
        mapped_bam = sam_to_bam(["@SQ\tSN:chr1\tLN:8000", *mapped], root / "mapped.bam")
        # Encode library.cram against a temporary encoding.fa that is deleted
        # before publishing so its embedded UR points to a missing path.
        encoding_fa = write_fasta(root / "encoding.fa", {"chr1": genome})
        lib_cram = root / "library.cram"
        run_command(
            [samtools, "view", "-C", "-T", encoding_fa, "-o", lib_cram, mapped_bam]
        )
        run_command([samtools, "index", lib_cram])
        for leftover in root.glob("encoding.fa*"):
            leftover.unlink()
        original = run_command(
            [samtools, "fastq", "-T", "MM,ML,MN", bam], capture_output=True
        ).stdout
        (root / "original.fq").write_text(original, encoding="utf-8")

    cached = atomic_fixture_cache(
        shared_basetemp_cache(tmp_path_factory, "ont-mod-tags"),
        f"v1:{UUID}:8000".encode(),
        source_files=[Path(__file__)],
        tools=[samtools],
        names=(
            "ref.fa",
            "ref.fa.fai",
            "masked.fa",
            "masked.fa.fai",
            "ont.bam",
            "ont.fq",
            "mapped.bam",
            "library.cram",
            "library.cram.crai",
            "original.fq",
        ),
        build=build,
    )
    return genome, cached


@needs_tools("samtools", "minimap2")
@pytest.mark.parametrize(
    ("command", "source_kind"),
    [
        (command, kind)
        for command in ("align", "realign")
        for kind in ("bam", "fastq", "cram")
    ]
    + [
        ("realign", kind)
        for kind in (
            "cram-library",
            "cram-target",
            "cram-target-unindexed",
            "cram-masked-target",
        )
    ],
)
def test_ont_modification_tags_survive_alignment_and_sort(
    tmp_path, monkeypatch, _mod_tags_cache, command, source_kind
):
    genome, cached = _mod_tags_cache
    ref = tmp_path / "ref.fa"
    shutil.copy2(cached / "ref.fa", ref)
    shutil.copy2(cached / "ref.fa.fai", tmp_path / "ref.fa.fai")
    bam_path = tmp_path / "ont.bam"
    shutil.copy2(cached / "ont.bam", bam_path)
    bam = str(bam_path)
    assert sequencing.input_platform(bam) == "ont"
    reads = bam
    if source_kind == "fastq":
        path = tmp_path / "ont.fq"
        shutil.copy2(cached / "ont.fq", path)
        reads = str(path)
    elif source_kind.startswith("cram"):
        cram = tmp_path / "ont.cram"
        if source_kind in {"cram-library", "cram-masked-target"}:
            shutil.copy2(cached / "library.cram", cram)
            shutil.copy2(cached / "library.cram.crai", tmp_path / "ont.cram.crai")
            library = tmp_path / "library"
            (library / "genomes").mkdir(parents=True)
            shutil.copy2(cached / "ref.fa", library / "genomes" / "original.fa")
            shutil.copy2(cached / "ref.fa.fai", library / "genomes" / "original.fa.fai")
            monkeypatch.setitem(settings, "reference_library", str(library))
        else:
            mapped_bam = tmp_path / "mapped.bam"
            shutil.copy2(cached / "mapped.bam", mapped_bam)
            run_command(["samtools", "view", "-C", "-T", ref, "-o", cram, mapped_bam])
            run_command(["samtools", "index", cram])
            # #299: re-mapping to the encoding build needs no --input-ref.
            (tmp_path / "empty-library").mkdir()
            monkeypatch.setitem(
                settings, "reference_library", str(tmp_path / "empty-library")
            )
        if source_kind == "cram-target-unindexed":
            Path(f"{ref}.fai").unlink()
        if source_kind == "cram-masked-target":
            # Same names and lengths as the encoding FASTA, different bases:
            # the CRAM must still decode with the library copy.
            ref = tmp_path / "masked.fa"
            shutil.copy2(cached / "masked.fa", ref)
            shutil.copy2(cached / "masked.fa.fai", tmp_path / "masked.fa.fai")
        reads = str(cram)
    out = tmp_path / "result"
    opts = ["--r1", reads] if command == "align" else ["--input", reads]
    if command == "realign" and source_kind == "fastq":
        opts = ["--input", bam]
        opts += ["--r1", reads]
    if command == "realign" and source_kind == "cram":
        opts += ["--input-ref", str(ref)]
    run_wgsextract(
        "reads",
        command,
        *opts,
        "--ref",
        str(ref),
        "--outdir",
        str(out),
        "--threads",
        "1",
        "--memory",
        "256M",
        *(["--no-preflight"] if command == "realign" else []),
    )
    result = out / "ont_aligned.bam"
    sam = run_command(["samtools", "view", result], capture_output=True).stdout
    primary = [
        line.split("\t")
        for line in sam.splitlines()
        if not int(line.split("\t")[1]) & 0x900
    ]
    assert len(primary) == 2
    assert {int(record[1]) & 16 for record in primary} == {0, 16}
    assert {record[9] for record in primary} == {genome[500:2500], genome[4000:6000]}
    for record in primary:
        assert "MM:Z:C+m,0,1;" in record[11:]
        assert "ML:B:C,255,128" in record[11:]
        assert "MN:i:2000" in record[11:]
    recovered = run_command(
        ["samtools", "fastq", "-T", "MM,ML,MN", result], capture_output=True
    ).stdout
    original = (cached / "original.fq").read_text(encoding="utf-8")
    assert recovered == original
    assert result.with_suffix(".bam.bai").exists()
